"""NDR ingestion: upsert deduped NDR events and poll the TMS feed page by page."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import timeline
from .clock import now_utc, parse_iso_utc
from .models import NdrEvent
from .tms.client import TmsClient


def _iso_or_none(value: Any) -> datetime | None:
    if not value:
        return None
    return parse_iso_utc(str(value))


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def upsert_ndr(
    db: Session,
    payload: dict[str, Any],
    *,
    tms_status: str = "open",
    now: datetime | None = None,
) -> tuple[NdrEvent, bool]:
    """Insert or refresh one NDR, deduped by ndr_id.

    Returns (row, created). A duplicate (poll overlap or repeated webhook) does
    not create a second row and does not add a second `ndr.ingested` timeline event.
    """
    now = now or now_utc()
    ndr_id = str(payload["ndr_id"])
    awb = str(payload["awb"])
    customer = payload.get("customer") or {}
    address = payload.get("address") or {}

    existing = db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == ndr_id))
    if existing is not None:
        existing.last_seen_at = now
        if tms_status:
            existing.tms_status = tms_status
        for attr, value in (
            ("brand", payload.get("brand")),
            ("courier_remark", payload.get("courier_remark")),
            ("attempt_no", _int_or_none(payload.get("attempt_no"))),
            ("attempted_at", _iso_or_none(payload.get("attempted_at"))),
            ("payment_mode", payload.get("payment_mode")),
            ("cod_amount", _int_or_none(payload.get("cod_amount"))),
            ("customer_name", customer.get("name")),
            ("customer_phone", customer.get("phone")),
            ("preferred_language", customer.get("preferred_language")),
            ("address_line1", address.get("line1")),
            ("address_city", address.get("city")),
            ("address_pincode", address.get("pincode")),
            ("items_json", payload.get("items")),
        ):
            if value is not None:
                setattr(existing, attr, value)
        db.flush()
        return existing, False

    event = NdrEvent(
        ndr_id=ndr_id,
        awb=awb,
        brand=payload.get("brand") or "default",
        reason_code=payload.get("reason_code") or "UNKNOWN",
        courier_remark=payload.get("courier_remark"),
        attempt_no=_int_or_none(payload.get("attempt_no")),
        attempted_at=_iso_or_none(payload.get("attempted_at")),
        payment_mode=payload.get("payment_mode"),
        cod_amount=_int_or_none(payload.get("cod_amount")),
        customer_name=customer.get("name"),
        customer_phone=customer.get("phone"),
        preferred_language=customer.get("preferred_language"),
        address_line1=address.get("line1"),
        address_city=address.get("city"),
        address_pincode=address.get("pincode"),
        items_json=payload.get("items") or [],
        tms_status=tms_status or "open",
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(event)
    db.flush()
    timeline.add_event(
        db,
        awb=awb,
        ndr_id=ndr_id,
        event="ndr.ingested",
        actor="system",
        detail=f"NDR {ndr_id} ingested ({event.reason_code})",
        at=now,
    )
    return event, True


@dataclass
class PollResult:
    pages: int = 0
    seen: int = 0
    created: int = 0
    updated: int = 0


def poll_open_ndrs(
    db: Session, client: TmsClient, *, max_pages: int | None = None
) -> PollResult:
    """Fetch the open NDR feed page by page and upsert every event.

    Pages are committed one by one, so a restart mid-poll loses nothing and the
    next poll simply dedupes by ndr_id. `next_page` drives pagination; a null
    value marks the last page.
    """
    result = PollResult()
    for payload in client.iter_ndr_pages(status="open"):
        items = payload["data"]
        for item in items:
            _row, created = upsert_ndr(db, item, tms_status="open")
            result.seen += 1
            if created:
                result.created += 1
            else:
                result.updated += 1
        db.commit()
        result.pages += 1
        if max_pages is not None and result.pages >= max_pages:
            break
    return result
