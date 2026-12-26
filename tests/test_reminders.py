"""Persisted reminders: schedule, quiet hours, grace/missed handover, pre-send checks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.clock import ist_time_utc
from app.models import Message, Reminder, TimelineEvent
from app.optout import record_optout
from app.reminders import cancel_reminder, run_reminder_tick, schedule_reminder
from app.templates import render
from tests.part2_helpers import (
    NOW0,
    TEST_SECRET,
    at,
    make_client,
    make_conversation,
    make_settings,
    say,
)
from tests.fake_tms import FakeTMS

AWB = "DLV2607100001"


def reminder_for(db, conv):
    return db.scalar(select(Reminder).where(Reminder.conversation_id == conv.id))


def agent_templates(db, conv):
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    ).all()
    return [m.template_id for m in rows]


def event_names(db, conv):
    rows = db.scalars(
        select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id).order_by(TimelineEvent.id)
    ).all()
    return [r.event for r in rows]


def utc(*, day: int = 24, hour: int = 12, minute: int = 0) -> datetime:
    """A UTC instant given as IST wall-clock time (Dec 2026)."""
    return ist_time_utc(date(2026, 12, day), hour, minute)


def tick(db, fake, *, now, settings=None, secret=TEST_SECRET):
    client = make_client(fake)
    return run_reminder_tick(
        db, now=now, settings=settings or make_settings(),
        client_for=lambda _conv: client, secret=secret,
    )


def test_reminder_not_due_then_sent_once_after_delay_with_tms_recheck(db):
    fake = FakeTMS()
    _ndr, conv = make_conversation(db, fake, AWB)
    reminder = reminder_for(db, conv)

    early = tick(db, fake, now=NOW0 + timedelta(minutes=30))
    assert (early.sent, early.missed, early.cancelled, early.deferred, early.skipped, early.errors) == (0, 0, 0, 0, 0, 0)
    assert reminder.status == "scheduled"
    assert fake.get_requests() == []  # no TMS call while not due
    assert agent_templates(db, conv) == ["opening_reattempt"]

    due = NOW0 + timedelta(minutes=60)
    result = tick(db, fake, now=due)
    assert result.sent == 1 and result.missed == 0 and result.errors == 0
    db.refresh(reminder)
    assert reminder.status == "sent" and reminder.note == "sent"
    assert reminder.sent_at.replace(tzinfo=timezone.utc) == due
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1  # re-checked right before sending
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    ).all()
    assert [r.template_id for r in rows] == ["opening_reattempt", "reminder"]
    assert rows[-1].body == render("reminder", "en").text
    assert rows[-1].created_at.replace(tzinfo=timezone.utc) == due
    names = event_names(db, conv)
    assert "reminder.scheduled" in names and "reminder.sent" in names
    assert names[-1] == "agent.message"
    assert conv.status == "awaiting_customer" and conv.outcome is None

    # later ticks never send the same reminder twice
    later = tick(db, fake, now=due + timedelta(minutes=1))
    again = tick(db, fake, now=due + timedelta(hours=5))
    assert later.sent == 0 and again.sent == 0 and again.missed == 0
    assert agent_templates(db, conv) == ["opening_reattempt", "reminder"]
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1


def test_deadline_boundary_is_still_sent_and_one_second_later_is_missed(db):
    fake = FakeTMS()
    _ndr, conv = make_conversation(db, fake, AWB)
    deadline = NOW0 + timedelta(minutes=60, hours=2)
    result = tick(db, fake, now=deadline)  # exactly 2h grace: still allowed
    assert result.sent == 1 and result.missed == 0
    assert reminder_for(db, conv).status == "sent"

    fake2 = FakeTMS()
    _n2, conv2 = make_conversation(db, fake2, "DLV2607100201")
    missed = tick(db, fake2, now=deadline + timedelta(seconds=1))
    assert missed.missed == 1 and missed.sent == 0
    assert reminder_for(db, conv2).status == "missed"
    assert conv2.human_takeover is True and conv2.status == "handed_over"
    assert conv2.handover_reason == "reminder_missed"


def test_missed_reminder_after_grace_hands_over_without_sending_a_reminder(db):
    fake = FakeTMS()
    _ndr, conv = make_conversation(db, fake, AWB)
    when = NOW0 + timedelta(minutes=60, hours=2, seconds=5)

    result = tick(db, fake, now=when)
    assert result.missed == 1 and result.sent == 0
    reminder = reminder_for(db, conv)
    assert reminder.status == "missed" and reminder.note == "grace_expired"
    assert conv.human_takeover is True and conv.status == "handed_over"
    assert conv.outcome == "handover" and conv.handover_reason == "reminder_missed"
    assert agent_templates(db, conv) == ["opening_reattempt", "handover"]
    assert "reminder" not in agent_templates(db, conv)
    names = event_names(db, conv)
    assert "reminder.missed" in names and "handover" in names
    assert names.index("reminder.missed") < names.index("handover")
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1

    # no repeat, and the agent is silent afterwards
    client = make_client(fake)
    again = tick(db, fake, now=when + timedelta(minutes=1))
    assert again.missed == 0 and again.sent == 0
    assert say(db, conv, "kal subah", client).silent is True
    assert fake.write_requests() == []


def test_tick_cancels_scheduled_reminder_when_customer_already_replied(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "blah random text", client)  # clarify; agent also cancels the reminder
    reminder = reminder_for(db, conv)
    assert reminder.status == "cancelled" and reminder.note == "customer_replied"
    blocked_events = event_names(db, conv).count("reminder.cancelled")

    # defensive re-check: pretend the cancel never happened (e.g. crash before commit)
    reminder.status = "scheduled"
    reminder.note = None
    db.commit()
    result = tick(db, fake, now=NOW0 + timedelta(minutes=60))
    assert result.cancelled == 1 and result.sent == 0
    db.refresh(reminder)
    assert reminder.status == "cancelled" and reminder.note == "customer_replied"
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 0  # no send check needed
    assert agent_templates(db, conv).count("reminder") == 0
    assert event_names(db, conv).count("reminder.cancelled") == blocked_events + 1


def test_tick_cancels_scheduled_reminder_on_takeover_and_closed_outcome(db):
    fake = FakeTMS()
    client = make_client(fake)
    _n1, conv1 = make_conversation(db, fake, "DLV2607100301")
    say(db, conv1, "I want to talk to a human", client)
    assert conv1.human_takeover is True and reminder_for(db, conv1).status == "cancelled"
    r1 = reminder_for(db, conv1)
    r1.status = "scheduled"
    r1.note = None
    db.commit()
    res = tick(db, fake, now=NOW0 + timedelta(minutes=60))
    assert res.cancelled == 1 and res.sent == 0
    db.refresh(r1)
    assert r1.status == "cancelled" and r1.note == "human_takeover"

    fake2 = FakeTMS()
    client2 = make_client(fake2)
    _n2, conv2 = make_conversation(db, fake2, "DLV2607100302")
    say(db, conv2, "delivered already, no need", client2)
    assert conv2.status == "closed" and reminder_for(db, conv2).status == "cancelled"
    r2 = reminder_for(db, conv2)
    r2.status = "scheduled"
    r2.note = None
    db.commit()
    res2 = tick(db, fake2, now=NOW0 + timedelta(minutes=60))
    assert res2.cancelled == 1 and res2.sent == 0
    db.refresh(r2)
    assert r2.status == "cancelled" and r2.note == "conversation_closed"


def test_tick_cancels_scheduled_reminder_for_local_opt_out(db):
    fake = FakeTMS()
    ndr, conv = make_conversation(db, fake, AWB)
    record_optout(db, conv=conv, ndr=ndr, secret=TEST_SECRET, now=NOW0, source="test")
    db.commit()
    assert reminder_for(db, conv).status == "scheduled"  # opt-out recorded elsewhere, reminder stale

    result = tick(db, fake, now=NOW0 + timedelta(minutes=60))
    assert result.cancelled == 1 and result.sent == 0
    reminder = reminder_for(db, conv)
    assert reminder.status == "cancelled" and reminder.note == "opted_out"
    assert fake.get_requests(f"/v1/shipments/{AWB}") == []
    assert fake.write_requests() == []


def test_tick_rechecks_shipment_state_right_before_sending(db):
    # 1) shipment already delivered/closed in TMS
    fake = FakeTMS()
    _n1, conv1 = make_conversation(db, fake, "DLV2607100401")
    fake.shipments["DLV2607100401"]["status"] = "DELIVERED"
    res = tick(db, fake, now=NOW0 + timedelta(minutes=60))
    assert res.cancelled == 1 and res.sent == 0
    r1 = reminder_for(db, conv1)
    assert r1.status == "cancelled" and r1.note == "shipment_delivered"
    assert agent_templates(db, conv1) == ["opening_reattempt"]
    assert len(fake.get_requests("/v1/shipments/DLV2607100401")) == 1

    # 2) shipment opted out in TMS
    fake2 = FakeTMS()
    _n2, conv2 = make_conversation(db, fake2, "DLV2607100402")
    fake2.shipments["DLV2607100402"]["opted_out"] = True
    res2 = tick(db, fake2, now=NOW0 + timedelta(minutes=60))
    assert res2.cancelled == 1 and res2.sent == 0
    r2 = reminder_for(db, conv2)
    assert r2.status == "cancelled" and r2.note == "shipment_opted_out"
    assert "reminder" not in agent_templates(db, conv2)

    # 3) shipment vanished from the TMS (404)
    fake3 = FakeTMS()
    _n3, conv3 = make_conversation(db, fake3, "DLV2607100403")
    fake3.shipments.pop("DLV2607100403")
    res3 = tick(db, fake3, now=NOW0 + timedelta(minutes=60))
    assert res3.cancelled == 1 and res3.sent == 0
    r3 = reminder_for(db, conv3)
    assert r3.status == "cancelled" and r3.note == "shipment_not_found"
    assert "reminder" not in agent_templates(db, conv3)


def test_tick_leaves_reminder_scheduled_on_tms_read_error_and_retries_later(db):
    fake = FakeTMS()
    _ndr, conv = make_conversation(db, fake, AWB)
    fake.fault("GET", f"/v1/shipments/{AWB}", status=500, times=20)

    result = tick(db, fake, now=NOW0 + timedelta(minutes=60))
    assert result.errors == 1 and result.sent == 0 and result.cancelled == 0
    reminder = reminder_for(db, conv)
    assert reminder.status == "scheduled"
    assert "reminder" not in agent_templates(db, conv)

    fake.faults.clear()
    later = tick(db, fake, now=NOW0 + timedelta(minutes=70))
    assert later.sent == 1 and later.errors == 0
    assert reminder_for(db, conv).status == "sent"
    assert agent_templates(db, conv) == ["opening_reattempt", "reminder"]


def test_tick_skips_sending_when_no_client_is_available(db):
    fake = FakeTMS()
    _ndr, conv = make_conversation(db, fake, AWB)
    result = run_reminder_tick(
        db, now=NOW0 + timedelta(minutes=60), settings=make_settings(),
        client_for=lambda _conv: None, secret=TEST_SECRET,
    )
    assert result.skipped == 1 and result.sent == 0
    assert reminder_for(db, conv).status == "scheduled"


def test_schedule_and_cancel_reminder_are_idempotent(db):
    fake = FakeTMS()
    ndr, conv = make_conversation(db, fake, AWB)
    again = schedule_reminder(db, conv, start_at=NOW0 + timedelta(minutes=5), settings=make_settings(), now=NOW0)
    db.flush()
    rows = db.scalars(select(Reminder).where(Reminder.conversation_id == conv.id)).all()
    assert len(rows) == 1 and again.id == rows[0].id
    assert again.due_at.replace(tzinfo=timezone.utc) == NOW0 + timedelta(minutes=60)  # unchanged

    first = cancel_reminder(db, conv.id, note="customer_replied", now=NOW0)
    second = cancel_reminder(db, conv.id, note="something_else", now=NOW0 + timedelta(minutes=1))
    db.commit()
    assert first.status == "cancelled" and second.note == "customer_replied"
    assert event_names(db, conv).count("reminder.cancelled") == 1
    assert ndr.ndr_id == conv.ndr_id


# ------------------------------------------------------------- quiet hours
def test_quiet_hours_move_due_to_9am_and_defer_ticks_until_morning(db):
    fake = FakeTMS()
    start = utc(day=24, hour=22, minute=0)  # 22:00 IST, inside quiet hours 21:00-09:00
    _ndr, conv = make_conversation(db, fake, AWB, now=start)
    reminder = reminder_for(db, conv)
    expected_due = utc(day=25, hour=9, minute=0)
    assert reminder.due_at.replace(tzinfo=timezone.utc) == expected_due
    assert reminder.deadline_at.replace(tzinfo=timezone.utc) == expected_due + timedelta(hours=2)

    for when in (
        utc(day=24, hour=22, minute=30),
        utc(day=24, hour=23, minute=30),
        utc(day=25, hour=0, minute=30),
        utc(day=25, hour=8, minute=59),
    ):
        res = tick(db, fake, now=when)
        assert res.deferred == 1 and res.sent == 0 and res.missed == 0, when
        assert fake.get_requests(f"/v1/shipments/{AWB}") == []
    assert reminder.status == "scheduled"

    # exactly 09:00 IST: quiet hours over, due now -> sends (lateness counted from 9 am)
    sent = tick(db, fake, now=expected_due)
    assert sent.sent == 1 and sent.missed == 0 and sent.deferred == 0
    assert reminder_for(db, conv).status == "sent"
    assert agent_templates(db, conv) == ["opening_reattempt", "reminder"]
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1


def test_reminder_triggered_late_evening_defers_to_next_morning_not_quiet_hour(db):
    fake = FakeTMS()
    start = utc(day=24, hour=20, minute=30)  # due raw 21:30 IST -> quiet -> next day 09:00 IST
    _ndr, conv = make_conversation(db, fake, AWB, now=start)
    reminder = reminder_for(db, conv)
    assert reminder.due_at.replace(tzinfo=timezone.utc) == utc(day=25, hour=9, minute=0)
    assert reminder.deadline_at.replace(tzinfo=timezone.utc) == utc(day=25, hour=11, minute=0)

    res = tick(db, fake, now=utc(day=24, hour=20, minute=59))  # not quiet yet, but not due
    assert res.deferred == 0 and res.sent == 0 and fake.get_requests() == []
    res = tick(db, fake, now=utc(day=24, hour=21, minute=0))  # quiet boundary
    assert res.deferred == 1 and res.sent == 0 and fake.get_requests() == []
    res = tick(db, fake, now=utc(day=25, hour=10, minute=59))  # 10:59 IST, within grace from 9
    assert res.sent == 1


def test_backlog_still_pending_at_9am_sends_until_11am_then_hands_over(db):
    # A reminder whose due/deadline fell inside quiet hours (23:00 -> 01:00 IST) is
    # still pending at 09:00 IST. Lateness is counted from 09:00, so sending works
    # until 11:00 IST; one second after 11:00 it is MISSED + human handover.
    due = utc(day=24, hour=23, minute=0)
    deadline = due + timedelta(hours=2)  # 01:00 IST on the 25th, inside quiet hours

    def pending_conv(fake, awb):
        _ndr, conv = make_conversation(db, fake, awb)
        rem = reminder_for(db, conv)
        rem.due_at = due
        rem.deadline_at = deadline
        db.commit()
        return conv, rem

    # at 08:59 IST still quiet: deferred, not missed
    fake0 = FakeTMS()
    _c0, r0 = pending_conv(fake0, "DLV2607100501")
    res0 = tick(db, fake0, now=utc(day=25, hour=8, minute=59))
    assert res0.deferred == 1 and res0.missed == 0 and res0.sent == 0
    assert r0.status == "scheduled"

    # at 09:00 IST: send window opens
    fake1 = FakeTMS()
    _c1, r1 = pending_conv(fake1, "DLV2607100502")
    res1 = tick(db, fake1, now=utc(day=25, hour=9, minute=0))
    assert res1.sent == 1 and res1.missed == 0
    assert r1.status == "sent"

    # at 10:59:59 IST: last second inside the shifted window -> still sends
    fake2 = FakeTMS()
    _c2, r2 = pending_conv(fake2, "DLV2607100503")
    res2 = tick(db, fake2, now=utc(day=25, hour=11, minute=0) - timedelta(seconds=1))
    assert res2.sent == 1 and res2.missed == 0
    assert r2.status == "sent"

    # at 11:00:01 IST: grace expired -> MISSED + handover, no reminder message
    fake3 = FakeTMS()
    c3, r3 = pending_conv(fake3, "DLV2607100504")
    res3 = tick(db, fake3, now=utc(day=25, hour=11, minute=0) + timedelta(seconds=1))
    assert res3.missed == 1 and res3.sent == 0
    assert r3.status == "missed"
    assert c3.human_takeover is True and c3.handover_reason == "reminder_missed"
    assert agent_templates(db, c3) == ["opening_reattempt", "handover"]

    # at exactly 11:00:00 IST still allowed (boundary inclusive)
    fake4 = FakeTMS()
    _c4, r4 = pending_conv(fake4, "DLV2607100505")
    res4 = tick(db, fake4, now=utc(day=25, hour=11, minute=0))
    assert res4.sent == 1 and res4.missed == 0
    assert r4.status == "sent"


def test_quiet_hours_customisation_from_settings(db):
    fake = FakeTMS()
    settings = make_settings(quiet_start_hour_ist=22, quiet_end_hour_ist=8, reminder_delay_minutes=30, reminder_grace_hours=1)
    start = utc(day=24, hour=21, minute=45)  # raw due 22:15 -> quiet (22-08) -> 08:00 next day
    _ndr, conv = make_conversation(db, fake, AWB, now=start, settings=settings)
    reminder = reminder_for(db, conv)
    assert reminder.due_at.replace(tzinfo=timezone.utc) == utc(day=25, hour=8, minute=0)
    assert reminder.deadline_at.replace(tzinfo=timezone.utc) == utc(day=25, hour=9, minute=0)

    client = make_client(fake)
    res = run_reminder_tick(
        db, now=utc(day=25, hour=8, minute=30), settings=settings,
        client_for=lambda _conv: client, secret=TEST_SECRET,
    )
    assert res.sent == 1
    assert reminder_for(db, conv).status == "sent"
