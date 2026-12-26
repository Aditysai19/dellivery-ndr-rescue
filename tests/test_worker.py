"""Worker tick: resume jobs, multi-page poll, bounded auto-start, reminder integration."""

from __future__ import annotations

import threading
import time
from datetime import timedelta

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.jobs import enqueue_job
from app.models import Conversation, Message, NdrEvent, Reminder, WriteJob
from app.worker import TickResult, WorkerThread, run_tick
from tests.part2_helpers import NOW0, make_client, make_conversation, make_settings, say
from tests.fake_tms import FakeTMS
from tests.helpers import FakeClock

AWB = "DLV2607100001"


def templates(db, conv):
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.role == "agent").order_by(Message.id)
    ).all()
    return [m.template_id for m in rows]


def test_run_tick_resumes_pending_job_after_rate_limit_requeue_and_notifies(db):
    fake = FakeTMS()
    clock = FakeClock()
    client = make_client(fake, clock, max_rate_limit_waits=0)
    fake.fault(
        "POST", "/reattempt", status=429, times=1,
        headers={"Retry-After": "1"},
        body={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}},
    )
    _ndr, conv = make_conversation(db, fake, AWB)
    say(db, conv, "tomorrow morning", client)

    reply = say(db, conv, "yes", client)
    assert reply.template == "job_processing"
    assert reply.status == "in_progress" and reply.outcome is None
    job = db.scalar(select(WriteJob))
    assert job.status == "pending" and job.attempts == 0 and job.last_error_code == "RATE_LIMITED"
    assert conv.status == "in_progress" and conv.outcome is None
    assert fake.write_requests("reattempt", AWB)[0]["headers"]["idempotency-key"] == job.idempotency_key

    # Next worker tick picks the persisted pending job up again, sends with the
    # SAME idempotency key, confirms it, and tells the customer exactly once.
    result = run_tick(
        db, settings=make_settings(), client_for=lambda conv_arg: client,
        now=NOW0 + timedelta(minutes=2), poll=False, reminders=False, backoff_base=0.0, backoff_max=0.0,
    )
    assert result.jobs_confirmed == 1 and result.jobs_failed == 0 and result.jobs_in_flight == 0
    db.refresh(job)
    assert job.status == "confirmed" and job.attempts == 1
    writes = fake.write_requests("reattempt", AWB)
    assert len(writes) == 2
    assert {w["headers"]["idempotency-key"] for w in writes} == {job.idempotency_key}
    assert [t["event"] for t in fake.shipments[AWB]["timeline"]].count("REATTEMPT_SCHEDULED") == 1
    assert conv.status == "resolved" and conv.outcome == "reattempt"
    assert templates(db, conv) == ["opening_reattempt", "confirm_reattempt", "job_processing", "confirmed_reattempt"]

    # next tick has nothing to do
    again = run_tick(
        db, settings=make_settings(), client_for=lambda conv_arg: client,
        now=NOW0 + timedelta(minutes=3), poll=False, reminders=False,
    )
    assert again.jobs_confirmed == 0 and again.jobs_failed == 0
    assert len(fake.write_requests("reattempt", AWB)) == 2


def test_run_tick_skips_jobs_when_no_client_available_then_finishes_when_key_is_back(db):
    fake = FakeTMS()
    client = make_client(fake)
    ndr, conv = make_conversation(db, fake, AWB)
    job = enqueue_job(
        db, awb=AWB, action="reattempt", payload={"date": "2026-12-25", "slot": "morning"},
        conversation_id=conv.id, ndr_id=ndr.ndr_id,
    )
    db.commit()

    skipped = run_tick(
        db, settings=make_settings(), client_for=lambda _conv: None,
        now=NOW0 + timedelta(minutes=1), poll=False, reminders=False,
    )
    assert skipped.skipped == 1 and skipped.jobs_confirmed == 0
    db.refresh(job)
    assert job.status == "pending" and fake.write_requests() == []

    done = run_tick(
        db, settings=make_settings(), client_for=lambda _conv: client,
        now=NOW0 + timedelta(minutes=2), poll=False, reminders=False,
    )
    assert done.jobs_confirmed == 1
    db.refresh(job)
    assert job.status == "confirmed"
    assert len(fake.write_requests("reattempt", AWB)) == 1
    assert templates(db, conv) == ["opening_reattempt", "confirmed_reattempt"]
    assert conv.status == "resolved" and conv.outcome == "reattempt"


def test_run_tick_polls_all_pages_and_auto_starts_conversations_in_bounded_batches(db):
    fake = FakeTMS()
    for i in range(55):
        fake.add_ndr(f"DLVW26{i:04d}", ndr_id=f"NDR-W{i:04d}")
    settings = make_settings(
        tms_poll_enabled=True, auto_start_conversations=True,
        poll_max_pages_per_tick=2, poll_max_new_per_tick=10,
    )
    client = make_client(fake)

    first = run_tick(
        db, settings=settings, client_for=lambda _conv: client,
        now=NOW0, poll=True, reminders=False,
    )
    assert first.pages_polled == 2  # 50 + 5 items across two pages
    assert first.ndrs_ingested == 55
    assert first.conversations_started == 10
    assert db.scalar(select(func.count()).select_from(NdrEvent)) == 55
    assert db.scalar(select(func.count()).select_from(Conversation)) == 10
    started_ids = set(db.scalars(select(Conversation.ndr_id)).all())
    # newest first: the last 10 ingested NDRs get chats first
    assert started_ids == {f"NDR-W{i:04d}" for i in range(45, 55)}
    # each started conversation has its opening message and one scheduled reminder
    assert db.scalar(select(func.count()).select_from(Message)) == 10
    assert db.scalar(select(func.count()).select_from(Reminder)) == 10
    ndr_list_requests = [r for r in fake.requests if r["method"] == "GET" and r["path"] == "/v1/ndr"]
    assert [(r["query"].get("page"), r["query"].get("per_page")) for r in ndr_list_requests] == [("1", "50"), ("2", "50")]

    # second tick: pages re-polled (idempotent ingest) and the next 10 chats start
    second = run_tick(
        db, settings=settings, client_for=lambda _conv: client,
        now=NOW0 + timedelta(minutes=1), poll=True, reminders=False,
    )
    assert second.pages_polled == 2 and second.ndrs_ingested == 0 and second.conversations_started == 10
    assert db.scalar(select(func.count()).select_from(Conversation)) == 20
    assert db.scalar(select(func.count()).select_from(NdrEvent)) == 55
    assert db.scalar(select(func.count()).select_from(Message)) == 20

    # remaining ticks eventually start one chat per NDR, then stop starting new ones
    for minute in range(2, 8):
        res = run_tick(
            db, settings=settings, client_for=lambda _conv: client,
            now=NOW0 + timedelta(minutes=minute), poll=True, reminders=False,
        )
        assert res.ndrs_ingested == 0
    assert db.scalar(select(func.count()).select_from(Conversation)) == 55
    assert db.scalar(select(func.count()).select_from(Message)) == 55
    assert db.scalar(select(func.count()).select_from(Reminder)) == 55
    last = run_tick(
        db, settings=settings, client_for=lambda _conv: client,
        now=NOW0 + timedelta(minutes=10), poll=True, reminders=False,
    )
    assert last.conversations_started == 0
    assert db.scalar(select(func.count()).select_from(Conversation)) == 55


def test_poll_respects_page_bound_without_auto_start_and_disabled_poll(db):
    fake = FakeTMS()
    for i in range(55):
        fake.add_ndr(f"DLVX26{i:04d}", ndr_id=f"NDR-X{i:04d}")
    client = make_client(fake)

    bounded = run_tick(
        db, settings=make_settings(tms_poll_enabled=True, auto_start_conversations=False, poll_max_pages_per_tick=1),
        client_for=lambda _conv: client, now=NOW0, poll=True, reminders=False,
    )
    assert bounded.pages_polled == 1 and bounded.ndrs_ingested == 50
    assert bounded.conversations_started == 0
    assert db.scalar(select(func.count()).select_from(Conversation)) == 0

    # auto-start switched on later: the 5 not-yet-ingested NDRs appear on a later tick
    more = run_tick(
        db, settings=make_settings(tms_poll_enabled=True, auto_start_conversations=False, poll_max_pages_per_tick=5),
        client_for=lambda _conv: client, now=NOW0 + timedelta(minutes=1), poll=True, reminders=False,
    )
    assert more.pages_polled == 2 and more.ndrs_ingested == 5
    assert db.scalar(select(func.count()).select_from(NdrEvent)) == 55

    # polling disabled in settings -> no TMS page fetches even when poll=True
    before = len([r for r in fake.requests if r["path"] == "/v1/ndr"])
    off = run_tick(
        db, settings=make_settings(tms_poll_enabled=False),
        client_for=lambda _conv: client, now=NOW0 + timedelta(minutes=2), poll=True, reminders=False,
    )
    assert off.pages_polled == 0 and off.ndrs_ingested == 0
    assert len([r for r in fake.requests if r["path"] == "/v1/ndr"]) == before


def test_run_tick_runs_reminder_tick_in_the_same_cycle(db):
    fake = FakeTMS()
    client = make_client(fake)
    _ndr, conv = make_conversation(db, fake, AWB)
    assert templates(db, conv) == ["opening_reattempt"]

    result = run_tick(
        db, settings=make_settings(), client_for=lambda _conv: client,
        now=NOW0 + timedelta(minutes=60), poll=False,
    )
    assert result.reminders_sent == 1 and result.reminders_missed == 0
    assert templates(db, conv) == ["opening_reattempt", "reminder"]
    assert len(fake.get_requests(f"/v1/shipments/{AWB}")) == 1


def test_worker_thread_runs_ticks_wakes_immediately_and_stops(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    calls: list[dict] = []
    hit = threading.Event()

    def fake_tick(session, **kwargs):
        calls.append(kwargs)
        hit.set()
        return TickResult()

    worker = WorkerThread(
        SessionLocal,
        settings=make_settings(worker_interval_seconds=30),
        client_for=lambda _conv: None,
        extractor=None,
        interval_seconds=30,
        now_fn=lambda: NOW0,
        tick_fn=fake_tick,
    )

    def wait_for(predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    worker.start()
    assert hit.wait(3.0), "worker thread did not run its first tick"
    assert len(calls) == 1
    assert calls[0]["now"] == NOW0 and calls[0]["settings"].worker_interval_seconds == 30
    assert calls[0]["extractor"] is None and callable(calls[0]["client_for"])

    worker.start()  # already running -> no second thread
    worker.wake()
    assert wait_for(lambda: len(calls) >= 2), "wake() did not trigger an immediate tick"
    assert len(calls) == 2  # interval is 30s, so only the wake could have caused this

    worker.wake()
    assert wait_for(lambda: len(calls) >= 3)
    worker.stop()
    count = len(calls)
    time.sleep(0.1)
    assert len(calls) == count
    worker.wake()  # after stop: no new tick
    time.sleep(0.05)
    assert len(calls) == count
    engine.dispose()
