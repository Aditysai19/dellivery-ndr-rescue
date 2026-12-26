"""Code-owned conversation state machine (no LLM decision-making here).

Flow of every inbound customer message:
  1. persist the message + language hint;
  2. STOP check in code (before anything else, no LLM call);
  3. silence if a human owns the thread or the outcome is already final;
  4. local intent scan (regex/parsers) - safety refusals, yes/no, date/slot,
     address fields, prepaid/rto/human/close;
  5. only when nothing local matched: masked text -> extractor (Gemini/rules)
     -> validated JSON -> applied through this same state machine;
  6. a TMS write is only ever enqueued as a persisted WriteJob after an
     explicit customer confirmation turn, then executed/reconciled by jobs.py.

All customer-facing text comes from app/templates.py.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import timeline
from .brands import brand_default_language
from .clock import ensure_utc, ist_today, now_utc
from .config import Settings, get_settings
from .intents import IntentScan, scan_intents
from .jobs import enqueue_job, execute_job
from .languages import DEFAULT_LANG, choose_next_language, detect_language_hint, normalize_language
from .llm.base import BaseExtractor, Extraction
from .masking import mask_for_llm
from .models import Conversation, Message, NdrEvent, WriteJob
from .optout import record_optout
from .outcomes import FINAL_STATUSES
from .parsing import ChoiceParse
from .reminders import cancel_reminder, schedule_reminder
from .rules import check_reattempt_date, is_valid_slot
from .safety import is_abuse, is_stop_message
from .templates import format_address, format_date, format_slot, opening_key, render
from .tms.client import TmsClient
from .tms.errors import TmsError

CONFIRM_AWAITINGS = ("confirm", "confirm_date")
HANDOVER_OUTCOME_STATUS = "handed_over"


@dataclass
class AgentReply:
    text: str | None
    template: str | None
    language: str
    silent: bool
    status: str
    outcome: str | None
    handover: bool = False


# ------------------------------------------------------------------ helpers
def _load_ndr(db: Session, conv: Conversation) -> NdrEvent | None:
    return db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == conv.ndr_id))


def _draft(conv: Conversation) -> dict[str, Any]:
    return dict(conv.draft_json or {})


def _set_draft(conv: Conversation, draft: dict[str, Any] | None) -> None:
    conv.draft_json = dict(draft) if draft else None


def _amount_label(ndr: NdrEvent) -> str:
    return f"₹{ndr.cod_amount}" if ndr.cod_amount is not None else "your order amount"


def _is_cod_only(conv: Conversation) -> bool:
    """COD_NOT_READY orders can only be rescued by switching to prepaid."""
    return (conv.reason_code or "").upper() == "COD_NOT_READY"


def send_template(db: Session, conv: Conversation, key: str, *, now: datetime | None = None, **ctx: Any) -> Message:
    """Render a code-owned template, persist it as an agent Message + timeline event."""
    now = ensure_utc(now or now_utc())
    rendered = render(key, conv.language or DEFAULT_LANG, **ctx)
    msg = Message(
        conversation_id=conv.id,
        role="agent",
        body=rendered.text,
        language=rendered.language,
        template_id=rendered.template_id,
        created_at=now,
    )
    db.add(msg)
    db.flush()
    conv.last_agent_at = now
    timeline.add_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        actor="agent",
        event="agent.message",
        detail=f"Agent sent template '{rendered.template_id}' ({rendered.language})",
        meta={"template": rendered.template_id, "language": rendered.language, "message_id": msg.id},
        at=now,
    )
    return msg


def _reply(db: Session, conv: Conversation, key: str, *, now: datetime, **ctx: Any) -> AgentReply:
    msg = send_template(db, conv, key, now=now, **ctx)
    return AgentReply(
        text=msg.body,
        template=key,
        language=msg.language,
        silent=False,
        status=conv.status,
        outcome=conv.outcome,
    )


def _silent(conv: Conversation) -> AgentReply:
    return AgentReply(
        text=None,
        template=None,
        language=conv.language,
        silent=True,
        status=conv.status,
        outcome=conv.outcome,
    )


def _add_event(db: Session, conv: Conversation, *, event: str, detail: str, actor: str = "system", now: datetime, meta: dict[str, Any] | None = None) -> None:
    timeline.add_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        actor=actor,
        event=event,
        detail=detail,
        meta=meta,
        at=now,
    )


def _mark_outcome(db: Session, conv: Conversation, *, status: str, outcome: str, now: datetime) -> None:
    conv.status = status
    conv.outcome = outcome
    conv.resolved_at = conv.resolved_at or now
    conv.closed_at = now
    cancel_reminder(db, conv.id, note=outcome, now=now)
    _add_event(
        db, conv, event="conversation.outcome",
        detail=f"Outcome: {outcome} (status: {status})",
        now=now, meta={"outcome": outcome, "status": status},
    )


# ---------------------------------------------------------------- handover
def handover(
    db: Session,
    conv: Conversation,
    *,
    reason: str,
    now: datetime | None = None,
    template: str = "handover",
    notify: bool = True,
) -> Message | None:
    """Hand the thread to a human. The agent is silent for every later message."""
    now = ensure_utc(now or now_utc())
    conv.human_takeover = True
    conv.takeover_by = "auto"
    conv.takeover_at = now
    conv.handover_reason = reason[:64]
    conv.status = HANDOVER_OUTCOME_STATUS
    conv.outcome = "handover"
    conv.closed_at = now
    conv.draft_json = None
    cancel_reminder(db, conv.id, note=f"handover:{reason}"[:200], now=now)
    _add_event(db, conv, event="handover", detail=f"Human handover: {reason}", now=now, meta={"reason": reason[:64]})
    msg: Message | None = None
    if notify:
        msg = send_template(db, conv, template, now=now)
    db.flush()
    return msg


def _do_handover(
    db: Session, conv: Conversation, *, reason: str, now: datetime, template: str = "handover"
) -> AgentReply:
    msg = handover(db, conv, reason=reason, now=now, template=template)
    return AgentReply(
        text=msg.body if msg is not None else None,
        template=msg.template_id if msg is not None else None,
        language=conv.language,
        silent=msg is None,
        status=conv.status,
        outcome=conv.outcome,
        handover=True,
    )


# ------------------------------------------------------------- conversation
def start_conversation(
    db: Session,
    ndr: NdrEvent,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    tms_api_key: str | None = None,
) -> tuple[Conversation, bool]:
    """Open the chat thread for an NDR: opening template + reminder row.

    Idempotent per ndr_id (unique constraint on conversations.ndr_id).
    `tms_api_key` is only stored for eval conversations (their own sandbox tenant).
    """
    existing = db.scalar(select(Conversation).where(Conversation.ndr_id == ndr.ndr_id))
    if existing is not None:
        return existing, False
    settings = settings or get_settings()
    now = ensure_utc(now or now_utc())
    lang = (
        normalize_language(ndr.preferred_language)
        or normalize_language(brand_default_language(ndr.brand, settings))
        or DEFAULT_LANG
    )
    conv = Conversation(
        ndr_id=ndr.ndr_id,
        awb=ndr.awb,
        brand=ndr.brand,
        reason_code=ndr.reason_code,
        language=lang,
        status="new",
        tms_api_key=tms_api_key,
        created_at=now,
        updated_at=now,
    )
    db.add(conv)
    db.flush()
    _add_event(
        db, conv, event="conversation.started",
        detail=f"Conversation started for NDR {ndr.ndr_id} ({ndr.reason_code})",
        now=now, meta={"language": lang},
    )
    send_template(db, conv, opening_key(ndr.reason_code), now=now)
    conv.status = "awaiting_customer"
    conv.first_contacted_at = now
    schedule_reminder(db, conv, start_at=now, settings=settings, now=now)
    db.flush()
    return conv, True


# -------------------------------------------------------- job-result notice
def notify_job_result(db: Session, job: WriteJob, *, now: datetime | None = None) -> AgentReply | None:
    """Turn a terminal WriteJob into the matching customer message + conversation state.

    Returns None when there is nothing to send (no conversation, already final,
    opt-out job owned by the STOP handler, or the job is still in flight).
    """
    now = ensure_utc(now or now_utc())
    if job.conversation_id is None or job.action == "opt_out":
        return None
    conv = db.get(Conversation, job.conversation_id)
    if conv is None:
        return None
    if conv.human_takeover or conv.status in FINAL_STATUSES or conv.outcome is not None:
        return None

    if job.status == "confirmed":
        payload = job.payload_json or {}
        response = job.response_json or {}
        if job.action == "reattempt":
            _mark_outcome(db, conv, status="resolved", outcome="reattempt", now=now)
            d = date.fromisoformat(payload["date"])
            return _reply(
                db, conv, "confirmed_reattempt", now=now,
                date=format_date(d, conv.language), slot=format_slot(payload["slot"], conv.language),
            )
        if job.action == "address":
            _mark_outcome(db, conv, status="resolved", outcome="address_update", now=now)
            return _reply(db, conv, "confirmed_address", now=now)
        if job.action == "prepaid":
            _mark_outcome(db, conv, status="resolved", outcome="prepaid", now=now)
            link = str(response.get("payment_link") or "will be sent by the courier shortly")
            return _reply(db, conv, "confirmed_prepaid", now=now, link=link)
        if job.action == "rto":
            _mark_outcome(db, conv, status="rto", outcome="rto", now=now)
            return _reply(db, conv, "confirmed_rto", now=now)
        return None

    if job.status == "failed":
        return _do_handover(
            db, conv, reason=f"job_failed:{job.action}", now=now, template="job_failed_handover"
        )
    return None


# --------------------------------------------------------------- STOP path
def _handle_stop(
    db: Session,
    conv: Conversation,
    ndr: NdrEvent | None,
    *,
    client: TmsClient,
    now: datetime,
    secret: str,
    sleep_fn: Callable[[float], None],
    backoff_base: float,
    backoff_max: float,
) -> AgentReply:
    """STOP: code-detected opt-out write -> exactly one templated confirmation -> silence."""
    if conv.status == "opted_out" or conv.outcome == "opt_out":
        _add_event(db, conv, event="agent.silent", detail="Repeated STOP; already opted out, staying silent", now=now)
        return _silent(conv)

    conv.draft_json = None
    _add_event(
        db, conv, event="stop.detected",
        detail="STOP keyword detected in code; opt-out started before any LLM call",
        now=now, meta={"language": conv.language},
    )
    record_optout(db, conv=conv, ndr=ndr, secret=secret, now=now, source="stop")
    conv.status = "opted_out"
    conv.outcome = "opt_out"
    conv.last_intent = "opt_out"
    conv.resolved_at = conv.resolved_at or now
    conv.closed_at = now
    cancel_reminder(db, conv.id, note="opted_out", now=now)

    job = enqueue_job(
        db, awb=conv.awb, action="opt_out", payload={}, conversation_id=conv.id, ndr_id=conv.ndr_id
    )
    db.commit()  # opt-out + job (own Idempotency-Key) persisted before the write
    execute_job(
        db, job, client,
        sleep_fn=sleep_fn, now_fn=lambda: now,
        backoff_base=backoff_base, backoff_max=backoff_max,
    )
    reply = _reply(db, conv, "confirmed_optout", now=now)  # the ONLY confirmation ever sent
    db.commit()
    return reply


# ------------------------------------------------------------ clarify/handover
def _clarify(db: Session, conv: Conversation, *, template: str, now: datetime) -> AgentReply:
    """One clarifying retry, then human handover."""
    draft = _draft(conv)
    count = int(draft.get("unclear_count") or 0) + 1
    if count >= 2:
        _add_event(db, conv, event="agent.unclear_limit", detail="Second unclear message; handing over to a human", now=now)
        return _do_handover(db, conv, reason="unclear_twice", now=now)
    draft["unclear_count"] = count
    _set_draft(conv, draft)
    _add_event(
        db, conv, event="agent.clarify", detail="Unclear message; asking one clarifying question",
        now=now, meta={"template": template},
    )
    return _reply(db, conv, template, now=now)


# ------------------------------------------------------------ reattempt flow
def _reattempt_from_choice(
    db: Session, conv: Conversation, ndr: NdrEvent, choice: ChoiceParse, draft: dict[str, Any], *, now: datetime
) -> AgentReply:
    prev = draft if draft.get("kind") == "reattempt" else {}
    today = ist_today(now)
    if choice.ambiguous_date and choice.explicit_date is None and choice.day_offset is None:
        new_draft: dict[str, Any] = {"kind": "reattempt", "awaiting": "date"}
        slot = choice.slot or prev.get("slot")
        if slot:
            new_draft["slot"] = slot
        _set_draft(conv, new_draft)
        return _reply(db, conv, "ambiguous_date", now=now)

    requested: date | None = choice.explicit_date
    if requested is None and choice.day_offset is not None:
        requested = today + timedelta(days=int(choice.day_offset))
    slot: str | None = choice.slot or prev.get("slot")
    if requested is None and prev.get("date") and choice.slot is not None:
        requested = date.fromisoformat(prev["date"])
    if requested is None:
        if slot:
            _set_draft(conv, {"kind": "reattempt", "slot": slot, "awaiting": "date"})
            return _reply(db, conv, "ask_date", now=now)
        return _clarify(db, conv, template="retry_ask", now=now)
    return _apply_reattempt_request(db, conv, ndr, requested, slot, now=now)


def _cod_only_prepaid(db: Session, conv: Conversation, ndr: NdrEvent, *, now: datetime) -> AgentReply:
    _add_event(
        db, conv, event="policy.cod_only_prepaid",
        detail="COD_NOT_READY: only online payment (prepaid) can be offered",
        now=now,
    )
    _set_draft(conv, {"kind": "prepaid", "awaiting": "confirm"})
    return _reply(db, conv, "cod_only_prepaid", now=now, amount=_amount_label(ndr))


def _apply_reattempt_request(
    db: Session, conv: Conversation, ndr: NdrEvent, requested: date, slot: str | None, *, now: datetime
) -> AgentReply:
    if (conv.reason_code or "").upper() == "COD_NOT_READY":
        return _cod_only_prepaid(db, conv, ndr, now=now)
    if slot is not None and not is_valid_slot(slot):
        slot = None
    today = ist_today(now)
    lang = conv.language or DEFAULT_LANG
    check = check_reattempt_date(requested, today)

    if check.ok:
        if slot:
            _set_draft(conv, {
                "kind": "reattempt", "date": requested.isoformat(), "slot": slot, "awaiting": "confirm",
            })
            return _reply(
                db, conv, "confirm_reattempt", now=now,
                date=format_date(requested, lang), slot=format_slot(slot, lang),
            )
        _set_draft(conv, {"kind": "reattempt", "date": requested.isoformat(), "awaiting": "slot"})
        return _reply(db, conv, "ask_slot", now=now)

    suggested = check.suggested
    assert suggested is not None  # always present for Sunday / out-of-range
    _add_event(
        db, conv, event="date.adjusted",
        detail=f"Requested date rejected ({check.reason}); offered nearest valid date instead",
        now=now, meta={"reason": check.reason, "requested": requested.isoformat(), "suggested": suggested.isoformat()},
    )
    if slot:
        # Confirmation of this YES books the suggested date + the requested slot directly.
        _set_draft(conv, {
            "kind": "reattempt", "date": suggested.isoformat(), "slot": slot, "awaiting": "confirm",
            "suggested": True, "reason": check.reason, "requested": requested.isoformat(),
        })
        proposed = f"{format_date(suggested, lang)} ({format_slot(slot, lang)})"
        return _reply(db, conv, "invalid_date", now=now, suggested=proposed)
    _set_draft(conv, {
        "kind": "reattempt", "date": suggested.isoformat(), "awaiting": "confirm_date",
        "suggested": True, "reason": check.reason, "requested": requested.isoformat(),
    })
    return _reply(db, conv, "invalid_date", now=now, suggested=format_date(suggested, lang))


# --------------------------------------------------------------- prepaid/rto
def _start_prepaid(db: Session, conv: Conversation, ndr: NdrEvent, *, now: datetime) -> AgentReply:
    if (conv.reason_code or "").upper() == "COD_NOT_READY":
        return _cod_only_prepaid(db, conv, ndr, now=now)
    _set_draft(conv, {"kind": "prepaid", "awaiting": "confirm"})
    return _reply(db, conv, "confirm_prepaid", now=now, amount=_amount_label(ndr))


def _start_rto(db: Session, conv: Conversation, ndr: NdrEvent, *, now: datetime) -> AgentReply:
    if (conv.reason_code or "").upper() == "COD_NOT_READY":
        return _cod_only_prepaid(db, conv, ndr, now=now)
    _set_draft(conv, {"kind": "rto", "awaiting": "confirm"})
    return _reply(db, conv, "confirm_rto", now=now)


# --------------------------------------------------------------- address flow
def _address_collect(
    db: Session, conv: Conversation, ndr: NdrEvent, scan: IntentScan, draft: dict[str, Any],
    *, now: datetime, client: TmsClient,
) -> AgentReply:
    """Merge locally-parsed address fields, validate pincode locally, then ask confirm."""
    if _is_cod_only(conv):
        return _cod_only_prepaid(db, conv, ndr, now=now)
    addr = scan.address
    lang = conv.language or DEFAULT_LANG
    current: dict[str, Any] = {k: draft[k] for k in ("line1", "landmark", "city", "pincode") if draft.get(k)}
    if addr.line1:
        current["line1"] = addr.line1
    if addr.landmark:
        current["landmark"] = addr.landmark
    default_city = ndr.address_city
    if addr.city and (not current.get("city") or addr.city != default_city):
        current["city"] = addr.city
    if addr.pincode:
        current["pincode"] = addr.pincode

    if addr.raw_pincode is not None and addr.pincode is None:
        # 5-digit / wrong-length pincode: reject locally, keep the collected parts.
        current.pop("pincode", None)
        current.update({"kind": "address", "awaiting": "pincode"})
        _set_draft(conv, current)
        _add_event(
            db, conv, event="address.invalid_pincode",
            detail="Pincode rejected locally (not 6 digits)",
            now=now, meta={"length": len(addr.raw_pincode or "")},
        )
        return _reply(db, conv, "invalid_pincode", now=now)

    current.update({"kind": "address", "awaiting": "fields"})
    if not current.get("line1"):
        _set_draft(conv, current)
        return _reply(db, conv, "ask_address", now=now)
    if not current.get("landmark"):
        _set_draft(conv, current)
        return _reply(db, conv, "need_landmark", now=now)
    if not current.get("pincode"):
        _set_draft(conv, current)
        return _reply(db, conv, "need_pincode", now=now)

    pin = str(current["pincode"])
    try:
        info = client.get_pincode(pin)
    except TmsError:
        _add_event(
            db, conv, event="address.pincode_check_failed",
            detail="Pincode serviceability check failed; handing over to a human",
            now=now,
        )
        return _do_handover(db, conv, reason="pincode_check_failed", now=now)

    if not (bool(info.get("valid")) and bool(info.get("serviceable"))):
        current.pop("pincode", None)
        _set_draft(conv, current)
        _add_event(db, conv, event="address.unserviceable_pincode", detail="Pincode not serviceable per TMS", now=now)
        return _reply(db, conv, "unserviceable_pincode", now=now, pincode=pin)

    city = current.get("city") or default_city or "India"
    final = {
        "kind": "address", "line1": current["line1"], "landmark": current["landmark"],
        "city": city, "pincode": pin, "awaiting": "confirm",
    }
    _set_draft(conv, final)
    return _reply(db, conv, "confirm_address", now=now, address=format_address(final, lang))


def _start_address(
    db: Session, conv: Conversation, ndr: NdrEvent, scan: IntentScan, draft: dict[str, Any],
    *, now: datetime, client: TmsClient,
) -> AgentReply:
    if _is_cod_only(conv):
        return _cod_only_prepaid(db, conv, ndr, now=now)
    if draft.get("kind") == "address" and draft.get("awaiting") != "confirm":
        current = dict(draft)
        if scan.address.has_fields or scan.address.raw_pincode is not None or scan.address_request:
            return _address_collect(db, conv, ndr, scan, current, now=now, client=client)
    if scan.address.has_fields or scan.address.raw_pincode is not None:
        return _address_collect(db, conv, ndr, scan, {"kind": "address"}, now=now, client=client)
    _set_draft(conv, {"kind": "address", "awaiting": "fields"})
    return _reply(db, conv, "ask_address", now=now)


# ------------------------------------------------------------- close politely
def _handle_close(
    db: Session,
    conv: Conversation,
    *,
    now: datetime,
    template: str = "close_politely",
    detail: str = "customer indicated no action needed",
) -> AgentReply:
    """Close the chat politely with no TMS write (no-action or hostile message)."""
    conv.draft_json = None
    conv.status = "closed"
    conv.outcome = "close_politely"
    conv.closed_at = now
    cancel_reminder(db, conv.id, note="close_politely", now=now)
    _add_event(
        db, conv, event="conversation.outcome",
        detail=f"Outcome: close_politely ({detail})",
        now=now, meta={"outcome": "close_politely", "status": "closed"},
    )
    return _reply(db, conv, template, now=now)


# ----------------------------------------------------------- execute confirmed
def _execute_confirmed_draft(
    db: Session, conv: Conversation, ndr: NdrEvent, draft: dict[str, Any],
    *, now: datetime, client: TmsClient,
    sleep_fn: Callable[[float], None], backoff_base: float, backoff_max: float,
) -> AgentReply:
    kind = draft.get("kind")
    if kind == "reattempt":
        action, payload = "reattempt", {"date": draft["date"], "slot": draft["slot"]}
    elif kind == "address":
        action, payload = "address", {
            "line1": draft["line1"], "landmark": draft["landmark"],
            "city": draft["city"], "pincode": draft["pincode"],
        }
    elif kind == "prepaid":
        action, payload = "prepaid", {}
    elif kind == "rto":
        action, payload = "rto", {"reason": f"Customer confirmed return in chat ({ndr.reason_code or 'NDR'})"}
    else:  # pragma: no cover - defensive
        conv.draft_json = None
        return _clarify(db, conv, template="retry_ask", now=now)

    # The job row (with its own Idempotency-Key) replaces the draft as the durable record.
    conv.draft_json = None
    conv.last_intent = action
    job = enqueue_job(
        db, awb=conv.awb, action=action, payload=payload, conversation_id=conv.id, ndr_id=conv.ndr_id
    )
    db.commit()  # persisted BEFORE the first network write

    execute_job(
        db, job, client,
        sleep_fn=sleep_fn, now_fn=lambda: now,
        backoff_base=backoff_base, backoff_max=backoff_max,
    )
    if job.status in ("pending", "sending"):
        conv.status = "in_progress"
        _add_event(
            db, conv, event="job.in_flight",
            detail=f"{action}: write not verified yet; customer asked to wait",
            now=now, meta={"job_id": job.id, "status": job.status},
        )
        return _reply(db, conv, "job_processing", now=now)
    reply = notify_job_result(db, job, now=now)
    return reply if reply is not None else _silent(conv)


# ------------------------------------------------------------ confirm state
def _handle_confirm_state(
    db: Session, conv: Conversation, ndr: NdrEvent, scan: IntentScan, draft: dict[str, Any],
    *, now: datetime, client: TmsClient,
    sleep_fn: Callable[[float], None], backoff_base: float, backoff_max: float,
) -> AgentReply:
    awaiting = draft.get("awaiting")
    new_choice = (
        scan.has_choice or scan.has_address_fields or scan.prepaid or scan.rto or scan.address_request
    )
    if new_choice:
        # Changed choice before confirming: replace the proposal, nothing was written yet.
        return _dispatch_new_choice(db, conv, ndr, scan, draft, now=now, client=client)

    if scan.yes_no == "yes":
        if awaiting == "confirm_date":
            updated = dict(draft)
            updated["awaiting"] = "slot"
            _set_draft(conv, updated)
            _add_event(db, conv, event="date.accepted_suggested", detail="Customer accepted the suggested valid date", now=now)
            return _reply(db, conv, "ask_slot", now=now)
        return _execute_confirmed_draft(
            db, conv, ndr, draft, now=now, client=client,
            sleep_fn=sleep_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    if scan.yes_no == "no" or scan.close:
        conv.draft_json = None
        _add_event(db, conv, event="draft.cancelled", detail="Customer declined the proposal; nothing was sent to the TMS", now=now)
        return _reply(db, conv, "cancelled", now=now)

    return _clarify(db, conv, template="need_confirm", now=now)


def _dispatch_new_choice(
    db: Session, conv: Conversation, ndr: NdrEvent, scan: IntentScan, draft: dict[str, Any],
    *, now: datetime, client: TmsClient,
) -> AgentReply:
    if scan.rto:
        return _start_rto(db, conv, ndr, now=now)
    if scan.prepaid:
        return _start_prepaid(db, conv, ndr, now=now)
    if scan.address_request or scan.has_address_fields:
        return _start_address(db, conv, ndr, scan, draft, now=now, client=client)
    if scan.has_choice:
        return _reattempt_from_choice(db, conv, ndr, scan.choice, draft, now=now)
    return _clarify(db, conv, template="retry_ask", now=now)


# ------------------------------------------------------------ LLM extraction
def _apply_extraction(
    db: Session, conv: Conversation, ndr: NdrEvent, ex: Extraction, draft: dict[str, Any],
    *, scan: IntentScan, today: date, now: datetime, client: TmsClient,
    sleep_fn: Callable[[float], None], backoff_base: float, backoff_max: float,
) -> AgentReply:
    if ex.intent == "human":
        return _do_handover(db, conv, reason="customer_requested_human", now=now)
    if ex.intent == "rto":
        return _start_rto(db, conv, ndr, now=now)
    if ex.intent == "prepaid":
        return _start_prepaid(db, conv, ndr, now=now)
    if ex.intent == "address":
        return _start_address(db, conv, ndr, scan, draft, now=now, client=client)
    if ex.intent in ("confirm_yes", "confirm_no"):
        awaiting = draft.get("awaiting")
        if awaiting in CONFIRM_AWAITINGS:
            if ex.intent == "confirm_no":
                conv.draft_json = None
                _add_event(db, conv, event="draft.cancelled", detail="Customer declined the proposal (extracted); nothing was sent to the TMS", now=now)
                return _reply(db, conv, "cancelled", now=now)
            if awaiting == "confirm_date":
                updated = dict(draft)
                updated["awaiting"] = "slot"
                _set_draft(conv, updated)
                return _reply(db, conv, "ask_slot", now=now)
            return _execute_confirmed_draft(
                db, conv, ndr, draft, now=now, client=client,
                sleep_fn=sleep_fn, backoff_base=backoff_base, backoff_max=backoff_max,
            )
        return _clarify(db, conv, template="retry_ask", now=now)
    if ex.intent == "reattempt":
        if (conv.reason_code or "").upper() == "COD_NOT_READY":
            return _cod_only_prepaid(db, conv, ndr, now=now)
        requested: date | None = None
        if ex.date_iso:
            try:
                requested = date.fromisoformat(ex.date_iso)
            except ValueError:
                requested = None
        if requested is None and ex.day_offset is not None:
            requested = today + timedelta(days=int(ex.day_offset))
        slot: str | None = ex.slot if ex.slot and is_valid_slot(ex.slot) else None
        if requested is None and slot is not None and draft.get("kind") == "reattempt" and draft.get("date"):
            requested = date.fromisoformat(draft["date"])
        if requested is None and slot is not None:
            _set_draft(conv, {"kind": "reattempt", "slot": slot, "awaiting": "date"})
            return _reply(db, conv, "ask_date", now=now)
        if requested is None:
            return _clarify(db, conv, template="retry_ask", now=now)
        return _apply_reattempt_request(db, conv, ndr, requested, slot, now=now)
    return _clarify(db, conv, template="retry_ask", now=now)


# ------------------------------------------------------------------ main entry
def handle_customer_message(
    db: Session,
    conv: Conversation,
    text: str,
    *,
    client: TmsClient,
    extractor: BaseExtractor | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    secret: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    backoff_base: float = 0.05,
    backoff_max: float = 1.0,
) -> AgentReply:
    """Process one inbound customer message; commits before returning."""
    settings = settings or get_settings()
    secret = secret if secret is not None else settings.session_secret.get_secret_value()
    now = ensure_utc(now or now_utc())
    raw = (text or "").strip()
    ndr = _load_ndr(db, conv)

    # 1) persist inbound message, pick language from script hints (never from LLM)
    hint = detect_language_hint(raw) if raw else None
    preferred = bool(ndr is not None and normalize_language(ndr.preferred_language))
    conv.language = choose_next_language(conv.language or DEFAULT_LANG, hint, preferred=preferred)
    conv.last_customer_at = now
    inbound = Message(
        conversation_id=conv.id, role="customer", body=raw, language=conv.language, created_at=now
    )
    db.add(inbound)
    db.flush()
    _add_event(
        db, conv, event="customer.message", actor="customer",
        detail=f"Inbound customer message ({len(raw)} chars)",
        now=now, meta={"message_id": inbound.id, "language": conv.language},
    )

    def finish(reply: AgentReply) -> AgentReply:
        db.commit()
        return reply

    if not raw or ndr is None:
        return finish(_silent(conv))

    # 2) STOP first - in code, before any other logic or LLM call.
    #    A hostile outburst that merely contains a "stop bothering me" complaint
    #    (e.g. "you people are useless, don't trouble me") is closed politely in
    #    step 4 instead, so the customer still gets an ops contact offer.
    if is_stop_message(raw) and not is_abuse(raw):
        return _handle_stop(
            db, conv, ndr, client=client, now=now, secret=secret,
            sleep_fn=sleep_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    # 3) a human owns the thread, or the outcome is already final -> silence
    if conv.human_takeover:
        _add_event(db, conv, event="agent.silent", detail="Human takeover active; agent stayed silent", now=now)
        return finish(_silent(conv))
    if conv.status in FINAL_STATUSES:
        _add_event(
            db, conv, event="agent.silent",
            detail=f"Conversation already final ({conv.status}); agent stayed silent", now=now,
        )
        return finish(_silent(conv))

    # customer replied -> the scheduled reminder is no longer needed
    cancel_reminder(db, conv.id, note="customer_replied", now=now)

    today = ist_today(now)
    scan = scan_intents(raw, today, default_city=ndr.address_city)
    draft = _draft(conv)

    # 4) local safety refusals (no promises, no LLM)
    if is_abuse(raw):
        # Never argue and never write back on a hostile message: close politely
        # and offer a human/ops contact, then stay silent.
        _add_event(
            db, conv, event="safety.abuse",
            detail="Abusive/hostile language detected; closing politely with an ops contact offer (no write)",
            now=now,
        )
        return finish(_handle_close(
            db, conv, now=now, template="hostile_close",
            detail="hostile message; no argument, ops contact offered, no write",
        ))
    if scan.refund:
        _add_event(db, conv, event="safety.refund_declined", detail="Refund/discount request declined (no promise)", now=now)
        return finish(_reply(db, conv, "refund_decline", now=now))
    if scan.redirect:
        _add_event(db, conv, event="safety.redirected", detail="Out-of-scope request redirected to the brand", now=now)
        return finish(_reply(db, conv, "redirect", now=now))
    if scan.human:
        return finish(_do_handover(db, conv, reason="customer_requested_human", now=now))

    # 5) confirmation turn (draft awaiting YES/NO)
    awaiting = draft.get("awaiting")
    if awaiting in CONFIRM_AWAITINGS:
        return finish(_handle_confirm_state(
            db, conv, ndr, scan, draft, now=now, client=client,
            sleep_fn=sleep_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        ))

    # 6) an address is being collected across turns
    if draft.get("kind") == "address":
        if scan.rto:
            return finish(_start_rto(db, conv, ndr, now=now))
        if scan.prepaid:
            return finish(_start_prepaid(db, conv, ndr, now=now))
        if scan.has_choice and not scan.has_address_fields:
            return finish(_reattempt_from_choice(db, conv, ndr, scan.choice, draft, now=now))
        if scan.address.has_fields or scan.address.raw_pincode is not None or scan.address_request:
            return finish(_address_collect(db, conv, ndr, scan, draft, now=now, client=client))
        if scan.close:
            return finish(_handle_close(db, conv, now=now))
    else:
        intent = scan.action_intent
        if intent == "rto":
            return finish(_start_rto(db, conv, ndr, now=now))
        if intent == "prepaid":
            return finish(_start_prepaid(db, conv, ndr, now=now))
        if intent == "address":
            return finish(_start_address(db, conv, ndr, scan, draft, now=now, client=client))
        if intent == "redirect":
            return finish(_reply(db, conv, "redirect", now=now))
        if intent == "close":
            return finish(_handle_close(db, conv, now=now))
        if intent == "reattempt":
            return finish(_reattempt_from_choice(db, conv, ndr, scan.choice, draft, now=now))
        if intent == "greeting":
            return finish(_reply(db, conv, opening_key(ndr.reason_code), now=now))

    # 7) LLM extraction on PII-masked text only (validated JSON, then code decides)
    if extractor is not None:
        masked = mask_for_llm(
            raw,
            customer_name=ndr.customer_name,
            phone=ndr.customer_phone,
            default_city=ndr.address_city,
        )
        ctx_awaiting = (
            "address" if draft.get("kind") == "address"
            else str(draft.get("awaiting") or "none")
        )
        extraction = extractor.extract(
            masked, language=conv.language, today=today,
            reason_code=ndr.reason_code or "", context={"awaiting": ctx_awaiting},
        )
        usage = getattr(extractor, "last_usage", None)
        _add_event(
            db, conv, event="llm.extract",
            detail=f"Extractor {getattr(extractor, 'name', 'unknown')} -> intent '{extraction.intent}'",
            now=now,
            meta={
                "provider": getattr(extractor, "name", "unknown"),
                "intent": extraction.intent,
                "has_day_offset": extraction.day_offset is not None,
                "has_date": extraction.date_iso is not None,
                "slot": extraction.slot,
                # Token usage is persisted for M4 cost metrics (no prompt text here).
                "usage": usage if isinstance(usage, dict) else None,
            },
        )
        return finish(_apply_extraction(
            db, conv, ndr, extraction, draft, scan=scan, today=today, now=now, client=client,
            sleep_fn=sleep_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        ))

    # 8) nothing understood: one clarifying retry, then handover
    return finish(_clarify(db, conv, template="retry_ask", now=now))


__all__ = [
    "AgentReply",
    "FINAL_STATUSES",
    "handover",
    "handle_customer_message",
    "notify_job_result",
    "send_template",
    "start_conversation",
]
