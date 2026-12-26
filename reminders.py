"""Persisted reminders: one row per conversation, quiet-hours aware, worker tick.

Rules (docs/discovery.md rows 7 and 9):
  * one reminder about `reminder_delay_minutes` (60) after the opening message;
  * due time landing in quiet hours 21:00-09:00 IST moves to 09:00 IST;
  * 2 h grace window; still pending at 09:00 -> lateness counted from 09:00
    (so the deadline is 11:00), after that MISSED + human handover;
  * before sending, re-check: no customer reply, no STOP, no human takeover,
    shipment still open (`status == NDR`, not opted out).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import timeline
from .clock import ensure_utc, now_utc, to_ist
from .config import Settings, get_settings
from .models import Conversation, NdrEvent, Reminder, WriteJob
from .optout import has_opted_out
from .rules import compute_reminder_schedule, reminder_action
from .tms.client import TmsClient
from .tms.errors import TmsError, TmsNotFoundError

TERMINAL_CONVERSATION_STATUSES = (
    "resolved", "rto", "opted_out", "closed", "handed_over",
)


def schedule_reminder(
    db: Session,
    conv: Conversation,
    *,
    start_at: datetime | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> Reminder:
    """Create the single reminder row for a conversation (idempotent)."""
    existing = db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id))
    if existing is not None:
        return existing
    settings = settings or get_settings()
    now = ensure_utc(now or now_utc())
    start = ensure_utc(start_at or conv.first_contacted_at or conv.created_at or now)
    sched = compute_reminder_schedule(
        start,
        delay_minutes=settings.reminder_delay_minutes,
        grace_hours=settings.reminder_grace_hours,
        quiet_start=settings.quiet_start_hour_ist,
        quiet_end=settings.quiet_end_hour_ist,
    )
    row = Reminder(
        conversation_id=conv.id,
        due_at=sched.due_at,
        deadline_at=sched.deadline_at,
        status="scheduled",
        created_at=now,
    )
    db.add(row)
    db.flush()
    timeline.add_event(
        db,
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        actor="system",
        event="reminder.scheduled",
        detail=(
            f"Reminder due {to_ist(sched.due_at).isoformat()} "
            f"(deadline {to_ist(sched.deadline_at).isoformat()} IST)"
        ),
        meta={"reminder_id": row.id},
        at=now,
    )
    return row


def _mark_cancelled(
    db: Session, r: Reminder, conv: Conversation | None, note: str, now: datetime
) -> None:
    r.status = "cancelled"
    r.note = note[:200]
    db.flush()
    if conv is not None:
        timeline.add_event(
            db,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            conversation_id=conv.id,
            actor="system",
            event="reminder.cancelled",
            detail=f"Reminder cancelled: {note}",
            meta={"reminder_id": r.id, "reason": note[:64]},
            at=now,
        )


def cancel_reminder(
    db: Session,
    conversation_id: int,
    *,
    note: str = "cancelled",
    now: datetime | None = None,
) -> Reminder | None:
    row = db.scalar(select(Reminder).where(Reminder.conversation_id == conversation_id))
    if row is not None and row.status == "scheduled":
        conv = db.get(Conversation, conversation_id)
        _mark_cancelled(db, row, conv, note, ensure_utc(now or now_utc()))
    return row


@dataclass
class ReminderTickResult:
    sent: int = 0
    missed: int = 0
    cancelled: int = 0
    deferred: int = 0
    skipped: int = 0
    errors: int = 0


def run_reminder_tick(
    db: Session,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    client_for: Callable[[Conversation], TmsClient | None] | None = None,
    secret: str = "",
) -> ReminderTickResult:
    """Process every scheduled reminder once. Safe to call repeatedly."""
    from . import agent  # local import: agent imports this module for scheduling

    settings = settings or get_settings()
    now = ensure_utc(now or now_utc())
    result = ReminderTickResult()
    rows = list(
        db.scalars(
            select(Reminder).where(Reminder.status == "scheduled").order_by(Reminder.id.asc())
        ).all()
    )
    for r in rows:
        conv = db.get(Conversation, r.conversation_id)
        if conv is None:
            r.status = "cancelled"
            r.note = "missing_conversation"
            result.cancelled += 1
            db.commit()
            continue
        if conv.human_takeover:
            _mark_cancelled(db, r, conv, "human_takeover", now)
            result.cancelled += 1
            db.commit()
            continue
        if conv.status in TERMINAL_CONVERSATION_STATUSES or conv.outcome is not None:
            _mark_cancelled(db, r, conv, "conversation_closed", now)
            result.cancelled += 1
            db.commit()
            continue
        if conv.last_customer_at is not None:
            _mark_cancelled(db, r, conv, "customer_replied", now)
            result.cancelled += 1
            db.commit()
            continue
        ndr = db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == conv.ndr_id))
        if ndr is not None and has_opted_out(db, ndr.customer_phone, secret):
            _mark_cancelled(db, r, conv, "opted_out", now)
            result.cancelled += 1
            db.commit()
            continue

        action = reminder_action(
            now, r.due_at, r.deadline_at,
            quiet_start=settings.quiet_start_hour_ist,
            quiet_end=settings.quiet_end_hour_ist,
        )
        if action == "not_due":
            continue
        if action == "defer":
            result.deferred += 1
            continue

        # Re-check the shipment with the TMS right before sending.
        client = client_for(conv) if client_for is not None else None
        if client is None:
            result.skipped += 1
            continue
        try:
            shipment = client.get_shipment(conv.awb)
        except TmsNotFoundError:
            _mark_cancelled(db, r, conv, "shipment_not_found", now)
            result.cancelled += 1
            db.commit()
            continue
        except TmsError:
            # Unknown state: leave it scheduled and try again on the next tick.
            result.errors += 1
            continue

        status = str(shipment.get("status") or "").upper()
        if shipment.get("opted_out") is True:
            _mark_cancelled(db, r, conv, "shipment_opted_out", now)
            result.cancelled += 1
            db.commit()
            continue
        if status != "NDR":
            _mark_cancelled(db, r, conv, f"shipment_{status.lower() or 'closed'}", now)
            result.cancelled += 1
            db.commit()
            continue

        if action == "send":
            r.status = "sent"
            r.sent_at = now
            r.note = "sent"
            timeline.add_event(
                db,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                conversation_id=conv.id,
                actor="system",
                event="reminder.sent",
                detail="Reminder sent (no customer reply yet, shipment still open)",
                meta={"reminder_id": r.id},
                at=now,
            )
            agent.send_template(db, conv, "reminder", now=now)
            db.commit()
            result.sent += 1
        elif action == "missed":
            r.status = "missed"
            r.note = "grace_expired"
            timeline.add_event(
                db,
                awb=conv.awb,
                ndr_id=conv.ndr_id,
                conversation_id=conv.id,
                actor="system",
                event="reminder.missed",
                detail="Reminder still unsent after the grace window; handing over to a human",
                meta={"reminder_id": r.id},
                at=now,
            )
            agent.handover(db, conv, reason="reminder_missed", now=now)
            db.commit()
            result.missed += 1
    return result


__all__ = [
    "ReminderTickResult",
    "TERMINAL_CONVERSATION_STATUSES",
    "cancel_reminder",
    "run_reminder_tick",
    "schedule_reminder",
]
