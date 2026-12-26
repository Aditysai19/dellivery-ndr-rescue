"""Per-shipment timeline writer. Details are redacted so no PII leaks into audit rows."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .clock import now_utc
from .models import TimelineEvent
from .redact import redact_for_log


def add_event(
    db: Session,
    *,
    awb: str,
    event: str,
    actor: str = "system",
    detail: str = "",
    ndr_id: Optional[str] = None,
    conversation_id: Optional[int] = None,
    meta: Optional[dict[str, Any]] = None,
    at: Optional[datetime] = None,
) -> TimelineEvent:
    row = TimelineEvent(
        awb=awb,
        ndr_id=ndr_id,
        conversation_id=conversation_id,
        at=at or now_utc(),
        actor=actor,
        event=event,
        detail=redact_for_log(detail)[:1000],
        meta_json=meta,
    )
    db.add(row)
    return row


def get_timeline(db: Session, awb: str) -> list[TimelineEvent]:
    return list(
        db.scalars(
            select(TimelineEvent)
            .where(TimelineEvent.awb == awb)
            .order_by(TimelineEvent.at.asc(), TimelineEvent.id.asc())
        ).all()
    )
