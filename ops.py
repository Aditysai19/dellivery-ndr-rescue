"""Ops console services: inbox queries, transcript, takeover, human reply, timeline.

Authorization is enforced in the HTTP layer (signed ops session cookie). These
functions only contain the state changes and serializers. Customer PII stays
out of logs and timeline details; phone numbers are masked in API payloads.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import timeline
from .agent import start_conversation
from .auth import chat_token
from .clock import ensure_utc, now_utc
from .config import Settings
from .ingest import upsert_ndr
from .jobs import job_summary
from .models import Conversation, Message, NdrEvent, Reminder, TimelineEvent, WriteJob
from .outcomes import (
    CLOSED_CHAT_STATUSES,
    FINAL_STATUSES,
    RESCUED_OUTCOMES,
    RESOLVED_OUTCOMES,
)
from .redact import mask_phone
from .reminders import cancel_reminder
from .tms.client import TmsClient

VIEWS = ("all", "active", "handover", "resolved", "opted_out")
KNOWN_STATUSES = (
    "new", "awaiting_customer", "in_progress", "confirming",
    "resolved", "rto", "opted_out", "closed", "handed_over",
)


class OpsError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


class OpsNotFound(OpsError):
    status_code = 404


class OpsConflict(OpsError):
    status_code = 409


class OpsBadGateway(OpsError):
    status_code = 502


def _ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    return ensure_utc(value).isoformat().replace("+00:00", "Z")


def _reminder_view(row: Reminder | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": row.id,
        "status": row.status,
        "due_at": _ts(row.due_at),
        "deadline_at": _ts(row.deadline_at),
        "sent_at": _ts(row.sent_at),
        "note": row.note,
    }


def serialize_message(message: Message, *, include_template: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": message.id,
        "role": message.role,
        "body": message.body,
        "language": message.language,
        "created_at": _ts(message.created_at),
    }
    if include_template:
        data["template_id"] = message.template_id
    return data


def serialize_timeline(event: TimelineEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "at": _ts(event.at),
        "actor": event.actor,
        "event": event.event,
        "detail": event.detail,
        "conversation_id": event.conversation_id,
        "ndr_id": event.ndr_id,
        "meta": event.meta_json or {},
    }


def serialize_job(job: WriteJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "action": job.action,
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "summary": job_summary(job.action, job.payload_json),
        "payload": job.payload_json or {},
        "idempotency_key": job.idempotency_key,
        "last_error_code": job.last_error_code,
        "last_error": job.last_error,
        "created_at": _ts(job.created_at),
        "updated_at": _ts(job.updated_at),
        "sent_at": _ts(job.sent_at),
        "confirmed_at": _ts(job.confirmed_at),
    }


def _ndr_view(ndr: NdrEvent | None) -> dict[str, Any] | None:
    if ndr is None:
        return None
    return {
        "ndr_id": ndr.ndr_id,
        "awb": ndr.awb,
        "brand": ndr.brand,
        "reason_code": ndr.reason_code,
        "courier_remark": ndr.courier_remark,
        "attempt_no": ndr.attempt_no,
        "attempted_at": _ts(ndr.attempted_at),
        "payment_mode": ndr.payment_mode,
        "cod_amount": ndr.cod_amount,
        "customer_name": ndr.customer_name,
        "phone_masked": mask_phone(ndr.customer_phone),
        "preferred_language": ndr.preferred_language,
        "address_line1": ndr.address_line1,
        "address_city": ndr.address_city,
        "address_pincode": ndr.address_pincode,
        "tms_status": ndr.tms_status,
        "first_seen_at": _ts(ndr.first_seen_at),
        "last_seen_at": _ts(ndr.last_seen_at),
    }


def _summary_item(
    conv: Conversation,
    ndr: NdrEvent | None,
    reminder: Reminder | None,
    pending_jobs: int,
) -> dict[str, Any]:
    draft = conv.draft_json or {}
    return {
        "id": conv.id,
        "ndr_id": conv.ndr_id,
        "awb": conv.awb,
        "brand": conv.brand,
        "reason_code": conv.reason_code,
        "language": conv.language,
        "status": conv.status,
        "outcome": conv.outcome,
        "last_intent": conv.last_intent,
        "human_takeover": bool(conv.human_takeover),
        "takeover_by": conv.takeover_by,
        "takeover_at": _ts(conv.takeover_at),
        "handover_reason": conv.handover_reason,
        "customer_name": ndr.customer_name if ndr is not None else None,
        "phone_masked": mask_phone(ndr.customer_phone if ndr is not None else ""),
        "preferred_language": ndr.preferred_language if ndr is not None else None,
        "city": ndr.address_city if ndr is not None else None,
        "pincode": ndr.address_pincode if ndr is not None else None,
        "cod_amount": ndr.cod_amount if ndr is not None else None,
        "payment_mode": ndr.payment_mode if ndr is not None else None,
        "first_seen_at": _ts(ndr.first_seen_at) if ndr is not None else None,
        "draft_kind": draft.get("kind"),
        "draft_awaiting": draft.get("awaiting"),
        "has_draft": bool(draft),
        "pending_jobs": int(pending_jobs),
        "reminder": _reminder_view(reminder),
        "created_at": _ts(conv.created_at),
        "updated_at": _ts(conv.updated_at),
        "first_contacted_at": _ts(conv.first_contacted_at),
        "last_customer_at": _ts(conv.last_customer_at),
        "last_agent_at": _ts(conv.last_agent_at),
        "resolved_at": _ts(conv.resolved_at),
        "closed_at": _ts(conv.closed_at),
    }


def chat_page_url(conversation_id: int, settings: Settings) -> str:
    return f"/chat/{int(conversation_id)}#t={chat_token(conversation_id, settings)}"


def chat_can_send(conv: Conversation) -> bool:
    """Whether the customer UI should allow sending another message."""
    if conv.status == "opted_out" or conv.outcome == "opt_out":
        return False
    if conv.status in CLOSED_CHAT_STATUSES:
        return False
    if conv.outcome in ("reattempt", "address_update", "prepaid", "rto", "close_politely"):
        return False
    return True


def chat_state(db: Session, conv: Conversation) -> dict[str, Any]:
    messages = list(
        db.scalars(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.id.asc())
        ).all()
    )
    return {
        "conversation_id": conv.id,
        "status": conv.status,
        "outcome": conv.outcome,
        "language": conv.language,
        "human_takeover": bool(conv.human_takeover),
        "handover": bool(conv.human_takeover),
        "can_send": chat_can_send(conv),
        "messages": [serialize_message(m, include_template=False) for m in messages],
    }


# ------------------------------------------------------------------ inbox list
def _empty_counts() -> dict[str, int]:
    return {"all": 0, "active": 0, "handover": 0, "resolved": 0, "opted_out": 0}


def _global_counts(db: Session) -> dict[str, int]:
    counts = _empty_counts()
    rows = db.execute(
        select(
            Conversation.status,
            Conversation.outcome,
            Conversation.human_takeover,
            func.count(Conversation.id),
        ).group_by(Conversation.status, Conversation.outcome, Conversation.human_takeover)
    ).all()
    for status, outcome, human_takeover, count in rows:
        n = int(count)
        counts["all"] += n
        if status not in FINAL_STATUSES:
            counts["active"] += n
        if human_takeover:
            counts["handover"] += n
        if outcome in RESOLVED_OUTCOMES:
            counts["resolved"] += n
        if outcome == "opt_out":
            counts["opted_out"] += n
    return counts


def list_conversations(
    db: Session,
    *,
    view: str = "all",
    q: str = "",
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    if view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    if status is not None and status not in KNOWN_STATUSES:
        raise ValueError("unknown status filter")
    if not isinstance(limit, int) or limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be >= 0")

    conditions: list[Any] = []
    if view == "active":
        conditions.append(Conversation.status.notin_(FINAL_STATUSES))
    elif view == "handover":
        conditions.append(Conversation.human_takeover.is_(True))
    elif view == "resolved":
        conditions.append(Conversation.outcome.in_(RESOLVED_OUTCOMES))
    elif view == "opted_out":
        conditions.append(Conversation.outcome == "opt_out")
    if status is not None:
        conditions.append(Conversation.status == status)

    needle = (q or "").strip()
    if needle:
        pattern = f"%{needle}%"
        conditions.append(
            or_(
                Conversation.awb.ilike(pattern),
                Conversation.ndr_id.ilike(pattern),
                NdrEvent.customer_name.ilike(pattern),
                NdrEvent.customer_phone.ilike(pattern),
            )
        )

    join_cond = NdrEvent.ndr_id == Conversation.ndr_id
    total = db.scalar(
        select(func.count(Conversation.id))
        .select_from(Conversation)
        .join(NdrEvent, join_cond, isouter=True)
        .where(*conditions)
    ) or 0
    rows = list(
        db.execute(
            select(Conversation, NdrEvent)
            .join(NdrEvent, join_cond, isouter=True)
            .where(*conditions)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    )

    ids = [conv.id for conv, _ndr in rows]
    reminders: dict[int, Reminder] = {}
    pending: dict[int, int] = {}
    if ids:
        reminders = {
            r.conversation_id: r
            for r in db.scalars(select(Reminder).where(Reminder.conversation_id.in_(ids))).all()
        }
        pending = {
            int(cid): int(count)
            for cid, count in db.execute(
                select(WriteJob.conversation_id, func.count(WriteJob.id))
                .where(
                    WriteJob.conversation_id.in_(ids),
                    WriteJob.status.in_(("pending", "sending")),
                )
                .group_by(WriteJob.conversation_id)
            ).all()
            if cid is not None
        }

    items = [
        _summary_item(conv, ndr, reminders.get(conv.id), pending.get(conv.id, 0))
        for conv, ndr in rows
    ]
    return {
        "items": items,
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "view": view,
        "counts": _global_counts(db),
    }


# ------------------------------------------------------------- conversation view
def _load_conversation(db: Session, conversation_id: int) -> Conversation:
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise OpsNotFound("Conversation not found")
    return conv


def conversation_detail(
    db: Session, conversation_id: int, *, settings: Settings
) -> dict[str, Any]:
    conv = _load_conversation(db, conversation_id)
    ndr = db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == conv.ndr_id))
    reminder = db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id))
    pending = db.scalar(
        select(func.count(WriteJob.id)).where(
            WriteJob.conversation_id == conv.id,
            WriteJob.status.in_(("pending", "sending")),
        )
    ) or 0
    messages = list(
        db.scalars(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.id.asc())
        ).all()
    )
    jobs = list(
        db.scalars(
            select(WriteJob).where(WriteJob.conversation_id == conv.id).order_by(WriteJob.id.asc())
        ).all()
    )
    events = list(
        db.scalars(
            select(TimelineEvent)
            .where(TimelineEvent.awb == conv.awb)
            .order_by(TimelineEvent.at.asc(), TimelineEvent.id.asc())
        ).all()
    )
    return {
        "conversation": _summary_item(conv, ndr, reminder, int(pending)),
        "ndr": _ndr_view(ndr),
        "messages": [serialize_message(m, include_template=True) for m in messages],
        "draft": dict(conv.draft_json) if conv.draft_json else None,
        "jobs": [serialize_job(j) for j in jobs],
        "reminder": _reminder_view(reminder),
        "timeline": [serialize_timeline(e) for e in events],
        "chat_url": chat_page_url(conv.id, settings),
    }


def list_timeline(
    db: Session, *, awb: str | None = None, limit: int = 100
) -> list[TimelineEvent]:
    if not isinstance(limit, int) or limit < 1 or limit > 500:
        raise ValueError("limit must be between 1 and 500")
    wanted = (awb or "").strip()
    if wanted:
        return list(
            db.scalars(
                select(TimelineEvent)
                .where(TimelineEvent.awb == wanted)
                .order_by(TimelineEvent.at.asc(), TimelineEvent.id.asc())
            ).all()
        )
    return list(
        db.scalars(
            select(TimelineEvent)
            .order_by(TimelineEvent.at.desc(), TimelineEvent.id.desc())
            .limit(limit)
        ).all()
    )


# -------------------------------------------------------------------- actions
def takeover_conversation(
    db: Session,
    conversation_id: int,
    *,
    operator: str,
    now: datetime | None = None,
) -> tuple[Conversation, bool]:
    """Claim a thread for a human operator. Idempotent for the same operator.

    An active chat becomes handed_over/handover, the opening draft is cleared,
    the reminder is cancelled and the AI stays silent for every later message.
    Existing final outcomes (resolved, rto, closed) are preserved when a human
    later steps in; opted-out threads can never be claimed or messaged.
    """
    conv = _load_conversation(db, conversation_id)
    if conv.status == "opted_out" or conv.outcome == "opt_out":
        raise OpsConflict("Customer opted out (STOP); the thread is permanently closed")
    name = (operator or "").strip() or "ops"
    if conv.human_takeover and conv.takeover_by == name:
        return conv, False
    if conv.human_takeover and conv.takeover_by not in (None, "auto"):
        raise OpsConflict("Conversation is already owned by another operator")

    now = ensure_utc(now or now_utc())
    previous_status, previous_outcome = conv.status, conv.outcome
    claiming_handover = bool(conv.human_takeover and conv.takeover_by == "auto")
    conv.human_takeover = True
    conv.takeover_by = name
    conv.takeover_at = now
    conv.draft_json = None
    conv.updated_at = now
    if previous_outcome is None and previous_status not in FINAL_STATUSES:
        conv.status = "handed_over"
        conv.outcome = "handover"
        conv.handover_reason = conv.handover_reason or "ops_takeover"
        conv.closed_at = now
    else:
        if not conv.handover_reason:
            conv.handover_reason = "ops_takeover"
        if conv.closed_at is None:
            conv.closed_at = now

    cancel_reminder(db, conv.id, note=f"ops_takeover:{name}"[:200], now=now)
    detail = (
        f"Operator '{name}' claimed the handover; AI agent remains silent"
        if claiming_handover
        else f"Operator '{name}' took over the thread; AI agent is silent"
    )
    timeline.add_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        actor="ops",
        event="ops.takeover",
        detail=detail,
        meta={
            "operator": name,
            "previous_status": previous_status,
            "previous_outcome": previous_outcome,
            "claimed_handover": claiming_handover,
        },
        at=now,
    )
    db.flush()
    return conv, True


def send_operator_message(
    db: Session,
    conversation_id: int,
    text: str,
    *,
    operator: str,
    now: datetime | None = None,
) -> Message:
    """Persist and return a human support reply. The body is never logged/timelined."""
    conv = _load_conversation(db, conversation_id)
    body = (text or "").strip()
    if not body:
        raise ValueError("Message text is required")
    if len(body) > 4000:
        raise ValueError("Message text must be at most 4000 characters")
    if conv.status == "opted_out" or conv.outcome == "opt_out":
        raise OpsConflict("Customer opted out (STOP); no further messages are allowed")
    name = (operator or "").strip() or "ops"
    if not conv.human_takeover or conv.takeover_by == "auto" or conv.takeover_by != name:
        raise OpsConflict("Take over this conversation before replying as a human")

    now = ensure_utc(now or now_utc())
    message = Message(
        conversation_id=conv.id,
        role="ops",
        body=body,
        language=conv.language or "en",
        template_id=None,
        created_at=now,
    )
    db.add(message)
    db.flush()
    conv.updated_at = now
    timeline.add_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        actor="ops",
        event="ops.message",
        detail=f"Operator '{name}' sent a message ({len(body)} chars)",
        meta={"operator": name, "message_id": message.id},
        at=now,
    )
    db.flush()
    return message


def start_conversation_from_tms(
    db: Session,
    client: TmsClient,
    awb: str,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[Conversation, bool]:
    """Look up an AWB in the TMS and open (or return) its conversation.

    `client.list_ndr`/TMS errors propagate for the HTTP layer to map; malformed
    NDR payloads become OpsBadGateway.
    """
    now = ensure_utc(now or now_utc())
    listing = client.list_ndr(awb=awb)
    items = [
        item
        for item in (listing.get("data") or [])
        if isinstance(item, dict) and item.get("ndr_id") and item.get("awb") == awb
    ]
    if not items:
        raise OpsNotFound("No NDR found for this AWB")
    open_items = [i for i in items if str(i.get("status") or "open").lower() == "open"]
    item = open_items[0] if open_items else items[0]
    tms_status = "open" if open_items else str(item.get("status") or "closed")
    try:
        ndr, _created = upsert_ndr(db, item, tms_status=tms_status, now=now)
    except (KeyError, TypeError, ValueError) as exc:
        raise OpsBadGateway("TMS returned an unexpected NDR payload") from exc
    conv, created = start_conversation(db, ndr, settings=settings, now=now)
    return conv, created


# Keep the metric outcome sets referenced so a future UI export can reuse them.
METRIC_OUTCOME_SETS = {
    "resolved": RESOLVED_OUTCOMES,
    "rescued": RESCUED_OUTCOMES,
}

__all__ = [
    "METRIC_OUTCOME_SETS",
    "OpsBadGateway",
    "OpsConflict",
    "OpsError",
    "OpsNotFound",
    "chat_can_send",
    "chat_page_url",
    "chat_state",
    "conversation_detail",
    "list_conversations",
    "list_timeline",
    "send_operator_message",
    "serialize_job",
    "serialize_message",
    "serialize_timeline",
    "start_conversation_from_tms",
    "takeover_conversation",
]
