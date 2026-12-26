"""Shared helpers for Part 2 tests (state machine, reminders, worker, app)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.agent import handle_customer_message, start_conversation
from app.config import Settings
from app.ingest import upsert_ndr
from app.llm.rules import RulesExtractor
from app.models import Conversation, NdrEvent
from app.tms.client import TmsClient
from tests.fake_tms import FakeTMS
from tests.helpers import TEST_API_KEY, FakeClock, make_client

# 12:00 IST on Thursday 24 Dec 2026 (same reference day as the eval clock pin).
NOW0 = datetime(2026, 12, 24, 6, 30, tzinfo=timezone.utc)
TEST_SECRET = "part2-test-secret"


def at(*, minutes: int = 0, seconds: int = 0, hours: int = 0, days: int = 0) -> datetime:
    return NOW0 + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def make_settings(**overrides: Any) -> Settings:
    """Hermetic settings: no .env, no real keys, worker off, quiet hours defaults."""
    base: dict[str, Any] = {
        "tms_api_key": TEST_API_KEY,
        "session_secret": TEST_SECRET,
        "gemini_api_key": "",
        "llm_provider": "auto",
        "enable_eval_hooks": False,
        "background_worker_enabled": False,
        "tms_poll_enabled": False,
        "auto_start_conversations": False,
        "reminder_delay_minutes": 60,
        "reminder_grace_hours": 2,
        "quiet_start_hour_ist": 21,
        "quiet_end_hour_ist": 9,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def fake_client(fake: FakeTMS, clock: FakeClock | None = None, **kwargs: Any) -> TmsClient:
    return make_client(fake, clock or FakeClock(), **kwargs)


def make_conversation(
    db: Session,
    fake: FakeTMS,
    awb: str = "DLV2607100001",
    *,
    reason_code: str = "FUTURE_DELIVERY_REQUESTED",
    language: str | None = None,
    cod_amount: int = 399,
    pincode: str = "400013",
    line1: str = "108, Civil Lines",
    city: str = "Mumbai",
    name: str = "Kavya Sharma",
    phone: str = "9167021521",
    now: datetime = NOW0,
    settings: Settings | None = None,
    start: bool = True,
) -> tuple[NdrEvent, Conversation | None]:
    # ndr_id is tied to the AWB so several FakeTMS instances can share one test DB.
    ndr_raw, _shipment = fake.add_shipment(
        awb,
        ndr_id=f"NDR-{awb}",
        reason_code=reason_code,
        language=language,
        cod_amount=cod_amount,
        pincode=pincode,
        line1=line1,
        city=city,
        name=name,
        phone=phone,
    )
    event, created = upsert_ndr(db, ndr_raw, now=now)
    assert created
    if not start:
        db.commit()
        return event, None
    conv, conv_created = start_conversation(
        db, event, settings=settings or make_settings(), now=now
    )
    assert conv_created
    db.commit()
    return event, conv


def say(
    db: Session,
    conv: Conversation,
    text: str,
    client: TmsClient,
    *,
    extractor: Any | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    secret: str | None = None,
):
    """Send one customer message through the real state machine."""
    return handle_customer_message(
        db,
        conv,
        text,
        client=client,
        extractor=extractor if extractor is not None else RulesExtractor(),
        settings=settings or make_settings(),
        now=now or NOW0,
        secret=secret if secret is not None else TEST_SECRET,
        backoff_base=0.0,
        backoff_max=0.0,
    )


def spy_extractor(
    calls: list[dict[str, Any]],
    *,
    intent: str = "other",
    day_offset: int | None = None,
    slot: str | None = None,
    date_iso: str | None = None,
) -> Callable[..., Any]:
    """Build an extractor whose extract() records every argument it receives."""
    from app.llm.base import BaseExtractor, Extraction

    class SpyExtractor(BaseExtractor):
        name = "spy"

        def extract(self, masked_text, *, language="en", today=None, reason_code="", context=None):
            calls.append(
                {
                    "masked_text": masked_text,
                    "language": language,
                    "today": today,
                    "reason_code": reason_code,
                    "context": dict(context or {}),
                }
            )
            return Extraction(
                intent=intent, day_offset=day_offset, slot=slot, date_iso=date_iso
            )

    return SpyExtractor()
