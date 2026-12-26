"""Idempotent TMS write-back jobs.

Rules implemented here (design rule 3):
  * a confirmed action is saved as a job with its own Idempotency-Key BEFORE sending;
  * retries reuse that key; a changed choice creates a NEW job (old pending one is superseded);
  * after a timeout / 5xx we read the shipment to see whether the write landed:
      - landed  -> confirmed, no resend;
      - not yet -> retry with the same key, then read again to confirm.
  * jobs live in the database, so a restart resumes them (`resume_pending_jobs`).
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import timeline
from .clock import now_utc
from .models import WriteJob
from .redact import redact_for_log
from .tms.client import TmsClient
from .tms.errors import (
    TmsAuthError,
    TmsError,
    TmsNotFoundError,
    TmsRateLimited,
    TmsValidationError,
)

ACTIONS = ("reattempt", "address", "prepaid", "rto", "opt_out")
TERMINAL_STATUSES = ("confirmed", "failed", "superseded")


def new_idempotency_key() -> str:
    return f"ndr-{uuid.uuid4().hex}"


def _clean_payload(action: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    p = dict(payload or {})
    if action == "reattempt":
        for key in ("date", "slot"):
            if not str(p.get(key) or "").strip():
                raise ValueError(f"reattempt payload requires {key!r}")
        clean = {"date": str(p["date"]), "slot": str(p["slot"])}
        if p.get("note"):
            clean["note"] = str(p["note"])
        return clean
    if action == "address":
        clean = {}
        for key in ("line1", "landmark", "city", "pincode"):
            value = str(p.get(key) or "").strip()
            if not value:
                raise ValueError(f"address payload requires {key!r}")
            clean[key] = value
        return clean
    if action == "prepaid":
        return {}
    if action == "rto":
        reason = str(p.get("reason") or "").strip()
        if not reason:
            raise ValueError("rto payload requires 'reason'")
        return {"reason": reason}
    if action == "opt_out":
        return {}
    raise ValueError(f"unknown action {action!r}")


def job_summary(action: str, payload: dict[str, Any] | None) -> str:
    """Short, PII-free description used in timeline details."""
    p = payload or {}
    if action == "reattempt":
        return f"Re-attempt {p.get('date')} {p.get('slot')}"
    if action == "address":
        return f"Address update (pincode {p.get('pincode')})"
    if action == "prepaid":
        return "Switch payment mode to prepaid"
    if action == "rto":
        return "Mark RTO"
    if action == "opt_out":
        return "Opt out customer"
    return action


def enqueue_job(
    db: Session,
    *,
    awb: str,
    action: str,
    payload: dict[str, Any] | None,
    conversation_id: int | None = None,
    ndr_id: str | None = None,
    max_attempts: int = 3,
) -> WriteJob:
    """Persist a confirmed write as a PENDING job (never sends anything itself).

    Caller must commit before calling execute_job. A newer choice for the same
    conversation + action supersedes any still-PENDING older job.
    """
    clean = _clean_payload(action, payload)
    prior: list[WriteJob] = []
    if conversation_id is not None:
        prior = list(
            db.scalars(
                select(WriteJob).where(
                    WriteJob.conversation_id == conversation_id,
                    WriteJob.action == action,
                    WriteJob.status == "pending",
                )
            ).all()
        )

    job = WriteJob(
        conversation_id=conversation_id,
        ndr_id=ndr_id,
        awb=awb,
        action=action,
        payload_json=clean,
        idempotency_key=new_idempotency_key(),
        status="pending",
        attempts=0,
        max_attempts=max(1, int(max_attempts)),
    )
    db.add(job)
    db.flush()
    for old in prior:
        old.status = "superseded"
        old.superseded_by_id = job.id
    timeline.add_event(
        db,
        awb=awb,
        ndr_id=ndr_id,
        conversation_id=conversation_id,
        actor="system",
        event="job.created",
        detail=job_summary(action, clean),
        meta={"job_id": job.id, "action": action},
    )
    db.flush()
    return job


def job_matches(action: str, payload: dict[str, Any] | None, data: Any) -> bool:
    """Does this shipment (GET response or write response) show the intended change?"""
    if not isinstance(data, dict):
        return False
    p = payload or {}
    if action == "reattempt":
        nxt = data.get("next_attempt") or {}
        return nxt.get("date") == p.get("date") and nxt.get("slot") == p.get("slot")
    if action == "address":
        addr = data.get("address") or {}
        return all(addr.get(k) == p.get(k) for k in ("line1", "landmark", "city", "pincode"))
    if action == "prepaid":
        return str(data.get("payment_mode") or "").upper().startswith("PREPAID")
    if action == "rto":
        return data.get("status") == "RTO_CONFIRMED"
    if action == "opt_out":
        return data.get("opted_out") is True
    return False


def _send(job: WriteJob, client: TmsClient) -> dict[str, Any]:
    p = job.payload_json or {}
    kw = {"idempotency_key": job.idempotency_key}
    if job.action == "reattempt":
        return client.create_reattempt(
            job.awb, p["date"], p["slot"], p.get("note", ""), **kw
        )
    if job.action == "address":
        return client.update_address(
            job.awb,
            line1=p["line1"],
            landmark=p["landmark"],
            city=p["city"],
            pincode=p["pincode"],
            **kw,
        )
    if job.action == "prepaid":
        return client.set_prepaid(job.awb, **kw)
    if job.action == "rto":
        return client.mark_rto(job.awb, p["reason"], **kw)
    if job.action == "opt_out":
        return client.opt_out(job.awb, **kw)
    raise ValueError(f"unknown action {job.action!r}")


def _err_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)[:64]


def _err_text(exc: BaseException, fallback: str) -> str:
    msg = getattr(exc, "message", None) or str(exc) or fallback
    return redact_for_log(msg)[:240]


def _confirm(
    db: Session, job: WriteJob, response: dict[str, Any], *, reconciled: bool, now
) -> None:
    job.status = "confirmed"
    job.confirmed_at = now
    job.response_json = response
    job.last_error_code = None
    job.last_error = None
    db.flush()
    detail = f"{job_summary(job.action, job.payload_json)} confirmed"
    if reconciled:
        detail += " after reading the shipment"
    timeline.add_event(
        db,
        awb=job.awb,
        ndr_id=job.ndr_id,
        conversation_id=job.conversation_id,
        actor="system",
        event="job.confirmed",
        detail=detail,
        meta={
            "job_id": job.id,
            "action": job.action,
            "attempts": job.attempts,
            "reconciled": reconciled,
        },
    )


def _fail(db: Session, job: WriteJob, code: str, message: str, now) -> None:
    job.status = "failed"
    job.last_error_code = code[:64]
    job.last_error = redact_for_log(message)[:240]
    db.flush()
    timeline.add_event(
        db,
        awb=job.awb,
        ndr_id=job.ndr_id,
        conversation_id=job.conversation_id,
        actor="system",
        event="job.failed",
        detail=f"{job_summary(job.action, job.payload_json)} failed ({job.last_error_code})",
        meta={"job_id": job.id, "action": job.action, "code": job.last_error_code},
    )


def _requeue_rate_limited(db: Session, job: WriteJob, exc: TmsRateLimited) -> None:
    """429 means the TMS did not process the write: safe to queue again later."""
    job.status = "pending"
    job.attempts = max(0, job.attempts - 1)
    job.last_error_code = _err_code(exc)
    job.last_error = _err_text(exc, "rate limited")
    db.commit()


def execute_job(
    db: Session,
    job: WriteJob,
    client: TmsClient,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], Any] = now_utc,
    backoff_base: float = 0.5,
    backoff_max: float = 8.0,
) -> WriteJob:
    """Send a PENDING/SENDING job and drive it to CONFIRMED or FAILED.

    The job is committed before the first network call, so a crash cannot lose it.
    Returns the same job object (possibly still `sending` if the TMS could not be
    read to verify; call `resume_pending_jobs` later).
    """
    if job.status in TERMINAL_STATUSES:
        return job
    if job.status != "pending":
        # Already "sending": a previous run crashed or could not verify. Read first.
        return _reconcile(
            db, job, client, last_error=None,
            sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    job.status = "sending"
    job.attempts = (job.attempts or 0) + 1
    job.sent_at = now_fn()
    db.flush()
    try:
        response = _send(job, client)
    except TmsRateLimited as exc:
        _requeue_rate_limited(db, job, exc)
        return job
    except (TmsValidationError, TmsNotFoundError, TmsAuthError) as exc:
        # Definite rejection: the TMS did not apply the write.
        _fail(db, job, _err_code(exc), _err_text(exc, "TMS rejected the write"), now_fn())
        db.commit()
        return job
    except TmsError as exc:
        # Timeout / 5xx / broken 200 body: the write may or may not have landed.
        db.commit()  # persist "sending" before reading
        return _reconcile(
            db, job, client, last_error=exc,
            sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    if job_matches(job.action, job.payload_json, response):
        _confirm(db, job, response, reconciled=False, now=now_fn())
        db.commit()
        return job
    # A clean 200 that does not show our change: verify against the shipment.
    db.commit()
    return _reconcile(
        db, job, client, last_error=None,
        sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
    )


def _reconcile(
    db: Session,
    job: WriteJob,
    client: TmsClient,
    *,
    last_error: TmsError | None,
    sleep_fn: Callable[[float], None],
    now_fn: Callable[[], Any],
    backoff_base: float,
    backoff_max: float,
) -> WriteJob:
    """Read the shipment, then retry with the same key and read again."""
    pending_code = _err_code(last_error) if last_error is not None else job.last_error_code

    while True:
        # (1) Read BEFORE deciding to retry.
        try:
            shipment = client.get_shipment(job.awb)
        except TmsError as read_exc:
            # Cannot tell whether the write landed. Keep "sending" for a later resume.
            job.last_error_code = pending_code or _err_code(read_exc)
            job.last_error = _err_text(
                last_error or read_exc, "TMS unreachable while verifying write"
            )
            db.flush()
            timeline.add_event(
                db,
                awb=job.awb,
                ndr_id=job.ndr_id,
                conversation_id=job.conversation_id,
                actor="system",
                event="job.unverified",
                detail=(
                    f"{job_summary(job.action, job.payload_json)}: outcome unknown, "
                    "TMS read failed; will verify again later"
                ),
                meta={"job_id": job.id, "attempts": job.attempts},
            )
            db.commit()
            return job

        if job_matches(job.action, job.payload_json, shipment):
            _confirm(db, job, shipment, reconciled=True, now=now_fn())
            db.commit()
            return job

        if job.attempts >= (job.max_attempts or 1):
            _fail(
                db, job, pending_code or "WRITE_FAILED",
                _err_text(last_error, "TMS write not confirmed after maximum attempts"),
                now_fn(),
            )
            db.commit()
            return job

        # (2) Not applied: retry with the SAME Idempotency-Key.
        delay = min(backoff_max, backoff_base * (2 ** max(0, job.attempts - 1)))
        if delay > 0:
            sleep_fn(delay)
        job.attempts += 1
        job.sent_at = now_fn()
        db.flush()
        timeline.add_event(
            db,
            awb=job.awb,
            ndr_id=job.ndr_id,
            conversation_id=job.conversation_id,
            actor="system",
            event="job.retry",
            detail=(
                f"{job_summary(job.action, job.payload_json)}: not applied, retrying "
                f"with the same idempotency key (attempt {job.attempts})"
            ),
            meta={"job_id": job.id, "attempt": job.attempts},
        )
        db.commit()

        try:
            response = _send(job, client)
        except TmsRateLimited as exc:
            _requeue_rate_limited(db, job, exc)
            return job
        except (TmsValidationError, TmsNotFoundError, TmsAuthError) as exc:
            _fail(db, job, _err_code(exc), _err_text(exc, "TMS rejected the write"), now_fn())
            db.commit()
            return job
        except TmsError as exc:
            last_error = exc
            pending_code = _err_code(exc)
            db.commit()
            continue  # read again AFTER the failed retry

        # (3) Read AFTER a 2xx retry to confirm the change really landed.
        try:
            shipment = client.get_shipment(job.awb)
        except TmsError as read_exc:
            if job_matches(job.action, job.payload_json, response):
                _confirm(db, job, response, reconciled=False, now=now_fn())
                db.commit()
                return job
            last_error = read_exc
            pending_code = "UNVERIFIED"
            db.commit()
            continue

        if job_matches(job.action, job.payload_json, shipment):
            _confirm(db, job, shipment, reconciled=True, now=now_fn())
            db.commit()
            return job

        last_error = None
        pending_code = "UNEXPECTED_RESPONSE"
        db.commit()
        # Loop: the read at the top will decide whether attempts remain.


def resume_pending_jobs(
    db: Session,
    client: TmsClient,
    *,
    limit: int = 100,
    **kwargs: Any,
) -> list[WriteJob]:
    """Resume PENDING/SENDING jobs left in the database (startup, restart, cron)."""
    jobs = list(
        db.scalars(
            select(WriteJob)
            .where(WriteJob.status.in_(("pending", "sending")))
            .order_by(WriteJob.id.asc())
            .limit(limit)
        ).all()
    )
    for job in jobs:
        execute_job(db, job, client, **kwargs)
    return jobs
