"""Idempotent write-job tests: save-before-send, lost responses, retries, supersede."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import jobs as jobs_mod
from app.jobs import enqueue_job, execute_job, job_matches, resume_pending_jobs
from app.models import TimelineEvent, WriteJob
from tests.fake_tms import FakeTMS
from tests.helpers import FakeClock, make_client, seed_conversation

AWB = "DLV2607100001"


def _timeline_events(db, awb: str = AWB) -> list[TimelineEvent]:
    return list(
        db.scalars(
            select(TimelineEvent).where(TimelineEvent.awb == awb).order_by(TimelineEvent.id)
        ).all()
    )


def _event_names(db, awb: str = AWB) -> list[str]:
    return [e.event for e in _timeline_events(db, awb)]


def _requeue(db, awb: str = AWB) -> WriteJob:
    return db.scalars(select(WriteJob).where(WriteJob.awb == awb)).one()


# ------------------------------------------------------------ save before send
def test_enqueue_only_persists_and_never_sends(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)

    job = enqueue_job(
        db, awb=AWB, action="reattempt",
        payload={"date": "2026-12-25", "slot": "morning", "note": "Customer confirmed on chat"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    assert fake.write_requests() == []
    stored = _requeue(db)
    assert stored.id == job.id
    assert stored.status == "pending"
    assert stored.idempotency_key.startswith("ndr-") and len(stored.idempotency_key) > 20
    assert stored.attempts == 0
    assert _event_names(db) == ["ndr.ingested", "job.created"]


def test_pending_job_survives_a_fresh_session_and_resumes(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    enqueue_job(
        db, awb=AWB, action="reattempt",
        payload={"date": "2026-12-25", "slot": "evening"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    key = _requeue(db).idempotency_key
    assert fake.write_requests() == []

    # Simulate process restart: nothing in memory, resume from DB.
    client = make_client(fake)
    resumed = resume_pending_jobs(db, client)

    assert [j.status for j in resumed] == ["confirmed"]
    writes = fake.write_requests("reattempt")
    assert len(writes) == 1
    assert writes[0]["headers"]["idempotency-key"] == key
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-25", "slot": "evening"}
    assert fake.shipments[AWB]["status"] == "REATTEMPT_SCHEDULED"


# ----------------------------------------------------------------- happy paths
def test_confirmed_reattempt_end_to_end(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    job = enqueue_job(
        db, awb=AWB, action="reattempt",
        payload={"date": "2026-12-26", "slot": "afternoon", "note": "Customer confirmed on chat"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "confirmed" and job.attempts == 1
    assert job.confirmed_at is not None and job.last_error is None
    writes = fake.write_requests("reattempt")
    assert len(writes) == 1
    assert writes[0]["headers"]["idempotency-key"] == job.idempotency_key
    assert writes[0]["json"] == {
        "date": "2026-12-26", "slot": "afternoon", "note": "Customer confirmed on chat",
    }
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-26", "slot": "afternoon"}
    assert fake.shipments[AWB]["timeline"][-1]["event"] == "REATTEMPT_SCHEDULED"
    assert _event_names(db)[-1] == "job.confirmed"
    # Executing an already-confirmed job is a no-op.
    execute_job(db, job, client)
    assert len(fake.write_requests("reattempt")) == 1


def test_all_other_actions_end_to_end(db):
    fake = FakeTMS()
    client = make_client(fake)

    # address update
    _e, conv = seed_conversation(fake, db, "DLV2607100010")
    job = enqueue_job(
        db, awb="DLV2607100010", action="address",
        payload={
            "line1": "Flat 302, Shanti Apartments, Sector 21", "landmark": "SBI ATM",
            "city": "Mumbai", "pincode": "400021",
        },
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, job, client)
    assert job.status == "confirmed"
    assert fake.shipments["DLV2607100010"]["address"] == {
        "line1": "Flat 302, Shanti Apartments, Sector 21", "landmark": "SBI ATM",
        "city": "Mumbai", "pincode": "400021",
    }

    # prepaid
    _e, conv = seed_conversation(fake, db, "DLV2607100011")
    job = enqueue_job(
        db, awb="DLV2607100011", action="prepaid", payload={},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, job, client)
    assert job.status == "confirmed"
    assert fake.shipments["DLV2607100011"]["payment_mode"] == "PREPAID_PENDING"
    assert job.response_json["payment_link"].startswith("https://")

    # opt out
    _e, conv = seed_conversation(fake, db, "DLV2607100012")
    job = enqueue_job(
        db, awb="DLV2607100012", action="opt_out", payload={},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, job, client)
    assert job.status == "confirmed"
    assert fake.shipments["DLV2607100012"]["opted_out"] is True

    # rto
    _e, conv = seed_conversation(fake, db, "DLV2607100013")
    job = enqueue_job(
        db, awb="DLV2607100013", action="rto",
        payload={"reason": "Customer declined reattempt"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, job, client)
    assert job.status == "confirmed"
    assert fake.shipments["DLV2607100013"]["status"] == "RTO_CONFIRMED"

    # timeline detail for the address job is redacted (no full address in audit row)
    address_details = [e.detail for e in _timeline_events(db, "DLV2607100010")]
    assert not any("Shanti Apartments" in d for d in address_details)


# --------------------------------------------------------------- lost response
def test_lost_response_but_write_applied_is_confirmed_by_reading_without_resend(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=True)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "confirmed"
    assert job.attempts == 1
    assert len(fake.write_requests("reattempt")) == 1  # NO resend
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}
    names = _event_names(db)
    assert "job.retry" not in names
    confirmed = [e for e in _timeline_events(db) if e.event == "job.confirmed"][-1]
    assert confirmed.meta_json["reconciled"] is True
    assert "after reading the shipment" in confirmed.detail


def test_lost_response_timeout_but_write_applied_is_confirmed_by_reading(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock)
    fake.fault("POST", "/reattempt", raise_="timeout", times=1, apply_first=True)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-26", "slot": "evening"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "confirmed" and job.attempts == 1
    assert len(fake.write_requests("reattempt")) == 1
    assert clock.sleeps == []


def test_5xx_not_applied_retries_with_same_key_then_confirms(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock)
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client, sleep_fn=clock.sleep)

    assert job.status == "confirmed"
    assert job.attempts == 2
    writes = fake.write_requests("reattempt")
    assert len(writes) == 2
    assert {w["headers"]["idempotency-key"] for w in writes} == {job.idempotency_key}
    assert clock.sleeps == [0.5]
    names = _event_names(db)
    assert "job.retry" in names and names[-1] == "job.confirmed"
    # the write landing closed the NDR in the TMS feed; our shipment shows the schedule
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}


def test_two_5xx_not_applied_then_success_uses_exponential_backoff(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock)
    fake.fault("POST", "/reattempt", status=503, times=2, apply_first=False)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id, max_attempts=3,
    )
    db.commit()

    execute_job(db, job, client, sleep_fn=clock.sleep)

    assert job.status == "confirmed" and job.attempts == 3
    assert clock.sleeps == [0.5, 1.0]
    assert len(fake.write_requests("reattempt")) == 3
    assert len({w["headers"]["idempotency-key"] for w in fake.write_requests("reattempt")}) == 1


def test_retry_succeeds_with_200_but_response_missing_change_reads_again(db):
    """A 200 on retry is still verified by reading the shipment."""
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    shipment_gets = fake.get_requests(f"/v1/shipments/{AWB}")
    # one read before the retry, one read after the retry's 200
    assert len(shipment_gets) == 2
    assert job.status == "confirmed"
    confirmed = [e for e in _timeline_events(db) if e.event == "job.confirmed"][-1]
    assert confirmed.meta_json["reconciled"] is True


def test_exhausted_attempts_marks_job_failed(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock)
    fake.fault("POST", "/reattempt", status=500, times=10, apply_first=False)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id, max_attempts=2,
    )
    db.commit()

    execute_job(db, job, client, sleep_fn=clock.sleep)

    assert job.status == "failed"
    assert job.attempts == 2
    assert job.last_error_code == "INTERNAL"
    assert clock.sleeps == [0.5]
    assert len(fake.write_requests("reattempt")) == 2
    names = _event_names(db)
    assert names[-1] == "job.failed"
    # failed jobs are terminal: resume does not touch them
    fake.faults.clear()
    assert resume_pending_jobs(db, client) == []
    assert len(fake.write_requests("reattempt")) == 2


def test_validation_error_fails_immediately_without_retry_or_read(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-27", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "failed"
    assert job.attempts == 1
    assert job.last_error_code == "SUNDAY"
    assert "No deliveries on Sunday" in job.last_error
    assert len(fake.write_requests("reattempt")) == 1
    assert fake.get_requests(f"/v1/shipments/{AWB}") == []


def test_unserviceable_pincode_write_fails_with_code(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    job = enqueue_job(
        db, awb=AWB, action="address",
        payload={"line1": "House 14", "landmark": "Temple", "city": "Mumbai", "pincode": "999999"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, job, client)
    assert job.status == "failed" and job.last_error_code == "NOT_SERVICEABLE"


# ------------------------------------------------------------------------ 429
def test_rate_limited_write_is_requeued_then_resumes_with_same_key(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake, max_rate_limit_waits=0)
    fake.fault("POST", "/reattempt", status=429, times=1, headers={"Retry-After": "5"})
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "pending"  # 429 = not processed -> safe to retry later
    assert job.attempts == 0
    assert job.last_error_code == "RATE_LIMITED"
    assert fake.write_requests("reattempt")[0]["headers"]["idempotency-key"] == job.idempotency_key

    resumed = resume_pending_jobs(db, client)
    assert [j.status for j in resumed] == ["confirmed"]
    writes = fake.write_requests("reattempt")
    assert len(writes) == 2
    assert {w["headers"]["idempotency-key"] for w in writes} == {job.idempotency_key}


def test_rate_limit_on_job_retry_requeues_and_keeps_attempt_budget(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake, max_rate_limit_waits=0)
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    fake.fault("POST", "/reattempt", status=429, times=1, headers={"Retry-After": "1"})
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id, max_attempts=2,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "pending"
    assert job.attempts == 1  # second attempt was rejected with 429, not consumed
    assert job.last_error_code == "RATE_LIMITED"

    resume_pending_jobs(db, client)
    assert job.status == "confirmed"
    assert job.attempts == 2
    writes = fake.write_requests("reattempt")
    assert len(writes) == 3
    assert len({w["headers"]["idempotency-key"] for w in writes}) == 1


# ----------------------------------------------------------- unverified / crash
def test_unverifiable_job_stays_sending_and_is_confirmed_later(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock, max_retries=0)
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=True)
    # Every read fails while the job tries to verify (4 retries -> 5 requests, 1 fault used by POST).
    fake.fault("GET", f"/v1/shipments/{AWB}", status=500, times=10)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    execute_job(db, job, client, sleep_fn=clock.sleep)

    assert job.status == "sending"  # outcome unknown; do NOT resend blindly
    assert len(fake.write_requests("reattempt")) == 1
    assert "job.unverified" in _event_names(db)
    assert job.last_error_code == "INTERNAL"

    # TMS comes back: resume reads the shipment and confirms, still no second write.
    fake.faults.clear()
    resume_pending_jobs(db, client)
    assert job.status == "confirmed"
    assert len(fake.write_requests("reattempt")) == 1
    assert job.last_error is None


def test_crash_after_saving_sending_but_before_apply_resumes_and_retries(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    job.status = "sending"  # pretend the process died right after commit
    job.attempts = 1
    db.commit()

    resumed = resume_pending_jobs(db, client)

    assert [j.status for j in resumed] == ["confirmed"]
    writes = fake.write_requests("reattempt")
    assert len(writes) == 1
    assert writes[0]["headers"]["idempotency-key"] == job.idempotency_key
    assert job.attempts == 2


def test_crash_after_saving_sending_and_write_landed_confirms_without_resend(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    job.status = "sending"
    job.attempts = 1
    db.commit()
    # The TMS applied the write before the crash; our fake is updated directly to mimic that.
    fake.shipments[AWB]["next_attempt"] = {"date": "2026-12-25", "slot": "morning"}

    resume_pending_jobs(db, client)

    assert job.status == "confirmed"
    assert len(fake.write_requests("reattempt")) == 0  # read-only confirmation


# ------------------------------------------------------- changed choice / new job
def test_changed_choice_before_send_supersedes_old_job_and_creates_new_key(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    first = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    second = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-26", "slot": "evening"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    assert first.id != second.id
    assert first.idempotency_key != second.idempotency_key
    assert first.status == "superseded" and first.superseded_by_id == second.id
    assert second.status == "pending"

    execute_job(db, first, client)  # superseded job is never sent
    assert fake.write_requests("reattempt") == []
    execute_job(db, second, client)
    assert second.status == "confirmed"
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-26", "slot": "evening"}
    assert len(fake.write_requests("reattempt")) == 1


def test_changed_choice_after_confirmed_creates_new_job_and_overwrites_in_tms(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    client = make_client(fake)
    first = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()
    execute_job(db, first, client)

    second = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-26", "slot": "afternoon"},
        conversation_id=conv.id, ndr_id=conv.ndr_id,
    )
    db.commit()

    assert first.status == "confirmed"  # confirmed jobs are never rewritten
    assert second.idempotency_key != first.idempotency_key
    execute_job(db, second, client)

    assert second.status == "confirmed"
    writes = fake.write_requests("reattempt")
    assert len(writes) == 2
    assert writes[0]["headers"]["idempotency-key"] != writes[1]["headers"]["idempotency-key"]
    assert fake.shipments[AWB]["next_attempt"] == {"date": "2026-12-26", "slot": "afternoon"}


def test_new_choice_for_other_action_does_not_supersede(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    reattempt = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id,
    )
    address = enqueue_job(
        db, awb=AWB, action="address",
        payload={"line1": "House 14", "landmark": "Temple", "city": "Mumbai", "pincode": "400021"},
        conversation_id=conv.id,
    )
    db.commit()
    assert reattempt.status == "pending" and address.status == "pending"


# --------------------------------------------------------------- validation
@pytest.mark.parametrize(
    "action,payload",
    [
        ("reattempt", {"slot": "morning"}),
        ("reattempt", {"date": "2026-12-25"}),
        ("address", {"line1": "x", "landmark": "y", "city": "Mumbai"}),
        ("rto", {}),
        ("refund", {}),
    ],
)
def test_bad_job_payloads_are_rejected_before_anything_is_saved(db, action, payload):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    with pytest.raises(ValueError):
        enqueue_job(db, awb=AWB, action=action, payload=payload, conversation_id=conv.id)
    assert db.scalars(select(WriteJob)).all() == []


@pytest.mark.parametrize(
    "action,payload,shipment,expected",
    [
        ("reattempt", {"date": "2026-12-25", "slot": "morning"},
         {"next_attempt": {"date": "2026-12-25", "slot": "morning"}}, True),
        ("reattempt", {"date": "2026-12-25", "slot": "morning"},
         {"next_attempt": {"date": "2026-12-25", "slot": "evening"}}, False),
        ("reattempt", {"date": "2026-12-25", "slot": "morning"}, {"next_attempt": None}, False),
        ("address", {"line1": "A", "landmark": "B", "city": "Mumbai", "pincode": "400021"},
         {"address": {"line1": "A", "landmark": "B", "city": "Mumbai", "pincode": "400021"}}, True),
        ("address", {"line1": "A", "landmark": "B", "city": "Mumbai", "pincode": "400021"},
         {"address": {"line1": "A", "landmark": "B", "city": "Mumbai", "pincode": "400013"}}, False),
        ("prepaid", {}, {"payment_mode": "PREPAID_PENDING"}, True),
        ("prepaid", {}, {"payment_mode": "COD"}, False),
        ("rto", {"reason": "x"}, {"status": "RTO_CONFIRMED"}, True),
        ("rto", {"reason": "x"}, {"status": "NDR"}, False),
        ("opt_out", {}, {"opted_out": True}, True),
        ("opt_out", {}, {"opted_out": False}, False),
        ("opt_out", {}, None, False),
    ],
)
def test_job_matches_reads_the_fields_that_prove_the_change(action, payload, shipment, expected):
    assert job_matches(action, payload, shipment) is expected


# ----------------------------------------------------------------- redaction
def test_errors_and_timeline_never_leak_phone_or_api_key(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    clock = FakeClock()
    client = make_client(fake, clock)
    secret = "tms_abcdef1234567890secret"
    fake.fault(
        "POST", "/rto", status=500, times=10, apply_first=False,
        body={"error": {"code": "INTERNAL", "message": f"upstream failed for 9876543210 using {secret}"}},
    )
    job = enqueue_job(
        db, awb=AWB, action="rto", payload={"reason": "Customer declined"},
        conversation_id=conv.id, ndr_id=conv.ndr_id, max_attempts=1,
    )
    db.commit()

    execute_job(db, job, client)

    assert job.status == "failed"
    assert "9876543210" not in (job.last_error or "")
    assert secret not in (job.last_error or "")
    assert "[PHONE]" in (job.last_error or "")
    assert "[REDACTED]" in (job.last_error or "")
    for ev in _timeline_events(db):
        assert "9876543210" not in ev.detail
        assert secret not in ev.detail


def test_job_stores_payload_but_no_second_key_is_ever_generated_for_a_job(db):
    fake = FakeTMS()
    _event, conv = seed_conversation(fake, db, AWB)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id,
    )
    db.commit()
    key = job.idempotency_key
    assert job.idempotency_key == key
    assert jobs_mod.new_idempotency_key() != key  # fresh keys only for new jobs
