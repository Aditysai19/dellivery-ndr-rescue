"""Shared test helpers (fake clock, client factory, DB seeding)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.ingest import upsert_ndr
from app.models import Conversation, NdrEvent
from app.tms.client import TmsClient
from app.tms.ratelimit import KeyedRateLimiter
from tests.fake_tms import FakeTMS

# Fake key that only exists in tests; used to prove it never appears in logs/errors.
TEST_API_KEY = "tms_fakekey_0123456789abcdef"


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


def make_client(
    fake: FakeTMS,
    clock: FakeClock | None = None,
    *,
    max_retries: int = 3,
    rate_limit: int = 1000,
    **kwargs: Any,
) -> TmsClient:
    clock = clock or FakeClock()
    limiter = KeyedRateLimiter(
        limit=rate_limit, window_seconds=60.0,
        time_fn=clock.monotonic, sleep_fn=clock.sleep,
    )
    return TmsClient(
        "https://tms.test",
        TEST_API_KEY,
        max_retries=max_retries,
        backoff_base=0.5,
        backoff_max=8.0,
        timeout=5.0,
        limiter=limiter,
        transport=fake.transport(),
        sleep_fn=clock.sleep,
        rand_fn=lambda: 1.0,  # deterministic backoff (full delay)
        **kwargs,
    )


def seed_conversation(
    fake: FakeTMS,
    db: Session,
    awb: str = "DLV2607100001",
    *,
    reason_code: str = "FUTURE_DELIVERY_REQUESTED",
    pincode: str = "400013",
) -> tuple[NdrEvent, Conversation]:
    """Create a fake shipment/NDR in the TMS and a matching conversation row."""
    ndr, _shipment = fake.add_shipment(awb, reason_code=reason_code, pincode=pincode)
    event, created = upsert_ndr(db, ndr)
    assert created
    conv = Conversation(
        ndr_id=event.ndr_id, awb=awb, brand=event.brand, reason_code=event.reason_code
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)
    return event, conv
