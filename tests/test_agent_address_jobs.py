"""Address collection/validation and write-job reconciliation through the agent."""

from __future__ import annotations

from sqlalchemy import select

from app.models import Message, Reminder, TimelineEvent, WriteJob
from app.worker import run_tick
from tests.part2_helpers import NOW0, make_client, make_conversation, make_settings, say, spy_extractor
from tests.fake_tms import FakeTMS
from tests.helpers import FakeClock

AWB = "DLV2607100001"


def templates(db, conv):
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    ).all()
    return [m.template_id for m in rows]


def jobs(db):
    return list(db.scalars(select(WriteJob).order_by(WriteJob.id)).all())


def event_names(db, conv):
    rows = db.scalars(
        select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id).order_by(TimelineEvent.id)
    ).all()
    return [r.event for r in rows]


# ------------------------------------------------------------------ address
def test_address_multi_turn_collects_line1_landmark_pincode_then_confirms_and_writes(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)

    reply = say(db, conv, "I want to change my address", client)
    assert reply.template == "ask_address"
    assert conv.draft_json == {"kind": "address", "awaiting": "fields"}
    assert fake.write_requests() == []

    reply = say(db, conv, "Flat 302, Shanti Apartments, Sector 21", client)
    assert reply.template == "need_landmark"
    assert conv.draft_json["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert not conv.draft_json.get("landmark") and not conv.draft_json.get("pincode")
    assert fake.get_requests("/v1/pincodes/") == []

    reply = say(db, conv, "near SBI ATM", client)
    assert reply.template == "need_pincode"
    assert conv.draft_json["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert conv.draft_json["landmark"] == "SBI ATM"
    assert not conv.draft_json.get("pincode")
    assert fake.get_requests("/v1/pincodes/") == []

    reply = say(db, conv, "400021", client)
    assert reply.template == "confirm_address"
    draft = conv.draft_json
    assert draft["awaiting"] == "confirm" and draft["kind"] == "address"
    assert draft["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert draft["landmark"] == "SBI ATM"
    assert draft["city"] == "Mumbai"  # default from the NDR when the customer doesn't name a city
    assert draft["pincode"] == "400021"
    for piece in ("Flat 302, Shanti Apartments, Sector 21", "SBI ATM", "Mumbai", "400021"):
        assert piece in reply.text
    assert len(fake.get_requests("/v1/pincodes/400021")) == 1
    assert fake.write_requests() == [] and jobs(db) == []

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_address"
    assert reply.status == "resolved" and reply.outcome == "address_update"
    assert conv.status == "resolved" and conv.outcome == "address_update"
    writes = fake.write_requests("address", AWB)
    assert len(writes) == 1
    assert writes[0]["json"] == {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "city": "Mumbai",
        "pincode": "400021",
    }
    assert writes[0]["headers"]["idempotency-key"] == jobs(db)[0].idempotency_key
    assert fake.shipments[AWB]["address"] == writes[0]["json"]
    # address write keeps the shipment in NDR (not closed) and the NDR open
    assert fake.shipments[AWB]["status"] == "NDR"
    ship_timeline = [t["event"] for t in fake.shipments[AWB]["timeline"]]
    assert "ADDRESS_UPDATED" in ship_timeline


def test_address_in_one_message_with_customer_supplied_city(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)

    reply = say(db, conv, "change my address to Flat 7, Lake View, near Metro Station, Pune, 411021", client)
    assert reply.template == "confirm_address"
    draft = conv.draft_json
    assert draft["line1"] == "Flat 7, Lake View"
    assert draft["landmark"] == "Metro Station"
    assert draft["city"] == "Pune"  # customer city wins over the NDR city
    assert draft["pincode"] == "411021"
    assert "Pune" in reply.text and "Metro Station" in reply.text
    assert fake.get_requests("/v1/pincodes/411021")
    assert fake.write_requests() == []

    reply = say(db, conv, "haan", client)
    assert reply.template == "confirmed_address"
    writes = fake.write_requests("address", AWB)
    assert len(writes) == 1
    assert writes[0]["json"] == {
        "line1": "Flat 7, Lake View",
        "landmark": "Metro Station",
        "city": "Pune",
        "pincode": "411021",
    }
    assert fake.shipments[AWB]["address"]["city"] == "Pune"


def test_address_bad_five_digit_pincode_rejected_locally_parts_kept_then_fixed(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "I want to change my address", client)

    reply = say(db, conv, "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 41102", client)
    assert reply.template == "invalid_pincode"
    draft = conv.draft_json
    assert draft["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert draft["landmark"] == "SBI ATM"
    assert "pincode" not in draft and draft["awaiting"] == "pincode"
    assert fake.get_requests("/v1/pincodes/") == []  # rejected locally, never sent to TMS
    assert fake.write_requests() == []
    assert "address.invalid_pincode" in event_names(db, conv)

    reply = say(db, conv, "400021", client)
    assert reply.template == "confirm_address"
    assert conv.draft_json["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert conv.draft_json["landmark"] == "SBI ATM"
    assert conv.draft_json["pincode"] == "400021"

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_address"
    writes = fake.write_requests("address", AWB)
    assert len(writes) == 1
    assert writes[0]["json"]["pincode"] == "400021"
    assert writes[0]["json"]["landmark"] == "SBI ATM"
    assert writes[0]["json"]["line1"] == "Flat 302, Shanti Apartments, Sector 21"


def test_address_unserviceable_pincode_keeps_parts_and_recovers_with_new_pincode(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)

    reply = say(db, conv, "Flat 9, Lake View, near Metro Station, 999999", client)
    # first message without any address request just offers the address flow? No:
    # line1+landmark+pincode parse as address fields -> collected directly.
    assert reply.template == "unserviceable_pincode"
    assert "999999" in reply.text
    draft = conv.draft_json
    assert draft["line1"] == "Flat 9, Lake View" and draft["landmark"] == "Metro Station"
    assert "pincode" not in draft
    assert len(fake.get_requests("/v1/pincodes/999999")) == 1
    assert fake.write_requests() == []
    assert "address.unserviceable_pincode" in event_names(db, conv)

    reply = say(db, conv, "400021", client)
    assert reply.template == "confirm_address"
    assert conv.draft_json["pincode"] == "400021" and conv.draft_json["line1"] == "Flat 9, Lake View"
    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_address"
    writes = fake.write_requests("address", AWB)
    assert len(writes) == 1
    assert writes[0]["json"] == {
        "line1": "Flat 9, Lake View", "landmark": "Metro Station", "city": "Mumbai", "pincode": "400021",
    }


def test_address_missing_line1_is_requested_then_merged_with_saved_parts(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "change my address", client)

    reply = say(db, conv, "near SBI ATM, 400021", client)
    assert reply.template == "ask_address"
    draft = conv.draft_json
    assert draft["landmark"] == "SBI ATM" and draft["pincode"] == "400021" and "line1" not in draft
    assert fake.get_requests("/v1/pincodes/") == []  # pincode checked only when complete

    reply = say(db, conv, "Flat 302, Shanti Apartments, Sector 21", client)
    assert reply.template == "confirm_address"
    assert conv.draft_json["line1"] == "Flat 302, Shanti Apartments, Sector 21"
    assert conv.draft_json["landmark"] == "SBI ATM"
    assert conv.draft_json["pincode"] == "400021"
    assert len(fake.get_requests("/v1/pincodes/400021")) == 1


def test_address_pincode_check_failure_hands_over_to_human(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    fake.fault("GET", "/v1/pincodes/400021", status=500, times=20)
    _ndr, conv = make_conversation(db, fake, AWB)

    reply = say(db, conv, "Flat 302, Shanti Apartments, Sector 21, near SBI ATM, 400021", client)
    assert reply.template == "handover" and reply.handover is True
    assert conv.human_takeover is True and conv.status == "handed_over"
    assert conv.handover_reason == "pincode_check_failed"
    assert "address.pincode_check_failed" in event_names(db, conv)
    assert fake.write_requests() == []
    assert len(fake.get_requests("/v1/pincodes/400021")) > 1  # client retried the GET

    silent = say(db, conv, "hello?", client)
    assert silent.silent is True and fake.write_requests() == []


def test_address_draft_can_switch_to_prepaid_rto_or_close(db):
    fake = FakeTMS()
    client = make_client(fake)
    _n1, conv1 = make_conversation(db, fake, "DLV2607100501")
    say(db, conv1, "I want to change my address", client)
    assert say(db, conv1, "prepaid karna hai", client).template == "confirm_prepaid"
    assert conv1.draft_json == {"kind": "prepaid", "awaiting": "confirm"}
    assert say(db, conv1, "haan", client).template == "confirmed_prepaid"
    assert len(fake.write_requests("payment-mode", "DLV2607100501")) == 1
    assert fake.write_requests("address") == []

    _n2, conv2 = make_conversation(db, fake, "DLV2607100502")
    say(db, conv2, "I want to change my address", client)
    assert say(db, conv2, "order wapas bhejo", client).template == "confirm_rto"
    assert say(db, conv2, "yes", client).template == "confirmed_rto"
    assert len(fake.write_requests("rto", "DLV2607100502")) == 1
    assert fake.write_requests("address") == []

    _n3, conv3 = make_conversation(db, fake, "DLV2607100503")
    say(db, conv3, "I want to change my address", client)
    reply = say(db, conv3, "rehne do", client)
    assert reply.template == "close_politely"
    assert conv3.status == "closed" and conv3.outcome == "close_politely"
    assert say(db, conv3, "kal subah", client).silent is True
    assert fake.write_requests("address") == []


def test_new_address_fields_while_confirming_address_replace_the_proposal(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)
    first = say(db, conv, "change my address to Flat 7, Lake View, near Metro Station, Pune, 411021", client)
    assert first.template == "confirm_address"

    reply = say(db, conv, "actually change to Flat 9, Green Park, near temple, 400013", client)
    assert reply.template == "confirm_address"
    draft = conv.draft_json
    assert draft["line1"] == "Flat 9, Green Park"
    assert draft["landmark"] == "temple"
    assert draft["city"] == "Mumbai"
    assert draft["pincode"] == "400013"
    assert "Flat 7" not in reply.text
    assert fake.write_requests() == [] and jobs(db) == []

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_address"
    writes = fake.write_requests("address", AWB)
    assert len(writes) == 1
    assert writes[0]["json"] == {
        "line1": "Flat 9, Green Park", "landmark": "temple", "city": "Mumbai", "pincode": "400013",
    }


# ------------------------------------------------------------ jobs & reconcile
def test_lost_write_response_after_apply_is_reconciled_without_resend(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    fake.fault("POST", "/reattempt", raise_="timeout", apply_first=True, times=1)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_reattempt"
    assert "Friday, 25 Dec 2026" in reply.text
    assert reply.status == "resolved" and reply.outcome == "reattempt"
    writes = fake.write_requests("reattempt", AWB)
    assert len(writes) == 1  # applied once, never resent
    job = jobs(db)[0]
    assert job.status == "confirmed" and job.attempts == 1
    assert job.response_json["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1
    confirmed_events = [
        e for e in db.scalars(select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id)).all()
        if e.event == "job.confirmed"
    ]
    assert len(confirmed_events) == 1
    assert confirmed_events[0].meta_json["reconciled"] is True
    assert "after reading the shipment" in confirmed_events[0].detail


def test_server_error_without_apply_reads_then_retries_with_same_key(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_reattempt"
    writes = fake.write_requests("reattempt", AWB)
    assert len(writes) == 2
    keys = {w["headers"]["idempotency-key"] for w in writes}
    assert len(keys) == 1  # same Idempotency-Key on the retry
    job = jobs(db)[0]
    assert job.status == "confirmed" and job.attempts == 2
    assert job.idempotency_key in keys
    names = event_names(db, conv)
    assert "job.retry" in names and names.count("job.confirmed") == 1
    # final timeline on the fake shipment has exactly one scheduled entry
    assert [t["event"] for t in fake.shipments[AWB]["timeline"]].count("REATTEMPT_SCHEDULED") == 1


def test_rate_limit_429_waits_retry_after_then_succeeds_without_duplicate(db):
    fake = FakeTMS()
    clock = FakeClock()
    client = make_client(fake, clock)
    fake.fault(
        "POST", "/reattempt", status=429, times=1,
        headers={"Retry-After": "1"},
        body={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}},
    )
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "confirmed_reattempt"
    writes = fake.write_requests("reattempt", AWB)
    assert len(writes) == 2
    assert writes[0]["headers"]["idempotency-key"] == writes[1]["headers"]["idempotency-key"]
    assert 1.0 in clock.sleeps  # waited Retry-After seconds before the retry
    job = jobs(db)[0]
    assert job.status == "confirmed"
    assert [t["event"] for t in fake.shipments[AWB]["timeline"]].count("REATTEMPT_SCHEDULED") == 1


def test_persistent_5xx_fails_after_max_attempts_then_hands_over_to_human(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    fake.fault("POST", "/reattempt", status=500, times=20)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "job_failed_handover" and reply.handover is True
    assert conv.human_takeover is True and conv.status == "handed_over"
    assert conv.handover_reason == "job_failed:reattempt"
    job = jobs(db)[0]
    assert job.status == "failed" and job.attempts == 3
    assert job.last_error_code
    writes = fake.write_requests("reattempt", AWB)
    assert len(writes) == 3
    assert len({w["headers"]["idempotency-key"] for w in writes}) == 1
    assert templates(db, conv) == ["opening_reattempt", "confirm_reattempt", "job_failed_handover"]
    assert "confirmed_reattempt" not in templates(db, conv)
    # agent is now silent
    assert say(db, conv, "hello?", client).silent is True
    assert len(fake.write_requests()) == 3


def test_validation_rejection_fails_immediately_without_retry_or_resend(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    fake.fault(
        "POST", "/reattempt", status=422, times=5,
        body={"error": {"code": "BAD_DATE", "message": "date is not allowed"}},
    )
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "job_failed_handover" and reply.handover is True
    job = jobs(db)[0]
    assert job.status == "failed" and job.attempts == 1
    assert job.last_error_code == "BAD_DATE"
    assert len(fake.write_requests("reattempt", AWB)) == 1
    assert fake.get_requests(f"/v1/shipments/{AWB}") == []  # definite rejection: no reconcile read
    assert conv.status == "handed_over"


def test_unverified_job_stays_sending_then_worker_completes_and_notifies_once(db):
    fake = FakeTMS()
    client = make_client(fake, FakeClock())
    # write lands but response is a 500; the follow-up read also fails -> outcome unknown
    fake.fault("POST", "/reattempt", status=500, apply_first=True, times=1)
    fake.fault("GET", f"/v1/shipments/{AWB}", status=500, times=20)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "job_processing"
    assert reply.outcome is None and reply.status == "in_progress"
    assert conv.status == "in_progress" and conv.outcome is None
    job = jobs(db)[0]
    assert job.status == "sending" and job.attempts == 1
    assert "job.unverified" in event_names(db, conv)
    assert "confirmed_reattempt" not in templates(db, conv)
    assert len(fake.write_requests("reattempt", AWB)) == 1  # no blind resend while unverified

    # TMS becomes readable again: the worker resumes the same job, reads the
    # shipment, confirms it without resending, and sends the outcome once.
    fake.faults.clear()
    result = run_tick(
        db, settings=make_settings(), client_for=lambda _conv: client,
        extractor=spy_extractor([], intent="other"), now=NOW0.replace(minute=40),
        poll=False, reminders=False,
    )
    assert result.jobs_confirmed == 1
    db.refresh(job)
    assert job.status == "confirmed" and job.attempts == 1
    assert len(fake.write_requests("reattempt", AWB)) == 1  # still only the original write
    assert db.get(type(conv), conv.id).status == "resolved"
    assert db.get(type(conv), conv.id).outcome == "reattempt"
    assert templates(db, conv).count("confirmed_reattempt") == 1
    assert templates(db, conv) == ["opening_reattempt", "confirm_reattempt", "job_processing", "confirmed_reattempt"]

    # another tick is a no-op (job terminal, nothing re-sent)
    again = run_tick(
        db, settings=make_settings(), client_for=lambda _conv: client,
        extractor=spy_extractor([], intent="other"), now=NOW0.replace(minute=50),
        poll=False, reminders=False,
    )
    assert again.jobs_confirmed == 0 and again.jobs_failed == 0
    assert templates(db, conv).count("confirmed_reattempt") == 1
    assert len(fake.write_requests("reattempt", AWB)) == 1
    assert conv.resolved_at is not None
