"""Background worker: resume write jobs, poll open NDRs, run the reminder tick.

`run_tick()` is a plain function so tests drive it deterministically with a fake
clock and fake TMS. `WorkerThread` only adds the loop (`background_worker_enabled`).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import timeline
from .agent import notify_job_result, start_conversation
from .clock import ensure_utc, now_utc
from .config import Settings, get_settings
from .ingest import poll_open_ndrs
from .llm.base import BaseExtractor
from .models import Conversation, NdrEvent, WriteJob
from .reminders import run_reminder_tick
from .tms.client import TmsClient
from .tms.errors import TmsError
from .jobs import execute_job

log = logging.getLogger("ndr.worker")


@dataclass
class TickResult:
    jobs_confirmed: int = 0
    jobs_failed: int = 0
    jobs_in_flight: int = 0
    pages_polled: int = 0
    ndrs_ingested: int = 0
    conversations_started: int = 0
    reminders_sent: int = 0
    reminders_missed: int = 0
    reminders_cancelled: int = 0
    skipped: int = 0
    errors: int = 0


def _job_conversation(db: Session, job: WriteJob) -> Conversation | None:
    if job.conversation_id is None:
        return None
    return db.get(Conversation, job.conversation_id)


def run_tick(
    db: Session,
    *,
    settings: Settings | None = None,
    client_for: Callable[[Conversation | None], TmsClient | None],
    extractor: BaseExtractor | None = None,
    now: datetime | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    resume_jobs: bool = True,
    poll: bool = True,
    reminders: bool = True,
    backoff_base: float = 0.05,
    backoff_max: float = 1.0,
) -> TickResult:
    """One worker cycle. Every step is safe to repeat."""
    settings = settings or get_settings()
    now = ensure_utc(now or now_utc())
    result = TickResult()

    # 1) resume pending / sending write jobs and tell the customer the outcome
    if resume_jobs:
        due_jobs = list(
            db.scalars(
                select(WriteJob)
                .where(WriteJob.status.in_(("pending", "sending")))
                .order_by(WriteJob.id.asc())
                .limit(100)
            ).all()
        )
        for job in due_jobs:
            conv = _job_conversation(db, job)
            client = client_for(conv)
            if client is None:
                result.skipped += 1
                continue
            try:
                execute_job(
                    db, job, client,
                    sleep_fn=sleep_fn, now_fn=lambda: now,
                    backoff_base=backoff_base, backoff_max=backoff_max,
                )
            except Exception as exc:  # pragma: no cover - defensive
                result.errors += 1
                log.warning("worker job %s failed unexpectedly (%s)", job.id, type(exc).__name__)
                db.rollback()
                continue
            if job.status == "confirmed":
                result.jobs_confirmed += 1
            elif job.status == "failed":
                result.jobs_failed += 1
            else:
                result.jobs_in_flight += 1
            if job.status in ("confirmed", "failed"):
                reply = notify_job_result(db, job, now=now)
                if reply is None and job.action != "opt_out":
                    # Already final or handed over: nothing more to tell the customer.
                    pass
            db.commit()

    # 2) poll the open NDR feed page by page (bounded per tick) + auto-start chats
    if poll:
        client = client_for(None)
        if client is None:
            result.skipped += 1
        elif settings.tms_poll_enabled:
            try:
                pr = poll_open_ndrs(db, client, max_pages=settings.poll_max_pages_per_tick)
            except TmsError as exc:
                result.errors += 1
                log.warning("worker NDR poll failed (%s)", type(exc).__name__)
                db.rollback()
            else:
                result.pages_polled = pr.pages
                result.ndrs_ingested = pr.created
                if settings.auto_start_conversations:
                    started = _start_new_conversations(db, settings=settings, now=now)
                    result.conversations_started = started

    # 3) reminder tick (one reminder row per conversation, quiet-hours aware)
    if reminders:
        rr = run_reminder_tick(
            db, now=now, settings=settings, client_for=client_for,
            secret=settings.session_secret.get_secret_value(),
        )
        result.reminders_sent = rr.sent
        result.reminders_missed = rr.missed
        result.reminders_cancelled = rr.cancelled
    return result


def _start_new_conversations(db: Session, *, settings: Settings, now: datetime) -> int:
    """Start chats for freshly ingested open NDRs that have no conversation yet (bounded)."""
    started = 0
    rows = list(
        db.scalars(
            select(NdrEvent)
            .where(NdrEvent.tms_status == "open")
            .order_by(NdrEvent.first_seen_at.desc(), NdrEvent.id.desc())
            .limit(200)
        ).all()
    )
    for ndr in rows:
        if started >= max(0, settings.poll_max_new_per_tick):
            break
        existing = db.scalar(select(Conversation.id).where(Conversation.ndr_id == ndr.ndr_id))
        if existing is not None:
            continue
        start_conversation(db, ndr, settings=settings, now=now)
        db.commit()
        started += 1
    return started


class WorkerThread:
    """Daemon loop around run_tick(); woken by the TMS webhook endpoint."""

    def __init__(
        self,
        session_factory: sessionmaker,
        *,
        settings: Settings,
        client_for: Callable[[Conversation | None], TmsClient | None],
        extractor: BaseExtractor | None = None,
        interval_seconds: float | None = None,
        now_fn: Callable[[], datetime] = now_utc,
        tick_fn: Callable[..., TickResult] = run_tick,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._client_for = client_for
        self._extractor = extractor
        self._interval = float(
            interval_seconds
            if interval_seconds is not None
            else max(1, settings.worker_interval_seconds)
        )
        self._now_fn = now_fn
        self._tick_fn = tick_fn
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ndr-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run_once(self) -> None:
        session = self._session_factory()
        try:
            self._tick_fn(
                session,
                settings=self._settings,
                client_for=self._client_for,
                extractor=self._extractor,
                now=self._now_fn(),
            )
        finally:
            session.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._run_once()
            except Exception as exc:  # pragma: no cover - defensive loop guard
                log.warning("worker tick raised %s", type(exc).__name__)
            self._wake.wait(timeout=self._interval)
            self._wake.clear()


__all__ = ["TickResult", "WorkerThread", "run_tick"]
