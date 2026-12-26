"""Ingestion tests: multi-page fetch, dedupe, duplicate webhook deliveries."""

from __future__ import annotations

from sqlalchemy import func, select

from app.ingest import poll_open_ndrs, upsert_ndr
from app.models import NdrEvent, TimelineEvent
from tests.fake_tms import FakeTMS
from tests.helpers import make_client


def _count(db, model, *where) -> int:
    stmt = select(func.count()).select_from(model)
    for cond in where:
        stmt = stmt.where(cond)
    return int(db.scalar(stmt) or 0)


def test_poll_fetches_all_pages_and_dedupes_on_second_poll(db):
    fake = FakeTMS()
    for i in range(125):
        fake.add_ndr(f"DLV2607{i:06d}")
    client = make_client(fake)

    first = poll_open_ndrs(db, client)

    assert (first.pages, first.seen, first.created, first.updated) == (3, 125, 125, 0)
    assert _count(db, NdrEvent) == 125
    assert _count(db, TimelineEvent, TimelineEvent.event == "ndr.ingested") == 125

    second = poll_open_ndrs(db, client)

    assert (second.pages, second.seen, second.created, second.updated) == (3, 125, 0, 125)
    assert _count(db, NdrEvent) == 125
    assert _count(db, TimelineEvent, TimelineEvent.event == "ndr.ingested") == 125


def test_duplicate_webhook_delivery_is_ignored(db):
    fake = FakeTMS()
    ndr = fake.add_ndr("DLV2607100001", ndr_id="NDR0001")
    client = make_client(fake)
    assert poll_open_ndrs(db, client).created == 1

    # The same webhook payload delivered three times (retries / poll overlap).
    results = [upsert_ndr(db, ndr) for _ in range(3)]
    db.commit()

    assert [created for _row, created in results] == [False, False, False]
    assert _count(db, NdrEvent) == 1
    assert _count(db, TimelineEvent, TimelineEvent.event == "ndr.ingested") == 1


def test_poll_picks_up_ndr_created_after_previous_poll(db):
    fake = FakeTMS()
    fake.add_ndr("DLV2607100001")
    client = make_client(fake)
    poll_open_ndrs(db, client)
    assert _count(db, NdrEvent) == 1

    # A sandbox NDR arrives (simulating a webhook wake-up -> poll the feed).
    created = client.create_sandbox_ndr("CUSTOMER_NOT_REACHABLE", language="hi")
    result = poll_open_ndrs(db, client)

    assert result.created == 1
    assert result.updated == 1
    row = db.scalar(select(NdrEvent).where(NdrEvent.ndr_id == created["ndr_id"]))
    assert row is not None and row.reason_code == "CUSTOMER_NOT_REACHABLE"
    assert row.preferred_language == "hi"
    assert row.customer_name == "Test User"


def test_upsert_stores_parsed_fields_and_pii_only_in_db_columns(db):
    fake = FakeTMS()
    ndr = fake.add_ndr(
        "DLV2607100001", phone="9167021521", name="Kavya Sharma",
        pincode="400013", cod_amount=399, reason_code="CUSTOMER_NOT_REACHABLE",
    )
    row, created = upsert_ndr(db, ndr)
    db.commit()

    assert created
    assert row.ndr_id == "NDR00001"
    assert row.awb == "DLV2607100001"
    assert row.customer_phone == "9167021521"
    assert row.customer_name == "Kavya Sharma"
    assert row.address_pincode == "400013"
    assert row.cod_amount == 399
    assert row.attempted_at is not None and row.attempted_at.year == 2026
    assert row.items_json == [{"sku": "SKU1", "name": "Kurta", "qty": 1}]

    # The audit timeline row must not contain the phone or the name.
    events = db.scalars(select(TimelineEvent)).all()
    assert len(events) == 1
    assert "9167021521" not in events[0].detail
    assert "Kavya" not in events[0].detail


def test_upsert_refreshes_fields_and_status_without_duplicating(db):
    fake = FakeTMS()
    ndr = fake.add_ndr("DLV2607100001", city="Mumbai")
    row, _ = upsert_ndr(db, ndr, tms_status="open")
    db.commit()

    ndr2 = dict(ndr, courier_remark="second try", address=dict(ndr["address"], city="Thane"))
    row2, created = upsert_ndr(db, ndr2, tms_status="closed")
    db.commit()

    assert not created and row2.id == row.id
    assert row2.courier_remark == "second try"
    assert row2.address_city == "Thane"
    assert row2.tms_status == "closed"
    assert _count(db, NdrEvent) == 1


def test_poll_max_pages_stops_early_and_remaining_pages_are_picked_up_later(db):
    fake = FakeTMS()
    for i in range(120):
        fake.add_ndr(f"DLV2607{i:06d}")
    client = make_client(fake)

    partial = poll_open_ndrs(db, client, max_pages=1)
    assert partial.pages == 1 and partial.created == 50 and _count(db, NdrEvent) == 50

    rest = poll_open_ndrs(db, client)
    assert rest.pages == 3 and rest.created == 70 and rest.updated == 50
    assert _count(db, NdrEvent) == 120
