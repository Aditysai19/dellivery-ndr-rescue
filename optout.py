"""STOP / opt-out suppression list (keyed hash only - never store raw phones)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .clock import now_utc
from .models import Conversation, NdrEvent, OptOut
from .redact import mask_phone, phone_hash


def has_opted_out(db: Session, phone: str | None, secret: str) -> bool:
    if not phone:
        return False
    key = phone_hash(phone, secret)
    return db.scalar(select(OptOut.id).where(OptOut.phone_hash == key)) is not None


def record_optout(
    db: Session,
    *,
    conv: Conversation,
    ndr: NdrEvent | None,
    secret: str,
    now: datetime | None = None,
    source: str = "stop",
) -> OptOut:
    """Insert one opt-out row per phone hash (idempotent under repeated STOP)."""
    phone = (ndr.customer_phone if ndr is not None else None) or ""
    key = phone_hash(phone or conv.awb, secret)
    existing = db.scalar(select(OptOut).where(OptOut.phone_hash == key))
    if existing is not None:
        if existing.conversation_id is None:
            existing.conversation_id = conv.id
        return existing
    row = OptOut(
        phone_hash=key,
        phone_masked=mask_phone(phone),
        awb=conv.awb,
        ndr_id=conv.ndr_id,
        conversation_id=conv.id,
        source=source,
        created_at=now or now_utc(),
    )
    db.add(row)
    db.flush()
    return row
