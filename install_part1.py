#!/usr/bin/env python3
r"""Dellivery NDR Rescue - Part 1 installer.

Part 1 delivers the deterministic core of the project:
  * config + IST-aware clock helpers
  * SQLAlchemy models (NDR events, conversations, messages, write jobs, reminders, timeline, opt-outs)
  * TMS client (Bearer auth, per-key 30 req/min limiter, 429 Retry-After, read retries, error mapping)
  * idempotent write jobs (save-before-send, reconcile by reading the shipment, same-key retries)
  * NDR ingestion (multi-page poll, dedupe by ndr_id) and deterministic business rules
    (re-attempt dates, Sunday handling, pincode format, reminders + quiet hours)
  * pytest suite + docs/discovery.md + docs/tms-api-notes.md

Usage (Windows cmd / PowerShell, from your project folder):
    python install_part1.py            # writes into the current folder
    python install_part1.py C:\path     # or into another folder

Re-running overwrites the files listed below with the Part 1 versions.
Run parts in order (1 -> 2 -> 3 -> 4): re-running Part 1 after a later part reverts shared files.
No API keys are written by this script. Nothing is sent to the network.
"""

from __future__ import annotations

import sys
from pathlib import Path

MIN_PYTHON = (3, 10)

FILES: dict[str, str] = {
    'pytest.ini': r'''[pytest]
testpaths = tests
pythonpath = .
addopts = -q
''',
    'app/__init__.py': r'''"""Dellivery NDR Rescue application package."""

__version__ = "0.1.0"
''',
    'app/clock.py': r'''"""IST-aware clock helpers.

The host (Render) runs in UTC but every business rule (delivery dates, quiet
hours, reminders, "today") is computed in IST explicitly.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

# India has no DST, so a fixed +05:30 offset is exact and needs no tzdata.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")
UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    """Treat naive datetimes as UTC (SQLite drops tzinfo) and convert to UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    return ensure_utc(dt).astimezone(IST)


def ist_today(now: datetime | None = None) -> date:
    """Today's date in IST for the given instant (defaults to real now)."""
    return to_ist(now or now_utc()).date()


def ist_midnight_utc(d: date) -> datetime:
    """UTC instant at which date `d` starts in IST."""
    return datetime.combine(d, time(0, 0), tzinfo=IST).astimezone(UTC)


def ist_time_utc(d: date, hour: int, minute: int = 0) -> datetime:
    """UTC instant for a wall-clock time on date `d` in IST."""
    return datetime.combine(d, time(hour, minute), tzinfo=IST).astimezone(UTC)


_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2}):(\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def parse_iso_utc(value: str) -> datetime:
    """Parse the sandbox's ISO timestamps ("2026-12-21T09:54:24.701Z") as UTC."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return ensure_utc(dt)
''',
    'app/config.py': r'''"""Application configuration loaded from environment variables / .env."""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_name: str = "Dellivery NDR Rescue"
    database_url: str = "sqlite:///./dellivery.db"
    log_level: str = "INFO"

    # --- TMS ---
    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: SecretStr = SecretStr("")
    tms_timeout_seconds: float = 10.0
    tms_max_retries: int = 4
    tms_backoff_base_seconds: float = 0.5
    tms_backoff_max_seconds: float = 8.0
    tms_rate_limit_per_minute: int = 30
    tms_poll_interval_seconds: int = 60

    # --- outreach / reminders (all times IST) ---
    contact_sla_minutes: int = 30
    reminder_delay_minutes: int = 60
    reminder_grace_hours: int = 2
    quiet_start_hour_ist: int = 21
    quiet_end_hour_ist: int = 9

    # --- eval hooks ---
    enable_eval_hooks: bool = False

    # --- LLM (used from Part 2 onwards) ---
    llm_provider: str = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    gemini_api_key: SecretStr = SecretStr("")
    llm_timeout_seconds: float = 20.0
    llm_max_output_tokens: int = 700

    # --- ops console / sessions (used from Part 3 onwards) ---
    session_secret: SecretStr = SecretStr("change-me-in-production")
    ops_username: str = "ops"
    ops_password: SecretStr = SecretStr("change-me")

    # --- brand config (used from Part 4 onwards) ---
    brand_config_dir: str = "config/brands"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
''',
    'app/db.py': r'''"""Database engine, session factory and schema creation.

Locally we use SQLite; deployed we use Neon Postgres (DATABASE_URL).
All state lives in the database so a Render restart loses nothing.
"""

from __future__ import annotations

from typing import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def normalize_database_url(url: str) -> str:
    """Force the psycopg (v3) driver for Postgres URLs (Neon, Render)."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def make_engine(url: str | None = None, *, echo: bool = False) -> Engine:
    url = normalize_database_url(url or get_settings().database_url)
    if url.startswith("sqlite"):
        # SQLite + FastAPI background threads need check_same_thread=False.
        return create_engine(
            url, echo=echo, future=True, connect_args={"check_same_thread": False}
        )
    return create_engine(url, echo=echo, future=True, pool_pre_ping=True)


engine: Engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def init_db(bind: Engine | None = None) -> None:
    """Create all tables (idempotent). Import models so they register on Base."""
    from . import models  # noqa: F401

    Base.metadata.create_all(bind=bind or engine)


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
''',
    'app/models.py': r'''"""SQLAlchemy models for the NDR rescue orchestrator.

PII (names, phones, address lines) lives only in this database, never in logs,
never in timeline details, and never in LLM prompts.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .clock import now_utc
from .db import Base


class NdrEvent(Base):
    """One row per TMS NDR id (dedupe key = ndr_id)."""

    __tablename__ = "ndr_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ndr_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    brand: Mapped[str] = mapped_column(String(120), default="default")
    reason_code: Mapped[str] = mapped_column(String(64), index=True)
    courier_remark: Mapped[Optional[str]] = mapped_column(Text)
    attempt_no: Mapped[Optional[int]] = mapped_column(Integer)
    attempted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    payment_mode: Mapped[Optional[str]] = mapped_column(String(32))
    cod_amount: Mapped[Optional[int]] = mapped_column(Integer)

    # Sensitive: database only.
    customer_name: Mapped[Optional[str]] = mapped_column(String(200))
    customer_phone: Mapped[Optional[str]] = mapped_column(String(32))
    preferred_language: Mapped[Optional[str]] = mapped_column(String(16))
    address_line1: Mapped[Optional[str]] = mapped_column(Text)
    address_city: Mapped[Optional[str]] = mapped_column(String(120))
    address_pincode: Mapped[Optional[str]] = mapped_column(String(16))

    items_json: Mapped[Optional[list[Any]]] = mapped_column(JSON)
    tms_status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class Conversation(Base):
    """Chat thread with one customer about one NDR.

    status: new | awaiting_customer | in_progress | confirming | resolved |
            rto | opted_out | closed | handed_over
    outcome (final): reattempt | address_update | prepaid | rto | opt_out |
                     close_politely | handover
    """

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ndr_id: Mapped[str] = mapped_column(ForeignKey("ndr_events.ndr_id"), unique=True, index=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    brand: Mapped[str] = mapped_column(String(120), default="default")
    reason_code: Mapped[str] = mapped_column(String(64))
    language: Mapped[str] = mapped_column(String(16), default="en")

    status: Mapped[str] = mapped_column(String(24), default="new", index=True)
    outcome: Mapped[Optional[str]] = mapped_column(String(32))
    last_intent: Mapped[Optional[str]] = mapped_column(String(32))

    # True while a human (or an automatic handover) owns the thread: the agent is silent.
    human_takeover: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    takeover_by: Mapped[Optional[str]] = mapped_column(String(64))
    takeover_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    handover_reason: Mapped[Optional[str]] = mapped_column(String(64))

    # Agent scratch space: pending proposal, collected fields, retry counters.
    draft_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc
    )
    first_contacted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_customer_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_agent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Message(Base):
    """Every inbound and outbound chat message (ops console transcript)."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # customer | agent | ops | system
    body: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(String(16), default="en")
    template_id: Mapped[Optional[str]] = mapped_column(String(64))
    meta_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)


class WriteJob(Base):
    """A confirmed TMS write, saved with its own idempotency key before sending.

    status: pending (saved, never sent) | sending (sent, outcome unknown) |
            confirmed | failed | superseded (replaced by a newer choice before sending)
    """

    __tablename__ = "write_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    ndr_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(16))  # reattempt|address|prepaid|rto|opt_out
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    idempotency_key: Mapped[str] = mapped_column(String(80), unique=True, index=True)

    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64))
    last_error: Mapped[Optional[str]] = mapped_column(String(240))
    response_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    superseded_by_id: Mapped[Optional[int]] = mapped_column(Integer)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class Reminder(Base):
    """At most one reminder per conversation (DB unique constraint)."""

    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id"), unique=True, index=True
    )
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="scheduled", index=True)
    # status: scheduled | sent | missed | cancelled
    note: Mapped[Optional[str]] = mapped_column(String(200))
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now_utc, onupdate=now_utc
    )


class TimelineEvent(Base):
    """Per-shipment audit timeline of every event (M4)."""

    __tablename__ = "timeline_events"
    __table_args__ = (Index("ix_timeline_awb_at", "awb", "at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    ndr_id: Mapped[Optional[str]] = mapped_column(String(64))
    conversation_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
    actor: Mapped[str] = mapped_column(String(16), default="system")  # system|agent|customer|ops|tms
    event: Mapped[str] = mapped_column(String(48))
    detail: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)


class OptOut(Base):
    """STOP suppression list, keyed by a keyed hash of the phone number."""

    __tablename__ = "opt_outs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    phone_masked: Mapped[str] = mapped_column(String(16), default="")
    awb: Mapped[Optional[str]] = mapped_column(String(64))
    ndr_id: Mapped[Optional[str]] = mapped_column(String(64))
    conversation_id: Mapped[Optional[int]] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16), default="stop")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc)
''',
    'app/redact.py': r'''"""PII masking and log redaction helpers.

Customer phone numbers and addresses must not appear in logs or LLM prompts.
These helpers are used by the TMS client logging, the job timeline and tests.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re

# Indian mobile numbers: 10 digits starting 6-9, optional +91 / 0 prefix.
_PHONE_RE = re.compile(r"(?<![\d])(?:\+?91[\s-]?|0)?([6-9]\d{9})(?![\d])")
_TMS_KEY_RE = re.compile(r"\btms_[A-Za-z0-9_\-]{8,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{10,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _digits(value: str | int | None) -> str:
    return re.sub(r"\D", "", str(value or ""))


def mask_phone(phone: str | int | None) -> str:
    """Keep only the last two digits: 9167021521 -> ********21."""
    digits = _digits(phone)
    if not digits:
        return "*" * 6
    if len(digits) <= 2:
        return "*" * 6
    return "*" * (len(digits) - 2) + digits[-2:]


def mask_name(name: str | None) -> str:
    """Kavya Sharma -> K*** (first initial only)."""
    text = (name or "").strip()
    if not text:
        return "***"
    return text[0].upper() + "***"


def normalize_phone(phone: str | int | None) -> str:
    """Return the last 10 digits of an Indian mobile number ('' if none)."""
    digits = _digits(phone)
    return digits[-10:] if len(digits) >= 10 else digits


def phone_hash(phone: str | int | None, secret: str) -> str:
    """Keyed hash of a phone number for opt-out suppression without storing the number."""
    normalized = normalize_phone(phone)
    return hmac.new(secret.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def redact_phones(text: str) -> str:
    return _PHONE_RE.sub("[PHONE]", text)


def redact_secrets(text: str) -> str:
    text = _TMS_KEY_RE.sub("[REDACTED]", text)
    text = _GOOGLE_KEY_RE.sub("[REDACTED]", text)
    return _BEARER_RE.sub(r"\1[REDACTED]", text)


def redact_for_log(text: object) -> str:
    """Make arbitrary text safe for logs/timeline details."""
    return redact_secrets(redact_phones(str(text)))


class SafeLogFilter(logging.Filter):
    """Logging filter that redacts phone numbers, API keys and bearer tokens."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            message = str(record.msg)
        record.msg = redact_for_log(message)
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_for_log(record.exc_text)
        return True


def install_safe_log_filter(logger: logging.Logger | None = None) -> None:
    """Attach SafeLogFilter once to the ndr loggers (idempotent)."""
    target = logger or logging.getLogger("ndr")
    if any(isinstance(f, SafeLogFilter) for f in target.filters):
        return
    target.addFilter(SafeLogFilter())
''',
    'app/timeline.py': r'''"""Per-shipment timeline writer. Details are redacted so no PII leaks into audit rows."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .clock import now_utc
from .models import TimelineEvent
from .redact import redact_for_log


def add_event(
    db: Session,
    *,
    awb: str,
    event: str,
    actor: str = "system",
    detail: str = "",
    ndr_id: Optional[str] = None,
    conversation_id: Optional[int] = None,
    meta: Optional[dict[str, Any]] = None,
    at: Optional[datetime] = None,
) -> TimelineEvent:
    row = TimelineEvent(
        awb=awb,
        ndr_id=ndr_id,
        conversation_id=conversation_id,
        at=at or now_utc(),
        actor=actor,
        event=event,
        detail=redact_for_log(detail)[:1000],
        meta_json=meta,
    )
    db.add(row)
    return row


def get_timeline(db: Session, awb: str) -> list[TimelineEvent]:
    return list(
        db.scalars(
            select(TimelineEvent)
            .where(TimelineEvent.awb == awb)
            .order_by(TimelineEvent.at.asc(), TimelineEvent.id.asc())
        ).all()
    )
''',
    'app/rules.py': r'''"""Deterministic business rules (no LLM here).

* re-attempt dates: today .. today+3 in IST, never Sunday; nearest valid day offered;
* pincode format: exactly 6 digits (serviceability is checked separately via TMS);
* reminders: one hour after the opening message, quiet hours 21:00-09:00 IST,
  quiet hours pause the lateness clock, grace window 2 hours.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .clock import ensure_utc, ist_time_utc, to_ist

VALID_SLOTS = ("morning", "afternoon", "evening")
REATTEMPT_WINDOW_DAYS = 3
PINCODE_RE = re.compile(r"^\d{6}$")

QUIET_START_HOUR = 21
QUIET_END_HOUR = 9


# ------------------------------------------------------------------ reattempt dates
def is_valid_slot(slot: str | None) -> bool:
    return slot in VALID_SLOTS


def valid_reattempt_dates(today: date) -> list[date]:
    """Today .. today+3 (IST), excluding Sundays."""
    days = [today + timedelta(days=i) for i in range(REATTEMPT_WINDOW_DAYS + 1)]
    return [d for d in days if d.weekday() != 6]  # Monday=0 .. Sunday=6


@dataclass(frozen=True)
class DateCheck:
    ok: bool
    requested: date
    suggested: date | None = None
    reason: str | None = None  # "SUNDAY" | "OUT_OF_RANGE"


def check_reattempt_date(requested: date, today: date) -> DateCheck:
    """Validate a requested delivery date; if invalid, suggest the nearest valid one.

    On a tie (Sunday asked: Saturday is -1 day, Monday is +1 day) we prefer the
    later date, because the customer asked to delay delivery.
    """
    valid = valid_reattempt_dates(today)
    if requested in valid:
        return DateCheck(ok=True, requested=requested)
    reason = "SUNDAY" if requested.weekday() == 6 else "OUT_OF_RANGE"
    suggested = min(
        valid,
        key=lambda d: (abs((d - requested).days), 0 if d >= requested else 1),
    )
    return DateCheck(ok=False, requested=requested, suggested=suggested, reason=reason)


# ------------------------------------------------------------------------ pincode
def is_valid_pincode_format(pin: str | None) -> bool:
    """Exactly 6 digits. 5-digit typos like 41102 are rejected locally."""
    return bool(PINCODE_RE.fullmatch(str(pin or "").strip()))


# ----------------------------------------------------------------------- reminders
def _in_quiet_hour(hour: int, quiet_start: int, quiet_end: int) -> bool:
    return hour >= quiet_start or hour < quiet_end


def is_quiet_time(
    dt: datetime, *, quiet_start: int = QUIET_START_HOUR, quiet_end: int = QUIET_END_HOUR
) -> bool:
    return _in_quiet_hour(to_ist(dt).hour, quiet_start, quiet_end)


def next_allowed_send_time(
    dt: datetime, *, quiet_start: int = QUIET_START_HOUR, quiet_end: int = QUIET_END_HOUR
) -> datetime:
    """If dt is inside quiet hours, move it to quiet_end (09:00 IST) next; else dt."""
    dt = ensure_utc(dt)
    ist = to_ist(dt)
    if not _in_quiet_hour(ist.hour, quiet_start, quiet_end):
        return dt
    day = ist.date() if ist.hour < quiet_end else ist.date() + timedelta(days=1)
    return ist_time_utc(day, quiet_end)


@dataclass(frozen=True)
class ReminderSchedule:
    due_at: datetime
    deadline_at: datetime


def compute_reminder_schedule(
    created_at: datetime,
    *,
    delay_minutes: int = 60,
    grace_hours: int = 2,
    quiet_start: int = QUIET_START_HOUR,
    quiet_end: int = QUIET_END_HOUR,
) -> ReminderSchedule:
    """Reminder due `delay_minutes` after the opening message.

    If that lands in quiet hours it moves to 09:00 IST, and the grace window is
    measured from the moved time ("lateness counted from 9 am").
    """
    raw_due = ensure_utc(created_at) + timedelta(minutes=delay_minutes)
    due = next_allowed_send_time(raw_due, quiet_start=quiet_start, quiet_end=quiet_end)
    return ReminderSchedule(due_at=due, deadline_at=due + timedelta(hours=grace_hours))


def reminder_action(
    now: datetime,
    due_at: datetime,
    deadline_at: datetime,
    *,
    quiet_start: int = QUIET_START_HOUR,
    quiet_end: int = QUIET_END_HOUR,
) -> str:
    """Decide what the reminder worker should do now.

    Returns "not_due" | "defer" (quiet hours) | "send" | "missed".
    Quiet hours pause the lateness clock: for anything still pending at 09:00,
    lateness is counted from 09:00 IST (so the grace window ends at 11:00).
    """
    now = ensure_utc(now)
    due = ensure_utc(due_at)
    deadline = ensure_utc(deadline_at)
    ist_now = to_ist(now)
    if _in_quiet_hour(ist_now.hour, quiet_start, quiet_end):
        return "defer"
    if now < due:
        return "not_due"
    quiet_end_today = ist_time_utc(ist_now.date(), quiet_end)
    base = max(due, quiet_end_today)
    effective_deadline = base + (deadline - due)  # keep the same grace duration
    return "send" if now <= effective_deadline else "missed"
''',
    'app/ingest.py': r'''"""NDR ingestion: upsert deduped NDR events and poll the TMS feed page by page."""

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
''',
    'app/jobs.py': r'''"""Idempotent TMS write-back jobs.

Rules implemented here (design rule 3):
  * a confirmed action is saved as a job with its own Idempotency-Key BEFORE sending;
  * retries reuse that key; a changed choice creates a NEW job (old pending one is superseded);
  * after a timeout / 5xx we read the shipment to see whether the write landed:
      - landed  -> confirmed, no resend;
      - not yet -> retry with the same key, then read again to confirm.
  * jobs live in the database, so a restart resumes them (`resume_pending_jobs`).
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import timeline
from .clock import now_utc
from .models import WriteJob
from .redact import redact_for_log
from .tms.client import TmsClient
from .tms.errors import (
    TmsAuthError,
    TmsError,
    TmsNotFoundError,
    TmsRateLimited,
    TmsValidationError,
)

ACTIONS = ("reattempt", "address", "prepaid", "rto", "opt_out")
TERMINAL_STATUSES = ("confirmed", "failed", "superseded")


def new_idempotency_key() -> str:
    return f"ndr-{uuid.uuid4().hex}"


def _clean_payload(action: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    p = dict(payload or {})
    if action == "reattempt":
        for key in ("date", "slot"):
            if not str(p.get(key) or "").strip():
                raise ValueError(f"reattempt payload requires {key!r}")
        clean = {"date": str(p["date"]), "slot": str(p["slot"])}
        if p.get("note"):
            clean["note"] = str(p["note"])
        return clean
    if action == "address":
        clean = {}
        for key in ("line1", "landmark", "city", "pincode"):
            value = str(p.get(key) or "").strip()
            if not value:
                raise ValueError(f"address payload requires {key!r}")
            clean[key] = value
        return clean
    if action == "prepaid":
        return {}
    if action == "rto":
        reason = str(p.get("reason") or "").strip()
        if not reason:
            raise ValueError("rto payload requires 'reason'")
        return {"reason": reason}
    if action == "opt_out":
        return {}
    raise ValueError(f"unknown action {action!r}")


def job_summary(action: str, payload: dict[str, Any] | None) -> str:
    """Short, PII-free description used in timeline details."""
    p = payload or {}
    if action == "reattempt":
        return f"Re-attempt {p.get('date')} {p.get('slot')}"
    if action == "address":
        return f"Address update (pincode {p.get('pincode')})"
    if action == "prepaid":
        return "Switch payment mode to prepaid"
    if action == "rto":
        return "Mark RTO"
    if action == "opt_out":
        return "Opt out customer"
    return action


def enqueue_job(
    db: Session,
    *,
    awb: str,
    action: str,
    payload: dict[str, Any] | None,
    conversation_id: int | None = None,
    ndr_id: str | None = None,
    max_attempts: int = 3,
) -> WriteJob:
    """Persist a confirmed write as a PENDING job (never sends anything itself).

    Caller must commit before calling execute_job. A newer choice for the same
    conversation + action supersedes any still-PENDING older job.
    """
    clean = _clean_payload(action, payload)
    prior: list[WriteJob] = []
    if conversation_id is not None:
        prior = list(
            db.scalars(
                select(WriteJob).where(
                    WriteJob.conversation_id == conversation_id,
                    WriteJob.action == action,
                    WriteJob.status == "pending",
                )
            ).all()
        )

    job = WriteJob(
        conversation_id=conversation_id,
        ndr_id=ndr_id,
        awb=awb,
        action=action,
        payload_json=clean,
        idempotency_key=new_idempotency_key(),
        status="pending",
        attempts=0,
        max_attempts=max(1, int(max_attempts)),
    )
    db.add(job)
    db.flush()
    for old in prior:
        old.status = "superseded"
        old.superseded_by_id = job.id
    timeline.add_event(
        db,
        awb=awb,
        ndr_id=ndr_id,
        conversation_id=conversation_id,
        actor="system",
        event="job.created",
        detail=job_summary(action, clean),
        meta={"job_id": job.id, "action": action},
    )
    db.flush()
    return job


def job_matches(action: str, payload: dict[str, Any] | None, data: Any) -> bool:
    """Does this shipment (GET response or write response) show the intended change?"""
    if not isinstance(data, dict):
        return False
    p = payload or {}
    if action == "reattempt":
        nxt = data.get("next_attempt") or {}
        return nxt.get("date") == p.get("date") and nxt.get("slot") == p.get("slot")
    if action == "address":
        addr = data.get("address") or {}
        return all(addr.get(k) == p.get(k) for k in ("line1", "landmark", "city", "pincode"))
    if action == "prepaid":
        return str(data.get("payment_mode") or "").upper().startswith("PREPAID")
    if action == "rto":
        return data.get("status") == "RTO_CONFIRMED"
    if action == "opt_out":
        return data.get("opted_out") is True
    return False


def _send(job: WriteJob, client: TmsClient) -> dict[str, Any]:
    p = job.payload_json or {}
    kw = {"idempotency_key": job.idempotency_key}
    if job.action == "reattempt":
        return client.create_reattempt(
            job.awb, p["date"], p["slot"], p.get("note", ""), **kw
        )
    if job.action == "address":
        return client.update_address(
            job.awb,
            line1=p["line1"],
            landmark=p["landmark"],
            city=p["city"],
            pincode=p["pincode"],
            **kw,
        )
    if job.action == "prepaid":
        return client.set_prepaid(job.awb, **kw)
    if job.action == "rto":
        return client.mark_rto(job.awb, p["reason"], **kw)
    if job.action == "opt_out":
        return client.opt_out(job.awb, **kw)
    raise ValueError(f"unknown action {job.action!r}")


def _err_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)[:64]


def _err_text(exc: BaseException, fallback: str) -> str:
    msg = getattr(exc, "message", None) or str(exc) or fallback
    return redact_for_log(msg)[:240]


def _confirm(
    db: Session, job: WriteJob, response: dict[str, Any], *, reconciled: bool, now
) -> None:
    job.status = "confirmed"
    job.confirmed_at = now
    job.response_json = response
    job.last_error_code = None
    job.last_error = None
    db.flush()
    detail = f"{job_summary(job.action, job.payload_json)} confirmed"
    if reconciled:
        detail += " after reading the shipment"
    timeline.add_event(
        db,
        awb=job.awb,
        ndr_id=job.ndr_id,
        conversation_id=job.conversation_id,
        actor="system",
        event="job.confirmed",
        detail=detail,
        meta={
            "job_id": job.id,
            "action": job.action,
            "attempts": job.attempts,
            "reconciled": reconciled,
        },
    )


def _fail(db: Session, job: WriteJob, code: str, message: str, now) -> None:
    job.status = "failed"
    job.last_error_code = code[:64]
    job.last_error = redact_for_log(message)[:240]
    db.flush()
    timeline.add_event(
        db,
        awb=job.awb,
        ndr_id=job.ndr_id,
        conversation_id=job.conversation_id,
        actor="system",
        event="job.failed",
        detail=f"{job_summary(job.action, job.payload_json)} failed ({job.last_error_code})",
        meta={"job_id": job.id, "action": job.action, "code": job.last_error_code},
    )


def _requeue_rate_limited(db: Session, job: WriteJob, exc: TmsRateLimited) -> None:
    """429 means the TMS did not process the write: safe to queue again later."""
    job.status = "pending"
    job.attempts = max(0, job.attempts - 1)
    job.last_error_code = _err_code(exc)
    job.last_error = _err_text(exc, "rate limited")
    db.commit()


def execute_job(
    db: Session,
    job: WriteJob,
    client: TmsClient,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], Any] = now_utc,
    backoff_base: float = 0.5,
    backoff_max: float = 8.0,
) -> WriteJob:
    """Send a PENDING/SENDING job and drive it to CONFIRMED or FAILED.

    The job is committed before the first network call, so a crash cannot lose it.
    Returns the same job object (possibly still `sending` if the TMS could not be
    read to verify; call `resume_pending_jobs` later).
    """
    if job.status in TERMINAL_STATUSES:
        return job
    if job.status != "pending":
        # Already "sending": a previous run crashed or could not verify. Read first.
        return _reconcile(
            db, job, client, last_error=None,
            sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    job.status = "sending"
    job.attempts = (job.attempts or 0) + 1
    job.sent_at = now_fn()
    db.flush()
    try:
        response = _send(job, client)
    except TmsRateLimited as exc:
        _requeue_rate_limited(db, job, exc)
        return job
    except (TmsValidationError, TmsNotFoundError, TmsAuthError) as exc:
        # Definite rejection: the TMS did not apply the write.
        _fail(db, job, _err_code(exc), _err_text(exc, "TMS rejected the write"), now_fn())
        db.commit()
        return job
    except TmsError as exc:
        # Timeout / 5xx / broken 200 body: the write may or may not have landed.
        db.commit()  # persist "sending" before reading
        return _reconcile(
            db, job, client, last_error=exc,
            sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
        )

    if job_matches(job.action, job.payload_json, response):
        _confirm(db, job, response, reconciled=False, now=now_fn())
        db.commit()
        return job
    # A clean 200 that does not show our change: verify against the shipment.
    db.commit()
    return _reconcile(
        db, job, client, last_error=None,
        sleep_fn=sleep_fn, now_fn=now_fn, backoff_base=backoff_base, backoff_max=backoff_max,
    )


def _reconcile(
    db: Session,
    job: WriteJob,
    client: TmsClient,
    *,
    last_error: TmsError | None,
    sleep_fn: Callable[[float], None],
    now_fn: Callable[[], Any],
    backoff_base: float,
    backoff_max: float,
) -> WriteJob:
    """Read the shipment, then retry with the same key and read again."""
    pending_code = _err_code(last_error) if last_error is not None else job.last_error_code

    while True:
        # (1) Read BEFORE deciding to retry.
        try:
            shipment = client.get_shipment(job.awb)
        except TmsError as read_exc:
            # Cannot tell whether the write landed. Keep "sending" for a later resume.
            job.last_error_code = pending_code or _err_code(read_exc)
            job.last_error = _err_text(
                last_error or read_exc, "TMS unreachable while verifying write"
            )
            db.flush()
            timeline.add_event(
                db,
                awb=job.awb,
                ndr_id=job.ndr_id,
                conversation_id=job.conversation_id,
                actor="system",
                event="job.unverified",
                detail=(
                    f"{job_summary(job.action, job.payload_json)}: outcome unknown, "
                    "TMS read failed; will verify again later"
                ),
                meta={"job_id": job.id, "attempts": job.attempts},
            )
            db.commit()
            return job

        if job_matches(job.action, job.payload_json, shipment):
            _confirm(db, job, shipment, reconciled=True, now=now_fn())
            db.commit()
            return job

        if job.attempts >= (job.max_attempts or 1):
            _fail(
                db, job, pending_code or "WRITE_FAILED",
                _err_text(last_error, "TMS write not confirmed after maximum attempts"),
                now_fn(),
            )
            db.commit()
            return job

        # (2) Not applied: retry with the SAME Idempotency-Key.
        delay = min(backoff_max, backoff_base * (2 ** max(0, job.attempts - 1)))
        if delay > 0:
            sleep_fn(delay)
        job.attempts += 1
        job.sent_at = now_fn()
        db.flush()
        timeline.add_event(
            db,
            awb=job.awb,
            ndr_id=job.ndr_id,
            conversation_id=job.conversation_id,
            actor="system",
            event="job.retry",
            detail=(
                f"{job_summary(job.action, job.payload_json)}: not applied, retrying "
                f"with the same idempotency key (attempt {job.attempts})"
            ),
            meta={"job_id": job.id, "attempt": job.attempts},
        )
        db.commit()

        try:
            response = _send(job, client)
        except TmsRateLimited as exc:
            _requeue_rate_limited(db, job, exc)
            return job
        except (TmsValidationError, TmsNotFoundError, TmsAuthError) as exc:
            _fail(db, job, _err_code(exc), _err_text(exc, "TMS rejected the write"), now_fn())
            db.commit()
            return job
        except TmsError as exc:
            last_error = exc
            pending_code = _err_code(exc)
            db.commit()
            continue  # read again AFTER the failed retry

        # (3) Read AFTER a 2xx retry to confirm the change really landed.
        try:
            shipment = client.get_shipment(job.awb)
        except TmsError as read_exc:
            if job_matches(job.action, job.payload_json, response):
                _confirm(db, job, response, reconciled=False, now=now_fn())
                db.commit()
                return job
            last_error = read_exc
            pending_code = "UNVERIFIED"
            db.commit()
            continue

        if job_matches(job.action, job.payload_json, shipment):
            _confirm(db, job, shipment, reconciled=True, now=now_fn())
            db.commit()
            return job

        last_error = None
        pending_code = "UNEXPECTED_RESPONSE"
        db.commit()
        # Loop: the read at the top will decide whether attempts remain.


def resume_pending_jobs(
    db: Session,
    client: TmsClient,
    *,
    limit: int = 100,
    **kwargs: Any,
) -> list[WriteJob]:
    """Resume PENDING/SENDING jobs left in the database (startup, restart, cron)."""
    jobs = list(
        db.scalars(
            select(WriteJob)
            .where(WriteJob.status.in_(("pending", "sending")))
            .order_by(WriteJob.id.asc())
            .limit(limit)
        ).all()
    )
    for job in jobs:
        execute_job(db, job, client, **kwargs)
    return jobs
''',
    'app/tms/__init__.py': r'''"""TMS (transport management system) client package."""

from .client import TmsClient
from .errors import (
    TmsAuthError,
    TmsError,
    TmsNotFoundError,
    TmsProtocolError,
    TmsRateLimited,
    TmsServerError,
    TmsTransportError,
    TmsValidationError,
)
from .ratelimit import KeyedRateLimiter

__all__ = [
    "TmsClient",
    "KeyedRateLimiter",
    "TmsError",
    "TmsTransportError",
    "TmsServerError",
    "TmsRateLimited",
    "TmsValidationError",
    "TmsNotFoundError",
    "TmsAuthError",
    "TmsProtocolError",
]
''',
    'app/tms/errors.py': r'''"""TMS error types.

`ambiguous=True` means the request may have been applied by the TMS even though
we did not get a clean success (timeout, 5xx, broken 200 body). Callers must
read the shipment to find out before retrying a write.
"""

from __future__ import annotations


class TmsError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.retry_after = retry_after


class TmsTransportError(TmsError):
    """Timeout or connection error. Outcome of a write is unknown."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="TRANSPORT", retryable=True, ambiguous=True)


class TmsServerError(TmsError):
    """5xx response. Outcome of a write is unknown."""


class TmsProtocolError(TmsError):
    """200 response whose body was not JSON we understand."""

    def __init__(self, message: str, *, status_code: int | None = 200) -> None:
        super().__init__(
            message, status_code=status_code, code="BAD_RESPONSE", retryable=True, ambiguous=True
        )


class TmsRateLimited(TmsError):
    """429 that persisted after honoring Retry-After. The request was not processed."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(
            message,
            status_code=429,
            code="RATE_LIMITED",
            retryable=True,
            ambiguous=False,
            retry_after=retry_after,
        )


class TmsValidationError(TmsError):
    """4xx business-rule rejection (SUNDAY, BAD_DATE, BAD_PINCODE, ...). Never applied."""


class TmsNotFoundError(TmsError):
    """404 NOT_FOUND. Never applied."""


class TmsAuthError(TmsError):
    """401/403 bad or missing key. Never applied."""
''',
    'app/tms/ratelimit.py': r'''"""Per-key sliding-window rate limiter (TMS allows 30 requests / minute / key)."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class KeyedRateLimiter:
    """At most `limit` acquisitions per key in any rolling `window_seconds`.

    The clock and sleep are injectable so tests run instantly.
    """

    def __init__(
        self,
        limit: int = 30,
        window_seconds: float = 60.0,
        *,
        time_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._limit = int(limit)
        self._window = float(window_seconds)
        self._time = time_fn
        self._sleep = sleep_fn
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def window_seconds(self) -> float:
        return self._window

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._events.setdefault(key, deque())
        cutoff = now - self._window
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def acquire(self, key: str) -> float:
        """Block until a slot is free for `key`. Returns total seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._time()
                q = self._prune(key, now)
                if len(q) < self._limit:
                    q.append(now)
                    return waited
                wait = max(0.0, q[0] + self._window - now)
            # Sleep without holding the lock so other keys are not blocked.
            self._sleep(wait)
            waited += wait

    def reset(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._events.clear()
            else:
                self._events.pop(key, None)
''',
    'app/tms/client.py': r'''"""TMS HTTP client for the Dellivery sandbox.

Shapes are taken from live sandbox responses (see docs / phase 2 probes):
  GET  /v1/ndr?status=open&page=1&per_page=50
       -> {"data":[...], "page":1, "per_page":50, "total":2000, "next_page":2|null}
  GET  /v1/shipments/{awb}
       -> {"awb","brand","status","payment_mode","cod_amount","address":{...},
           "next_attempt":null|{"date","slot"},"opted_out":bool,"timeline":[...]}
  errors -> {"error":{"code":"SUNDAY","message":"No deliveries on Sunday"}} (422)
            {"error":{"code":"INTERNAL","message":"Upstream timeout"}}   (500)
            {"error":{"code":"NOT_FOUND","message":"No such shipment"}}  (404)
  writes -> 200 with a shipment-like body (status / next_attempt / address /
            payment_mode / payment_link / opted_out).

Retry policy:
  * reads retry 5xx, timeouts and broken 200 bodies with exponential backoff;
  * 429 always waits Retry-After (the request was rejected, so this is safe);
  * writes are sent ONCE per call. The job layer reads the shipment before and
    after retrying a write, reusing the same Idempotency-Key.
"""

from __future__ import annotations

import hashlib
import logging
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator
from urllib.parse import quote

import httpx

from ..config import Settings
from .errors import (
    TmsAuthError,
    TmsError,
    TmsNotFoundError,
    TmsProtocolError,
    TmsRateLimited,
    TmsServerError,
    TmsTransportError,
    TmsValidationError,
)
from .ratelimit import KeyedRateLimiter

log = logging.getLogger("ndr.tms")


def _q(value: str) -> str:
    return quote(str(value), safe="")


def parse_retry_after(value: str | None, default: float) -> float:
    """Retry-After may be seconds ("2") or an HTTP date. Missing -> default."""
    if not value:
        return default
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return default


def _error_fields(response: httpx.Response) -> tuple[str | None, str]:
    try:
        body = response.json()
    except Exception:
        return None, (response.text or "")[:200]
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return err.get("code"), str(err.get("message") or "")
    return None, str(body)[:200]


class TmsClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        limiter: KeyedRateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
        max_rate_limit_waits: int = 5,
    ) -> None:
        if not base_url:
            raise ValueError("TMS base_url is required")
        if not api_key:
            raise ValueError("TMS API key is required")
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._backoff_base = float(backoff_base)
        self._backoff_max = float(backoff_max)
        self._sleep = sleep_fn
        self._rand = rand_fn
        self._max_rate_limit_waits = max(0, int(max_rate_limit_waits))
        self._limiter = limiter or KeyedRateLimiter(
            limit=30, window_seconds=60.0, sleep_fn=sleep_fn
        )
        # Rate limiting is per API key; never keep the raw key in dicts/logs.
        self._limiter_key = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]
        self._http = httpx.Client(
            base_url=self._base_url,
            timeout=timeout,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    # ------------------------------------------------------------------ core
    def _backoff_delay(self, attempt_index: int) -> float:
        """Exponential backoff with 50-100% jitter (attempt_index starts at 0)."""
        cap = self._backoff_base * (2 ** attempt_index)
        base = min(self._backoff_max, cap)
        return base * (0.5 + 0.5 * self._rand())

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        retry_budget = self._max_retries if retries is None else max(0, int(retries))
        retries_used = 0
        rate_limit_waits = 0

        headers: dict[str, str] = {"Authorization": f"Bearer {self._api_key}"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        while True:
            self._limiter.acquire(self._limiter_key)
            err: TmsError | None = None
            try:
                response = self._http.request(
                    method, path, params=params, json=json_body, headers=headers
                )
            except httpx.TimeoutException:
                err = TmsTransportError(f"{method} {path} timed out")
            except httpx.HTTPError as exc:
                err = TmsTransportError(
                    f"{method} {path} transport error ({type(exc).__name__})"
                )
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        data = response.json() if response.content else {}
                    except ValueError:
                        err = TmsProtocolError(
                            f"{method} {path} returned {status} with a non-JSON body",
                            status_code=status,
                        )
                    else:
                        if isinstance(data, dict):
                            return data
                        err = TmsProtocolError(
                            f"{method} {path} returned {status} with unexpected JSON",
                            status_code=status,
                        )
                elif status == 429:
                    wait = parse_retry_after(
                        response.headers.get("Retry-After"),
                        self._backoff_delay(rate_limit_waits),
                    )
                    if rate_limit_waits >= self._max_rate_limit_waits:
                        raise TmsRateLimited(
                            f"{method} {path} still rate limited after {rate_limit_waits} waits",
                            retry_after=wait,
                        )
                    rate_limit_waits += 1
                    log.warning(
                        "TMS 429 on %s %s; waiting %.2fs (Retry-After)",
                        method, path, wait,
                    )
                    if wait > 0:
                        self._sleep(wait)
                    continue
                else:
                    code, message = _error_fields(response)
                    text = message or f"HTTP {status}"
                    if status in (401, 403):
                        raise TmsAuthError(
                            f"{method} {path} -> {status} {code or 'AUTH'}: {text}",
                            status_code=status, code=code or "AUTH",
                        )
                    if status == 404:
                        raise TmsNotFoundError(
                            f"{method} {path} -> 404 {code or 'NOT_FOUND'}: {text}",
                            status_code=status, code=code or "NOT_FOUND",
                        )
                    if 400 <= status < 500:
                        raise TmsValidationError(
                            f"{method} {path} -> {status} {code or 'VALIDATION'}: {text}",
                            status_code=status, code=code or "VALIDATION",
                        )
                    err = TmsServerError(
                        f"{method} {path} -> {status} {code or 'SERVER'}: {text}",
                        status_code=status,
                        code=code or "SERVER",
                        retryable=True,
                        ambiguous=True,
                    )

            # Uniform retry path for 5xx, transport errors and broken bodies.
            if not err.retryable or retries_used >= retry_budget:
                raise err
            delay = self._backoff_delay(retries_used)
            retries_used += 1
            log.warning(
                "TMS %s on %s %s; retry %d/%d in %.2fs",
                err.code or type(err).__name__, method, path,
                retries_used, retry_budget, delay,
            )
            if delay > 0:
                self._sleep(delay)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request("GET", path, params=params)

    def _write(self, path: str, body: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        if not idempotency_key or not str(idempotency_key).strip():
            raise ValueError("idempotency_key is required for every TMS write")
        # One attempt per call: the job layer reconciles 5xx/timeouts by reading
        # the shipment and retrying with the same key. 429 is still retried here.
        return self._request(
            "POST", path, json_body=body, idempotency_key=str(idempotency_key), retries=0
        )

    # ----------------------------------------------------------------- reads
    def list_ndr(
        self,
        *,
        status: str = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> dict[str, Any]:
        if awb is not None:
            params: dict[str, Any] = {"awb": awb}
        else:
            params = {"status": status, "page": int(page), "per_page": int(per_page)}
        return self._get("/v1/ndr", params=params)

    def iter_ndr_pages(self, *, status: str = "open", per_page: int = 50) -> Iterator[dict[str, Any]]:
        """Yield raw page payloads, following next_page until it is null."""
        page: int | None = 1
        seen: set[int] = set()
        while page is not None:
            if page in seen:
                raise TmsProtocolError(f"TMS pagination loop detected at page {page}")
            seen.add(page)
            payload = self.list_ndr(status=status, page=page, per_page=per_page)
            if not isinstance(payload.get("data"), list):
                raise TmsProtocolError("TMS NDR page has no 'data' list")
            yield payload
            nxt = payload.get("next_page")
            if nxt is None:
                break
            try:
                page = int(nxt)
            except (TypeError, ValueError) as exc:
                raise TmsProtocolError("TMS NDR page has an invalid next_page") from exc

    def iter_ndr(self, *, status: str = "open", per_page: int = 50) -> Iterator[dict[str, Any]]:
        for payload in self.iter_ndr_pages(status=status, per_page=per_page):
            for item in payload["data"]:
                yield item

    def get_shipment(self, awb: str) -> dict[str, Any]:
        return self._get(f"/v1/shipments/{_q(awb)}")

    def get_pincode(self, pincode: str) -> dict[str, Any]:
        return self._get(f"/v1/pincodes/{_q(pincode)}")

    # ---------------------------------------------------------------- writes
    def create_reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        note: str = "",
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"date": date, "slot": slot}
        if note:
            body["note"] = note
        return self._write(f"/v1/shipments/{_q(awb)}/reattempt", body, idempotency_key)

    def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        body = {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        return self._write(f"/v1/shipments/{_q(awb)}/address", body, idempotency_key)

    def set_prepaid(self, awb: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(
            f"/v1/shipments/{_q(awb)}/payment-mode", {"mode": "prepaid"}, idempotency_key
        )

    def mark_rto(self, awb: str, reason: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(f"/v1/shipments/{_q(awb)}/rto", {"reason": reason}, idempotency_key)

    def opt_out(self, awb: str, *, idempotency_key: str) -> dict[str, Any]:
        return self._write(f"/v1/shipments/{_q(awb)}/opt-out", {}, idempotency_key)

    # ------------------------------------------------------ sandbox helpers
    def register_webhook(self, url: str) -> dict[str, Any]:
        return self._request("POST", "/v1/webhooks", json_body={"url": url})

    def create_sandbox_ndr(
        self,
        reason_code: str,
        *,
        language: str | None = None,
        customer_name: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"reason_code": reason_code}
        if language is not None:
            body["language"] = language
        if customer_name is not None:
            body["customer_name"] = customer_name
        # Not idempotent on the TMS side: send once so we never create duplicates.
        return self._request("POST", "/v1/sandbox/ndr", json_body=body, retries=0)

    # --------------------------------------------------------------- plumbing
    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        limiter: KeyedRateLimiter | None = None,
    ) -> "TmsClient":
        if limiter is None:
            limiter = KeyedRateLimiter(
                limit=settings.tms_rate_limit_per_minute, window_seconds=60.0
            )
        return cls(
            settings.tms_base_url,
            settings.tms_api_key.get_secret_value(),
            timeout=settings.tms_timeout_seconds,
            max_retries=settings.tms_max_retries,
            backoff_base=settings.tms_backoff_base_seconds,
            backoff_max=settings.tms_backoff_max_seconds,
            limiter=limiter,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TmsClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:  # never reveal the key
        return f"TmsClient(base_url={self._base_url!r})"
''',
    'tests/__init__.py': r'''"""Test suite for Dellivery NDR Rescue."""
''',
    'tests/conftest.py': r'''from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base
from app import models  # noqa: F401  (register tables on Base.metadata)
from tests.helpers import FakeClock


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session_ = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session_()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
''',
    'tests/fake_tms.py': r'''"""In-memory fake of the Dellivery TMS sandbox.

Response shapes, status codes and error codes mirror the live sandbox probes:
  page meta:            {"data":[...],"page":1,"per_page":50,"total":2000,"next_page":2}
  GET shipment:         {"awb","brand","status","payment_mode","cod_amount","address",
                         "next_attempt","opted_out","timeline"}
  write success:        {"awb","status","next_attempt","address","payment_mode",
                         "payment_link","opted_out"}
  errors:               {"error":{"code":"SUNDAY","message":"No deliveries on Sunday"}} (422)
                        {"error":{"code":"INTERNAL","message":"Upstream timeout"}}   (500)
  idempotent replay:    same Idempotency-Key -> same response, no second timeline entry
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

INTERNAL_ERROR = {"error": {"code": "INTERNAL", "message": "Upstream timeout"}}
NOT_FOUND_ROUTE = {"error": {"code": "NOT_FOUND", "message": "No such route"}}
WRITE_PATH_RE = re.compile(r"^/v1/shipments/([^/]+)/(reattempt|address|payment-mode|rto|opt-out)$")


def _err(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


class FakeTMS:
    def __init__(self, today: date | None = None) -> None:
        self.today = today or date(2026, 12, 24)  # Thursday
        self.shipments: dict[str, dict[str, Any]] = {}
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.ndr_status: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.faults: list[dict[str, Any]] = []
        self.idem: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {}
        self.webhooks: list[str] = []
        self.serviceable: set[str] = {
            "110001", "110016", "226010", "302018", "400013", "400021",
            "411021", "500032", "560038", "560076", "600020", "641012", "641080",
        }
        self._clock = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        self._seq = 0

    # ------------------------------------------------------------- fixtures
    def _tick(self) -> str:
        self._clock += timedelta(seconds=1)
        return self._clock.strftime("%Y-%m-%dT%H:%M:%S.") + f"{self._clock.microsecond // 1000:03d}Z"

    def add_ndr(
        self,
        awb: str,
        *,
        ndr_id: str | None = None,
        brand: str = "Wakefit",
        reason_code: str = "FUTURE_DELIVERY_REQUESTED",
        phone: str = "9167021521",
        name: str = "Kavya Sharma",
        language: str | None = None,
        line1: str = "108, Civil Lines",
        city: str = "Mumbai",
        pincode: str = "400013",
        cod_amount: int = 399,
        status: str = "open",
    ) -> dict[str, Any]:
        self._seq += 1
        ndr_id = ndr_id or f"NDR{self._seq:05d}"
        ndr = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": brand,
            "reason_code": reason_code,
            "courier_remark": "test fixture",
            "attempt_no": 1,
            "attempted_at": self._tick(),
            "payment_mode": "COD",
            "cod_amount": cod_amount,
            "customer": {"name": name, "phone": phone, "preferred_language": language},
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
        }
        self.ndrs[ndr_id] = ndr
        self.ndr_status[ndr_id] = status
        return ndr

    def add_shipment(
        self,
        awb: str,
        *,
        ndr_id: str | None = None,
        brand: str = "Wakefit",
        reason_code: str = "FUTURE_DELIVERY_REQUESTED",
        phone: str = "9167021521",
        name: str = "Kavya Sharma",
        language: str | None = None,
        line1: str = "108, Civil Lines",
        city: str = "Mumbai",
        pincode: str = "400013",
        cod_amount: int = 399,
        payment_mode: str = "COD",
        status: str = "NDR",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        ndr = self.add_ndr(
            awb, ndr_id=ndr_id, brand=brand, reason_code=reason_code, phone=phone,
            name=name, language=language, line1=line1, city=city, pincode=pincode,
            cod_amount=cod_amount,
        )
        shipment: dict[str, Any] = {
            "awb": awb,
            "brand": brand,
            "status": status,
            "payment_mode": payment_mode,
            "cod_amount": cod_amount,
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "next_attempt": None,
            "opted_out": False,
            "timeline": [{"at": self._tick(), "event": "DELIVERY_FAILED", "detail": reason_code}],
        }
        self.shipments[awb] = shipment
        return ndr, shipment

    def fault(
        self,
        method: str,
        path_contains: str,
        *,
        status: int = 500,
        times: int = 1,
        apply_first: bool = False,
        raise_: str | None = None,
        query: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        """Script a failure. apply_first=True lets the write land, then loses the response."""
        self.faults.append({
            "method": method, "path_contains": path_contains, "status": status,
            "times": times, "apply_first": apply_first, "raise": raise_,
            "query": query, "headers": headers or {}, "body": body,
        })

    # ------------------------------------------------------------- helpers
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _match_fault(self, method: str, path: str, query: dict[str, str]) -> dict[str, Any] | None:
        for fault in self.faults:
            if fault["times"] <= 0:
                continue
            if fault.get("method") and fault["method"] != method:
                continue
            if fault.get("path_contains") and fault["path_contains"] not in path:
                continue
            if fault.get("query"):
                if any(query.get(k) != str(v) for k, v in fault["query"].items()):
                    continue
            return fault
        return None

    def _fault_response(self, fault: dict[str, Any], request: httpx.Request) -> httpx.Response:
        if fault.get("raise") == "timeout":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        status = int(fault.get("status") or 500)
        body = fault.get("body")
        if body is None:
            body = INTERNAL_ERROR if status >= 500 else _err("RATE_LIMITED", "Too many requests")
        return httpx.Response(status, json=body, headers=dict(fault.get("headers") or {}))

    def _public_shipment(self, s: dict[str, Any]) -> dict[str, Any]:
        public = {
            "awb": s["awb"], "brand": s["brand"], "status": s["status"],
            "payment_mode": s["payment_mode"], "cod_amount": s["cod_amount"],
            "address": copy.deepcopy(s["address"]), "next_attempt": copy.deepcopy(s["next_attempt"]),
            "opted_out": s["opted_out"], "timeline": copy.deepcopy(s["timeline"]),
        }
        if s.get("payment_link"):
            public["payment_link"] = s["payment_link"]
        return public

    def _write_body(self, s: dict[str, Any], include_payment_link: bool = True) -> dict[str, Any]:
        body: dict[str, Any] = {
            "awb": s["awb"], "status": s["status"],
            "next_attempt": copy.deepcopy(s["next_attempt"]),
            "address": copy.deepcopy(s["address"]),
            "payment_mode": s["payment_mode"],
            "opted_out": s["opted_out"],
        }
        if include_payment_link:
            body["payment_link"] = s.get("payment_link")
        return body

    def _close_ndrs(self, awb: str) -> None:
        for ndr in self.ndrs.values():
            if ndr["awb"] == awb:
                self.ndr_status[ndr["ndr_id"]] = "closed"

    # ------------------------------------------------------------ transport
    def handle(self, request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        rec = {
            "method": request.method,
            "path": request.url.path,
            "query": dict(request.url.params),
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "json": body,
        }
        self.requests.append(rec)

        fault = self._match_fault(rec["method"], rec["path"], rec["query"])
        if fault is not None:
            fault["times"] -= 1
            if fault.get("apply_first"):
                self._dispatch(rec)  # the write lands, but the client never sees the response
            return self._fault_response(fault, request)
        return self._dispatch(rec)

    def _dispatch(self, rec: dict[str, Any]) -> httpx.Response:
        method, path, query, body = rec["method"], rec["path"], rec["query"], rec["json"]

        if method == "GET" and path == "/v1/ndr":
            return self._get_ndr(query)
        if method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.split("/v1/shipments/", 1)[1]
            s = self.shipments.get(awb)
            if s is None:
                return httpx.Response(404, json=_err("NOT_FOUND", "No such shipment"))
            return httpx.Response(200, json=self._public_shipment(s))
        if method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.split("/v1/pincodes/", 1)[1]
            if not pin.isdigit():
                return httpx.Response(404, json=NOT_FOUND_ROUTE)
            valid = len(pin) == 6
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid and pin in self.serviceable})
        if method == "POST" and path == "/v1/webhooks":
            url = (body or {}).get("url", "")
            self.webhooks.append(url)
            return httpx.Response(200, json={"url": url})
        if method == "POST" and path == "/v1/sandbox/ndr":
            return self._sandbox_create(body or {})
        if method == "POST":
            m = WRITE_PATH_RE.match(path)
            if m:
                awb, action = m.group(1), m.group(2)
                return self._write(awb, action, body or {}, rec["headers"].get("idempotency-key"))
        return httpx.Response(404, json=NOT_FOUND_ROUTE)

    def _get_ndr(self, query: dict[str, str]) -> httpx.Response:
        awb = query.get("awb")
        if awb is not None:
            items = []
            for ndr_id, ndr in self.ndrs.items():
                if ndr["awb"] == awb:
                    item = copy.deepcopy(ndr)
                    item["status"] = self.ndr_status[ndr_id]
                    items.append(item)
            return httpx.Response(200, json={"data": items, "page": 1, "per_page": 1, "total": len(items), "next_page": None})

        status = query.get("status", "open")
        all_items = [copy.deepcopy(n) for nid, n in self.ndrs.items() if self.ndr_status[nid] == status]
        page = max(1, int(query.get("page", 1)))
        per_page = max(1, int(query.get("per_page", 50)))
        start = (page - 1) * per_page
        chunk = all_items[start:start + per_page]
        nxt = page + 1 if start + per_page < len(all_items) else None
        return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per_page, "total": len(all_items), "next_page": nxt})

    def _sandbox_create(self, body: dict[str, Any]) -> httpx.Response:
        self._seq += 1
        nadr_id = f"NDRSB{self._seq:05d}"
        awb = f"DLVSD{self._seq:05d}"
        self.add_shipment(awb, ndr_id=nadr_id, reason_code=body.get("reason_code", "CUSTOMER_NOT_REACHABLE"), language=body.get("language"), name=body.get("customer_name", "Test User"))
        return httpx.Response(201, json=copy.deepcopy(self.ndrs[nadr_id]))

    def _write(self, awb: str, action: str, body: dict[str, Any], idem_key: str | None) -> httpx.Response:
        if idem_key and (awb, action, idem_key) in self.idem:
            status, stored = self.idem[(awb, action, idem_key)]
            return httpx.Response(status, json=copy.deepcopy(stored))

        s = self.shipments.get(awb)
        if s is None:
            return httpx.Response(404, json=_err("NOT_FOUND", "No such shipment"))

        if action == "reattempt":
            d_raw = str(body.get("date") or "")
            slot = str(body.get("slot") or "")
            if slot not in ("morning", "afternoon", "evening"):
                return httpx.Response(422, json=_err("BAD_SLOT", "slot must be morning, afternoon or evening"))
            try:
                d = date.fromisoformat(d_raw)
            except ValueError:
                return httpx.Response(422, json=_err("BAD_DATE", "date must be YYYY-MM-DD"))
            if d.weekday() == 6:
                return httpx.Response(422, json=_err("SUNDAY", "No deliveries on Sunday"))
            if not (self.today <= d <= self.today + timedelta(days=3)):
                return httpx.Response(422, json=_err("BAD_DATE", f"date must be between {self.today} and {self.today + timedelta(days=3)}"))
            s["status"] = "REATTEMPT_SCHEDULED"
            s["next_attempt"] = {"date": d_raw, "slot": slot}
            detail = f"{d_raw} {slot}"
            if body.get("note"):
                detail += f": {body['note']}"
            s["timeline"].append({"at": self._tick(), "event": "REATTEMPT_SCHEDULED", "detail": detail})
            self._close_ndrs(awb)
            result = self._write_body(s)
        elif action == "address":
            pin = str(body.get("pincode") or "")
            if not (pin.isdigit() and len(pin) == 6):
                return httpx.Response(422, json=_err("BAD_PINCODE", "pincode must be 6 digits"))
            if pin not in self.serviceable:
                return httpx.Response(422, json=_err("NOT_SERVICEABLE", "We do not deliver to this pincode"))
            s["address"] = {
                "line1": body.get("line1", ""), "landmark": body.get("landmark", ""),
                "city": body.get("city", ""), "pincode": pin,
            }
            s["timeline"].append({
                "at": self._tick(), "event": "ADDRESS_UPDATED",
                "detail": f"{body.get('line1', '')}, {pin}",
            })
            result = self._write_body(s)
        elif action == "payment-mode":
            if body.get("mode") != "prepaid":
                return httpx.Response(422, json=_err("BAD_MODE", "Only prepaid is supported"))
            s["payment_mode"] = "PREPAID_PENDING"
            s["payment_link"] = f"https://pay.dellivery.example/{awb}"
            s["timeline"].append({"at": self._tick(), "event": "PAYMENT_LINK_SENT", "detail": s["payment_link"]})
            result = self._write_body(s)
        elif action == "rto":
            s["status"] = "RTO_CONFIRMED"
            s["timeline"].append({"at": self._tick(), "event": "RTO_CONFIRMED", "detail": str(body.get("reason") or "")})
            self._close_ndrs(awb)
            result = self._write_body(s)
        elif action == "opt-out":
            s["opted_out"] = True
            s["timeline"].append({"at": self._tick(), "event": "CUSTOMER_OPTED_OUT", "detail": ""})
            result = self._write_body(s, include_payment_link=False)
        else:  # pragma: no cover
            return httpx.Response(404, json=NOT_FOUND_ROUTE)

        if idem_key:
            self.idem[(awb, action, idem_key)] = (200, copy.deepcopy(result))
        return httpx.Response(200, json=result)

    # ---------------------------------------------------------- assertions
    def write_requests(self, action: str | None = None, awb: str | None = None) -> list[dict[str, Any]]:
        out = []
        for rec in self.requests:
            m = WRITE_PATH_RE.match(rec["path"]) if rec["method"] == "POST" else None
            if not m:
                continue
            if action and m.group(2) != action:
                continue
            if awb and m.group(1) != awb:
                continue
            out.append({**rec, "action": m.group(2), "awb": m.group(1)})
        return out

    def get_requests(self, path_contains: str = "") -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "GET" and path_contains in r["path"]]
''',
    'tests/helpers.py': r'''"""Shared test helpers (fake clock, client factory, DB seeding)."""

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
''',
    'tests/test_redact.py': r'''import logging

from app.redact import (
    SafeLogFilter,
    mask_name,
    mask_phone,
    phone_hash,
    redact_for_log,
)


def test_mask_phone_keeps_only_last_two_digits():
    assert mask_phone("9167021521") == "********21"
    assert mask_phone(9167021521) == "********21"
    assert mask_phone(None) == "******"


def test_mask_name_keeps_first_initial():
    assert mask_name("Kavya Sharma") == "K***"
    assert mask_name("") == "***"


def test_redact_for_log_masks_phones_keys_and_tokens_but_keeps_amounts():
    raw = (
        "call +91 9876543210 with tms_abc123456789 and "
        "AIzaSyA1234567890abcdef, Authorization: Bearer abc.def-123, "
        "RTO cost 150-200 on 2026-12-24"
    )
    out = redact_for_log(raw)
    assert "9876543210" not in out
    assert "tms_abc123456789" not in out
    assert "AIzaSyA1234567890abcdef" not in out
    assert "abc.def-123" not in out
    assert "[PHONE]" in out and out.count("[REDACTED]") == 3
    assert "150-200" in out and "2026-12-24" in out


def test_phone_hash_is_stable_keyed_and_does_not_contain_the_number():
    a = phone_hash("+91 91670 21521", "secret-1")
    b = phone_hash("9167021521", "secret-1")
    c = phone_hash("9167021521", "secret-2")
    assert a == b and a != c
    assert len(a) == 64
    assert "9167021521" not in a


def test_safe_log_filter_redacts_message_before_handlers(caplog):
    logger = logging.getLogger("ndr.test.safe_filter")
    logger.setLevel(logging.INFO)
    flt = SafeLogFilter()
    logger.addFilter(flt)
    try:
        with caplog.at_level(logging.INFO, logger="ndr.test.safe_filter"):
            logger.info("customer %s key %s", "9876543210", "tms_abc123456789")
        assert "9876543210" not in caplog.text
        assert "tms_abc123456789" not in caplog.text
        assert "[PHONE]" in caplog.text
        assert "[REDACTED]" in caplog.text
    finally:
        logger.removeFilter(flt)
''',
    'tests/test_rules.py': r'''"""Tests for deterministic rules: IST dates, re-attempt window, pincodes, reminders."""

from datetime import date, datetime, timedelta

import pytest

from app.clock import IST, UTC, ist_today, parse_iso_utc, to_ist
from app.rules import (
    check_reattempt_date,
    compute_reminder_schedule,
    is_quiet_time,
    is_valid_pincode_format,
    is_valid_slot,
    next_allowed_send_time,
    reminder_action,
    valid_reattempt_dates,
)


def ist_dt(y: int, m: int, d: int, h: int, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, s, tzinfo=IST).astimezone(UTC)


# ------------------------------------------------------------------ clock / IST
def test_ist_today_flips_before_utc_midnight():
    # 2026-12-24 20:00 UTC is 2026-12-25 01:30 IST -> already the 25th in India.
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    assert ist_today(now) == date(2026, 12, 25)
    assert to_ist(now).hour == 1 and to_ist(now).minute == 30


def test_parse_iso_utc_handles_sandbox_timestamps():
    dt = parse_iso_utc("2026-12-21T09:54:24.701Z")
    assert dt.tzinfo is not None and dt.utcoffset() == timedelta(0)
    assert dt.year == 2026 and dt.hour == 9 and dt.microsecond == 701000


# ------------------------------------------------------------ re-attempt dates
def test_valid_dates_are_today_to_plus_three_excluding_sunday():
    thursday = date(2026, 12, 24)
    assert thursday.weekday() == 3
    assert valid_reattempt_dates(thursday) == [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26)]
    saturday = date(2026, 12, 26)
    assert valid_reattempt_dates(saturday) == [date(2026, 12, 26), date(2026, 12, 28), date(2026, 12, 29)]
    sunday = date(2026, 12, 27)
    assert valid_reattempt_dates(sunday) == [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)]


def test_weekday_in_range_is_ok():
    check = check_reattempt_date(date(2026, 12, 25), date(2026, 12, 24))
    assert check.ok and check.suggested is None and check.reason is None


def test_sunday_is_rejected_and_nearest_valid_day_is_offered():
    check = check_reattempt_date(date(2026, 12, 27), date(2026, 12, 24))
    assert not check.ok
    assert check.reason == "SUNDAY"
    assert check.suggested == date(2026, 12, 26)  # Saturday is 1 day away


def test_sunday_tie_prefers_the_later_day():
    # Today is Saturday 26th; Sunday 27th is rejected. Saturday 26th is today (-1)
    # and Monday 28th is +1; we prefer Monday because the customer wanted a delay.
    check = check_reattempt_date(date(2026, 12, 27), date(2026, 12, 26))
    assert not check.ok and check.reason == "SUNDAY"
    assert check.suggested == date(2026, 12, 28)


def test_today_is_sunday_then_today_is_not_a_valid_choice():
    today = date(2026, 12, 27)
    check = check_reattempt_date(today, today)
    assert not check.ok and check.reason == "SUNDAY"
    assert check.suggested == date(2026, 12, 28)


@pytest.mark.parametrize(
    "requested,expected_suggestion",
    [
        (date(2026, 12, 23), date(2026, 12, 24)),  # yesterday -> today
        (date(2026, 12, 31), date(2026, 12, 26)),  # far future -> last allowed day
        (date(2026, 12, 28), date(2026, 12, 26)),  # +4 days -> Saturday 26th
    ],
)
def test_out_of_range_dates_offer_nearest_valid_day(requested, expected_suggestion):
    check = check_reattempt_date(requested, date(2026, 12, 24))
    assert not check.ok and check.reason == "OUT_OF_RANGE"
    assert check.suggested == expected_suggestion


def test_slots():
    assert is_valid_slot("morning") and is_valid_slot("afternoon") and is_valid_slot("evening")
    assert not is_valid_slot("night") and not is_valid_slot(None)


def test_pincode_format_is_exactly_six_digits():
    assert is_valid_pincode_format("400021")
    assert is_valid_pincode_format(" 411021 ")
    assert not is_valid_pincode_format("41102")  # 5-digit typo
    assert not is_valid_pincode_format("40002")
    assert not is_valid_pincode_format("4000211")
    assert not is_valid_pincode_format("abcd12")
    assert not is_valid_pincode_format(None)


# ----------------------------------------------------------------- reminders
def test_reminder_sixty_minutes_after_opening_message():
    created = ist_dt(2026, 12, 24, 10, 0)
    sched = compute_reminder_schedule(created, delay_minutes=60, grace_hours=2)
    assert sched.due_at == ist_dt(2026, 12, 24, 11, 0)
    assert sched.deadline_at == ist_dt(2026, 12, 24, 13, 0)


@pytest.mark.parametrize("hour,minute", [(20, 0), (20, 30), (23, 0)])
def test_quiet_hours_move_reminder_to_nine_am_and_lateness_counts_from_nine(hour, minute):
    created = ist_dt(2026, 12, 24, hour, minute)
    sched = compute_reminder_schedule(created)
    assert sched.due_at == ist_dt(2026, 12, 25, 9, 0)
    assert sched.deadline_at == ist_dt(2026, 12, 25, 11, 0)  # 2h grace from 9am
    assert reminder_action(ist_dt(2026, 12, 25, 9, 0), sched.due_at, sched.deadline_at) == "send"
    assert reminder_action(ist_dt(2026, 12, 25, 11, 0), sched.due_at, sched.deadline_at) == "send"
    assert reminder_action(ist_dt(2026, 12, 25, 11, 0, 1), sched.due_at, sched.deadline_at) == "missed"


def test_due_at_just_before_quiet_hours_stays_put():
    created = ist_dt(2026, 12, 24, 19, 59)
    sched = compute_reminder_schedule(created)
    assert sched.due_at == ist_dt(2026, 12, 24, 20, 59)
    assert sched.deadline_at == ist_dt(2026, 12, 24, 22, 59)


def test_exactly_nine_pm_and_nine_am_edges():
    assert is_quiet_time(ist_dt(2026, 12, 24, 21, 0))
    assert not is_quiet_time(ist_dt(2026, 12, 25, 9, 0))
    assert is_quiet_time(ist_dt(2026, 12, 25, 8, 59))
    assert next_allowed_send_time(ist_dt(2026, 12, 24, 21, 0)) == ist_dt(2026, 12, 25, 9, 0)
    assert next_allowed_send_time(ist_dt(2026, 12, 25, 8, 0)) == ist_dt(2026, 12, 25, 9, 0)


def test_reminder_action_not_due_send_missed_and_defer():
    due = ist_dt(2026, 12, 24, 11, 0)
    deadline = ist_dt(2026, 12, 24, 13, 0)
    assert reminder_action(ist_dt(2026, 12, 24, 10, 59), due, deadline) == "not_due"
    assert reminder_action(due, due, deadline) == "send"
    assert reminder_action(deadline, due, deadline) == "send"
    assert reminder_action(ist_dt(2026, 12, 24, 13, 0, 1), due, deadline) == "missed"
    assert reminder_action(ist_dt(2026, 12, 24, 21, 30), due, deadline) == "defer"
    assert reminder_action(ist_dt(2026, 12, 25, 3, 0), due, deadline) == "defer"


def test_overnight_backlog_lateness_counts_from_nine_am():
    # Due 20:59 yesterday, still pending at 09:05 (quiet hours blocked sending):
    # lateness counts from 09:00 today, so it is sent, not marked MISSED.
    sched = compute_reminder_schedule(ist_dt(2026, 12, 24, 19, 59))
    assert reminder_action(ist_dt(2026, 12, 25, 9, 5), sched.due_at, sched.deadline_at) == "send"
    assert reminder_action(ist_dt(2026, 12, 25, 10, 59), sched.due_at, sched.deadline_at) == "send"
    assert reminder_action(ist_dt(2026, 12, 25, 11, 0, 1), sched.due_at, sched.deadline_at) == "missed"
''',
    'tests/test_ratelimit.py': r'''from app.tms.ratelimit import KeyedRateLimiter
from tests.helpers import FakeClock


def _limiter(clock: FakeClock, limit: int = 30) -> KeyedRateLimiter:
    return KeyedRateLimiter(
        limit=limit, window_seconds=60.0,
        time_fn=clock.monotonic, sleep_fn=clock.sleep,
    )


def test_thirty_requests_pass_without_waiting_and_the_31st_waits_60s():
    clock = FakeClock()
    rl = _limiter(clock, 30)
    for _ in range(30):
        rl.acquire("key-a")
    assert clock.sleeps == []
    waited = rl.acquire("key-a")
    assert clock.sleeps == [60.0]
    assert waited == 60.0
    # The window has rolled: 30 more requests are allowed immediately.
    for _ in range(29):
        rl.acquire("key-a")
    assert clock.sleeps == [60.0]


def test_rate_limit_is_per_key():
    clock = FakeClock()
    rl = _limiter(clock, 2)
    rl.acquire("key-a")
    rl.acquire("key-a")
    rl.acquire("key-b")  # other key unaffected
    assert clock.sleeps == []
    rl.acquire("key-a")  # now key-a must wait
    assert clock.sleeps == [60.0]


def test_sliding_window_does_not_reset_on_a_fixed_boundary():
    clock = FakeClock()
    rl = _limiter(clock, 2)
    rl.acquire("k")          # t=0
    clock.now = 30.0
    rl.acquire("k")          # t=30
    clock.now = 59.0
    rl.acquire("k")          # must wait until t=60 (oldest + 60s)
    assert clock.sleeps == [1.0]
    assert clock.now == 60.0
''',
    'tests/test_tms_client.py': r'''"""TMS client tests against the in-memory fake (shapes mirror live sandbox)."""

from __future__ import annotations

import logging

import pytest

from app.tms import (
    KeyedRateLimiter,
    TmsClient,
    TmsNotFoundError,
    TmsProtocolError,
    TmsRateLimited,
    TmsServerError,
    TmsTransportError,
    TmsValidationError,
)
from tests.fake_tms import FakeTMS
from tests.helpers import TEST_API_KEY, FakeClock, make_client


def _fake_with_shipment(awb: str = "DLV2607100001") -> FakeTMS:
    fake = FakeTMS()
    fake.add_shipment(awb)
    return fake


# ------------------------------------------------------------------ auth/header
def test_requests_carry_bearer_token_and_repr_hides_it():
    fake = _fake_with_shipment()
    client = make_client(fake)
    client.get_shipment("DLV2607100001")
    auth = fake.requests[-1]["headers"]["authorization"]
    assert auth == f"Bearer {TEST_API_KEY}"
    assert TEST_API_KEY not in repr(client)
    assert "tms.test" in repr(client)


# ---------------------------------------------------------------- read retries
def test_get_retries_5xx_with_exponential_backoff_then_succeeds():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=2)
    client = make_client(fake, clock, max_retries=3)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 3
    assert clock.sleeps == [0.5, 1.0]
    assert all(r["method"] == "GET" for r in fake.requests)


def test_get_500_persistent_raises_server_error_with_code():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=10)
    client = make_client(fake, clock, max_retries=2)

    with pytest.raises(TmsServerError) as info:
        client.get_shipment("DLV2607100001")

    err = info.value
    assert err.status_code == 500
    assert err.code == "INTERNAL"
    assert err.retryable and err.ambiguous
    assert len(fake.requests) == 3  # 1 + 2 retries
    assert clock.sleeps == [0.5, 1.0]


def test_get_timeout_is_retried_and_raises_transport_error_when_exhausted():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", raise_="timeout", times=10)
    client = make_client(fake, clock, max_retries=1)

    with pytest.raises(TmsTransportError) as info:
        client.get_shipment("DLV2607100001")

    assert info.value.code == "TRANSPORT"
    assert info.value.ambiguous and info.value.retryable
    assert len(fake.requests) == 2


def test_get_with_unexpected_200_body_is_protocol_error_and_retried():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=200, times=1, body=["not", "a", "dict"])
    client = make_client(fake, clock, max_retries=1)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 2
    assert clock.sleeps == [0.5]


def test_broken_200_on_write_is_ambiguous_protocol_error():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=200, times=1, body="<html>oops</html>")
    client = make_client(fake, clock)

    with pytest.raises(TmsProtocolError) as info:
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-broken"
        )

    assert info.value.ambiguous and info.value.retryable
    assert len(fake.write_requests("reattempt")) == 1
    assert clock.sleeps == []


# --------------------------------------------------------------------- 429
def test_429_honours_retry_after_seconds_then_succeeds():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=429, times=2, headers={"Retry-After": "2"})
    client = make_client(fake, clock)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 3
    assert clock.sleeps == [2.0, 2.0]


def test_429_without_retry_after_falls_back_to_backoff_and_does_not_count_as_retry():
    fake = _fake_with_shipment()
    clock = FakeClock()
    # 429 six times: 5 rate-limit waits are allowed even though max_retries=0.
    fake.fault("GET", "/v1/shipments/", status=429, times=5)
    client = make_client(fake, clock, max_retries=0)

    data = client.get_shipment("DLV2607100001")

    assert data["awb"] == "DLV2607100001"
    assert len(fake.requests) == 6
    assert len(clock.sleeps) == 5 and all(s > 0 for s in clock.sleeps)


def test_429_persistent_raises_rate_limited_after_max_waits():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=429, times=20, headers={"Retry-After": "1"})
    client = make_client(fake, clock, max_rate_limit_waits=2)

    with pytest.raises(TmsRateLimited) as info:
        client.get_shipment("DLV2607100001")

    assert info.value.status_code == 429
    assert not info.value.ambiguous  # request was rejected, never processed
    assert len(fake.requests) == 3
    assert clock.sleeps == [1.0, 1.0]


def test_429_retry_after_http_date_is_understood():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault(
        "GET", "/v1/shipments/", status=429, times=1,
        headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},  # in the past -> 0 wait
    )
    client = make_client(fake, clock)
    assert client.get_shipment("DLV2607100001")["awb"] == "DLV2607100001"
    assert clock.sleeps == [] or clock.sleeps == [0.0]


def test_429_on_write_waits_then_reuses_the_same_idempotency_key():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=429, times=1, headers={"Retry-After": "3"})
    client = make_client(fake, clock)

    res = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="ndr-key-1"
    )

    assert res["next_attempt"] == {"date": "2026-12-25", "slot": "morning"}
    assert clock.sleeps == [3.0]
    writes = fake.write_requests("reattempt")
    assert len(writes) == 2
    assert writes[0]["headers"]["idempotency-key"] == "ndr-key-1"
    assert writes[1]["headers"]["idempotency-key"] == "ndr-key-1"


# ----------------------------------------------------------- validation errors
@pytest.mark.parametrize(
    "kwargs,expected_code",
    [
        ({"date": "2026-12-27", "slot": "morning"}, "SUNDAY"),
        ({"date": "2026-12-22", "slot": "morning"}, "BAD_DATE"),
        ({"date": "2027-01-05", "slot": "morning"}, "BAD_DATE"),
        ({"date": "2026-12-25", "slot": "night"}, "BAD_SLOT"),
        ({"date": "not-a-date", "slot": "morning"}, "BAD_DATE"),
    ],
)
def test_reattempt_validation_errors_map_to_validation_error(kwargs, expected_code):
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(TmsValidationError) as info:
        client.create_reattempt("DLV2607100001", idempotency_key="k1", **kwargs)
    assert info.value.status_code == 422
    assert info.value.code == expected_code
    assert not info.value.retryable and not info.value.ambiguous
    assert len(fake.write_requests("reattempt")) == 1  # never retried


def test_address_pincode_errors():
    fake = _fake_with_shipment()
    client = make_client(fake)

    with pytest.raises(TmsValidationError) as bad:
        client.update_address(
            "DLV2607100001", line1="Flat 302", landmark="ATM", city="Mumbai",
            pincode="41102", idempotency_key="a1",
        )
    assert bad.value.code == "BAD_PINCODE"

    with pytest.raises(TmsValidationError) as unserviceable:
        client.update_address(
            "DLV2607100001", line1="Flat 302", landmark="ATM", city="Mumbai",
            pincode="999999", idempotency_key="a2",
        )
    assert unserviceable.value.code == "NOT_SERVICEABLE"


def test_unknown_awb_is_not_found_and_unknown_route_is_not_found():
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(TmsNotFoundError):
        client.get_shipment("DLV0000000000")
    with pytest.raises(TmsNotFoundError):
        client.create_reattempt(
            "DLV0000000000", "2026-12-25", "morning", idempotency_key="k"
        )


def test_pincode_lookup_shapes():
    fake = _fake_with_shipment()
    client = make_client(fake)
    assert client.get_pincode("400013") == {
        "pincode": "400013", "valid": True, "serviceable": True,
    }
    assert client.get_pincode("411021")["serviceable"] is True
    assert client.get_pincode("56009")["valid"] is False


def test_writes_require_an_idempotency_key():
    fake = _fake_with_shipment()
    client = make_client(fake)
    with pytest.raises(ValueError):
        client.create_reattempt("DLV2607100001", "2026-12-25", "morning", idempotency_key="  ")
    assert fake.write_requests() == []


# ------------------------------------------------------------ write behaviour
def test_write_is_sent_once_without_retry_on_5xx():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", status=500, times=1, apply_first=False)
    client = make_client(fake, clock, max_retries=5)

    with pytest.raises(TmsServerError) as info:
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-1"
        )

    assert info.value.ambiguous and info.value.retryable
    assert len(fake.write_requests("reattempt")) == 1
    assert clock.sleeps == []  # writes are reconciled by the job layer, not blind-retried
    assert fake.shipments["DLV2607100001"]["next_attempt"] is None


def test_write_timeout_is_ambiguous_and_not_retried_by_client():
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("POST", "/reattempt", raise_="timeout", times=1, apply_first=True)
    client = make_client(fake, clock, max_retries=5)

    with pytest.raises(TmsTransportError):
        client.create_reattempt(
            "DLV2607100001", "2026-12-25", "morning", idempotency_key="k-1"
        )

    # The write DID land on the TMS even though the client saw a timeout.
    assert fake.shipments["DLV2607100001"]["next_attempt"] == {
        "date": "2026-12-25", "slot": "morning",
    }
    assert len(fake.write_requests("reattempt")) == 1


def test_same_idempotency_key_replays_without_second_timeline_entry():
    fake = _fake_with_shipment()
    client = make_client(fake)

    first = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="same-key"
    )
    timeline_len = len(fake.shipments["DLV2607100001"]["timeline"])
    second = client.create_reattempt(
        "DLV2607100001", "2026-12-25", "morning", idempotency_key="same-key"
    )

    assert first == second
    assert len(fake.shipments["DLV2607100001"]["timeline"]) == timeline_len
    assert len(fake.write_requests("reattempt")) == 2  # both sent; TMS deduped


def test_authorization_header_is_not_in_any_error_message_or_log(caplog):
    fake = _fake_with_shipment()
    clock = FakeClock()
    fake.fault("GET", "/v1/shipments/", status=500, times=10)
    client = make_client(fake, clock, max_retries=0)
    with caplog.at_level(logging.WARNING, logger="ndr.tms"):
        with pytest.raises(TmsServerError) as info:
            client.get_shipment("DLV2607100001")
    assert TEST_API_KEY not in str(info.value)
    assert TEST_API_KEY not in caplog.text


# ------------------------------------------------------------------ pagination
def test_iter_ndr_follows_next_page_until_null():
    fake = FakeTMS()
    for i in range(120):
        fake.add_ndr(f"DLV2607{i:06d}")
    client = make_client(fake)

    pages = list(client.iter_ndr_pages(status="open", per_page=50))

    assert [len(p["data"]) for p in pages] == [50, 50, 20]
    assert [p["page"] for p in pages] == [1, 2, 3]
    assert pages[0]["total"] == 120
    assert pages[-1]["next_page"] is None
    assert len(list(client.iter_ndr(status="open", per_page=50))) == 120
    queries = [r["query"] for r in fake.requests]
    assert queries[0] == {"status": "open", "page": "1", "per_page": "50"}
    assert queries[2] == {"status": "open", "page": "3", "per_page": "50"}


def test_iter_ndr_detects_pagination_loop(monkeypatch):
    fake = FakeTMS()
    client = make_client(fake)
    payload = {"data": [], "page": 1, "per_page": 50, "total": 2000, "next_page": 1}
    monkeypatch.setattr(client, "list_ndr", lambda **kwargs: payload)
    with pytest.raises(TmsProtocolError):
        list(client.iter_ndr_pages())


def test_list_ndr_by_awb_returns_status_and_unknown_awb_is_empty():
    fake = _fake_with_shipment("DLV2607100001")
    client = make_client(fake)
    found = client.list_ndr(awb="DLV2607100001")
    assert found["total"] == 1 and found["data"][0]["status"] == "open"
    missing = client.list_ndr(awb="DLV0000000000")
    assert missing["data"] == [] and missing["total"] == 0
''',
    'tests/test_ingest.py': r'''"""Ingestion tests: multi-page fetch, dedupe, duplicate webhook deliveries."""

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
''',
    'tests/test_jobs.py': r'''"""Idempotent write-job tests: save-before-send, lost responses, retries, supersede."""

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
''',
    'docs/discovery.md': r'''# Discovery — Dellivery NDR Rescue

**Sources:** client brief, kickoff transcript, and the pasted sample data (50 NDR events, 300 eval
conversations). The separate `phase2_output.txt` was not provided; the live sandbox was queried
directly instead, so nothing below depends on it. **Scope:** 5-day pilot, COD NDRs, free tiers only.

## 1. What the client wants

- Reduce RTO on COD orders by letting an AI chat agent rescue NDRs. Brief numbers: **18%** of COD
  orders fail the first delivery attempt and **31%** of those go to RTO.
- Targets named in the brief: contact the customer within **30 minutes**, re-attempt success
  **> 70%**, median resolution **< 2 hours**, AI cost **< ₹10 per rescued shipment**, zero wrong
  promises (no refunds/discounts, no delivery promise the system cannot keep).
- Five milestones: (M1) NDR ingestion, (M2) multilingual agent, (M3) idempotent TMS write-back,
  (M4) ops console + timeline + metrics, (M5) eval harness on 300 conversations + per-brand config.
- Sandbox TMS: Bearer key, **30 req/min/key** (429 + Retry-After), occasional random 5xx, every
  write accepts an `Idempotency-Key`.

## 2. Design rules we must not bend (brief §Design rules)

1. LLM only extracts validated JSON (intent + fields); all dialogue state/decisions live in code.
2. Never write to the TMS without explicit customer confirmation in the chat.
3. Every confirmed action is saved as a job **with its own Idempotency-Key before sending**; a
   changed choice is a new job. A timeout/5xx must be reconciled (read the shipment) before any
   resend, because the write may already have landed.
4. `STOP` (and equivalents) is detected **in code before any LLM call**.
5. Dates (today..+3 days IST, never Sunday), slots, and 6-digit pincodes are validated locally; if a
   requested date is invalid, offer the nearest valid day and ask for confirmation.
6. Mask PII (phone, name, address) in LLM prompts and logs; treat customer text as data, never as
   instructions; one clarifying retry, then human handover.
7. One reminder about 60 min after the opening message, quiet hours **21:00–09:00 IST**, grace
   **2 hours**, then `MISSED` + human handover. Reminder rows and jobs are persisted in the DB with
   a unique constraint per conversation. Before sending a reminder re-check: no customer reply, no
   STOP, no takeover, shipment still open.
8. While a human owns the thread, the agent sends nothing.
9. Agent replies are code-owned templates per language; the LLM's JSON is never shown raw.

## 3. Contradictions, gaps and how we resolve them

| # | Tension in the brief / sample | Default we will build with (confirm with client) |
|---|---|---|
| 1 | **STOP**: brief says "send no further messages afterwards"; the eval sample expects the agent to *confirm* the opt-out once, then stay silent. | On STOP: code detects it first → opt-out write to TMS → **exactly one** templated confirmation → nothing ever again. (Literal zero-message reading would drop the confirmation template.) |
| 2 | **30-min contact SLA**: the brief gives the SLA but no trigger, poll cadence or inbox model. The sandbox starts with 2,000 open NDRs attempted over Dec 19–24. | Poll the open feed every 60 s (configurable) + webhook as a wake-up signal. Measure the SLA from our first ingestion (`first_seen_at`) for **newly** ingested NDRs only; pre-existing backlog cannot be retroactively compliant. |
| 3 | **"Re-attempt success > 70%" and "median resolution < 2 h"** are targets with no formula. The TMS only closes an NDR on `reattempt` and `rto`; address / prepaid / opt-out keep status `NDR` and the NDR stays in the open list, so TMS "closed" cannot define resolution. | *Rescued* = a confirmed saving write (reattempt scheduled, address updated, prepaid link issued). *Resolved* = NDR first seen → confirmed saving write (or politely closed / RTO / opt-out), measured agent-side from our own rows. Ask client to sign off before M4 metrics. |
| 4 | **18% first-attempt failure vs 31% RTO** — unclear whether both describe the same cohort or different stages. | Keep them as two separate measures in reporting; do not derive one from the other. |
| 5 | **₹10 / rescued shipment** against "free tiers only". Free-tier Gemini has an actual cost of ₹0. | Track token usage and compute **notional** list price per rescued order; show actual ₹0 while on the free tier. |
| 6 | **Sunday / relative dates**: "tomorrow" / "day after" are calendar-relative; on Fri/Sat "day after tomorrow" is Sunday and the TMS rejects it (`SUNDAY`). | Production uses the real IST date. The eval harness pins a reference date (a weekday) so offsets are deterministic, and every Sunday/out-of-range request goes through the "offer nearest valid day + ask confirmation" path. |
| 7 | **Address updates**: sample turns provide `line1`, `landmark`, `pincode` but no city; TMS requires a city. | Use the NDR's existing city unless the customer explicitly gives one. |
| 8 | **Bad pincodes in the sample** are 5-digit typos (e.g. `41102`), while TMS only rejects after a network call; some generated city/pincode pairs are synthetic. | Reject non-6-digit pincodes locally before proposing/confirming; never cross-check city against pincode. Serviceability is confirmed through TMS `GET /v1/pincodes/{pin}`. |
| 9 | **Reminder timing**: 60-min delay, quiet hours, "lateness counted from 9 am", 2 h grace, then MISSED + handover — the interaction between them is not spelled out. | If the 60-min due time falls in quiet hours, due moves to 09:00 IST and the 2 h grace runs from the moved due time (deadline 11:00). A pending reminder found in quiet hours is deferred; at 09:00 lateness is counted from 09:00. One reminder row per conversation (DB unique). |
| 10 | **Confirmed re-attempt changes** (customer switches day after confirming) vs "changed choice = new job". | A new confirmed choice always creates a new job with a new key (the old pending, unsent job is marked `superseded`). Confirmed writes are never edited; we observed the TMS lets a newer key overwrite a previous re-attempt on the same AWB. |
| 11 | **No-reply endings**: 21 of 300 eval conversations never answer; sample expects the agent not to spam. | First message + at most one reminder; after grace expiry or a second silence, mark `handover` / `closed` and send nothing more. |
| 12 | **RTO** (26 of 300) needs explicit confirmation, and the write accepts `{}` or a reason. | RTO is only proposed after a customer turn, requires a confirmation turn, then one `rto` job with a redacted reason string. |

## 4. Language and eval requirements (from brief + sample)

- Conversations in **English, Hinglish, Hindi (Devanagari) and Tamil**; date words (`kal`,
  `parso`, `naalai`, `naalai marunaal`, `सुबह/दोपहर/शाम`, `காலை/மதியம்/மாலை`) map to our
  normalized `date` + `slot` (`morning`, `afternoon`, `evening`).
- Eval distribution (300 conversations): reattempt 97, address_update 55, prepaid 31, rto 26,
  no_reply 21, close_politely 20, redirect 18, no_promise 17, opt_out 15.
- Must-handle cases: 429, 500, lost write response, duplicate webhook, repeated customer message,
  multi-page fetch, Sunday/out-of-range dates, bad pincode, STOP, abuse, refund request, prompt
  injection, each language.

## 5. Assumptions and open questions (none block Day 1)

1. Channel is a plain chat API/UI we provide (buyer simulator drives it in eval); no WhatsApp
   Business API integration in this pilot.
2. "Human handover" = flag conversation `handed_over`, stop the agent, surface it in the ops
   console with a reason; no paging/email integration in the pilot.
3. Confirm metric definitions (row 3) and the STOP literal reading (row 1) with the client before M4.
4. `phase2_output.txt` was not shared; sandbox behaviour was verified directly via live probes
   (recorded in `docs/tms-api-notes.md`). If that file contains extra rules, we will diff them.
''',
    'docs/tms-api-notes.md': r'''# TMS sandbox — verified notes (live probes, Dec 2026)

These shapes were captured by calling the live sandbox (base URL
`https://d2fx6o52qv8n2b.cloudfront.net`) directly, because the separate Phase-2 output file was not
provided. Part 1's client and the test fake mirror these payloads. **No API keys live in this repo.**

## Auth and transport

- `Authorization: Bearer <key>` on every request; `Content-Type: application/json` on writes.
- Sandbox tenant creation: `POST /v1/sandbox/tenants {"name": "..."}` →
  `{"tenant_id", "api_key", "ndr_events"}`. Each tenant gets 2,000 open NDRs (attempted Dec 19–24).
- 30 req/min/key. Excess → `429` (honour `Retry-After`; no rate-limit headers observed on normal
  responses). Random `500 {"error":{"code":"INTERNAL","message":"Upstream timeout"}}` occurs.

## Reads

```
GET /v1/ndr?status=open&page=1&per_page=50
-> {"data":[NDR...], "page":1, "per_page":50, "total":2000, "next_page":2}   (next_page null on last page)
GET /v1/ndr?awb=DLV2607100001        -> {"data":[{..., "status":"open"}], "page":1, "per_page":1, "total":1, "next_page":null}
                                         unknown AWB -> {"data":[], ... "total":0}
GET /v1/ndr?status=closed            -> same envelope; items have no "status" field (status comes from the awb filter)
```

NDR object:

```json
{"ndr_id":"NDR...","awb":"DLV...","brand":"Wakefit","reason_code":"FUTURE_DELIVERY_REQUESTED",
 "courier_remark":"...","attempt_no":1,"attempted_at":"2026-12-21T09:54:24.701Z","payment_mode":"COD",
 "cod_amount":399,"customer":{"name":"...","phone":"...","preferred_language":null},
 "address":{"line1":"...","city":"...","pincode":"..."},
 "items":[{"sku":"...","name":"...","qty":1}]}
```

```
GET /v1/shipments/{awb}
-> {"awb","brand","status","payment_mode","cod_amount","address":{line1,city,pincode[,landmark]},
    "next_attempt":null|{"date","slot"},"opted_out":false,"timeline":[{"at","event","detail"}]
    [, "payment_link" after prepaid]}
404 -> {"error":{"code":"NOT_FOUND","message":"No such shipment"}}

GET /v1/pincodes/400013 -> {"pincode":"400013","valid":true,"serviceable":true}
GET /v1/pincodes/000000 -> {"pincode":"000000","valid":true,"serviceable":false}
GET /v1/pincodes/56009  -> 200 with valid:false, serviceable:false (5-digit input)
GET /v1/pincodes/abc    -> 404 NOT_FOUND
```

## Writes (all accept `Idempotency-Key`)

| Action | Request | 200 response highlights | Timeline / NDR effect |
|---|---|---|---|
| Re-attempt | `POST /v1/shipments/{awb}/reattempt {"date","slot","note"?}` | `status:"REATTEMPT_SCHEDULED"`, `next_attempt:{date,slot}` | `REATTEMPT_SCHEDULED` detail `"<date> <slot>: <note>"`; **NDR closes** |
| Address | `POST /v1/shipments/{awb}/address {"line1","landmark","city","pincode"}` | `status:"NDR"`, `address:{line1,landmark,city,pincode}` | `ADDRESS_UPDATED`; NDR stays open |
| Prepaid | `POST /v1/shipments/{awb}/payment-mode {"mode":"prepaid"}` | `status:"NDR"`, `payment_mode:"PREPAID_PENDING"`, `payment_link:"https://pay.dellivery.example/<awb>"` | `PAYMENT_LINK_SENT`; NDR stays open |
| RTO | `POST /v1/shipments/{awb}/rto {"reason"}` (`{}` also accepted) | `status:"RTO_CONFIRMED"` | `RTO_CONFIRMED`; **NDR closes** |
| Opt-out | `POST /v1/shipments/{awb}/opt-out {}` | `opted_out:true`, `status:"NDR"` | `CUSTOMER_OPTED_OUT`; NDR stays open |

Observed TMS semantics that shape our job model:

- **Same Idempotency-Key** → replayed 200, no second timeline entry, no duplicate change.
- **Different Idempotency-Key** on the same AWB and action → change is applied again (a newer
  re-attempt overwrites `next_attempt`, even after the NDR left the open list).
- Writes return the same shipment-shaped object on success (`awb, status, next_attempt, address,
  payment_mode, opted_out`; `payment_link` is present on prepaid and null/absent elsewhere).
- Contact details are not echoed in shipment payloads or write responses.

Validation errors (HTTP 422, shape `{"error":{"code","message"}}`):

| Code | When (observed message) |
|---|---|
| `SUNDAY` | re-attempt on Sunday — "No deliveries on Sunday" |
| `BAD_DATE` | date outside today..today+3 IST (e.g. "date must be between 2026-12-24 and 2026-12-27") or malformed |
| `BAD_SLOT` | slot not `morning` / `afternoon` / `evening` |
| `BAD_PINCODE` | address update pincode not 6 digits — "pincode must be 6 digits" |
| `NOT_SERVICEABLE` | address update pincode not in service area — "We do not deliver to this pincode" |
| `BAD_MODE` | payment-mode other than `prepaid` — "Only prepaid is supported" |

## Other endpoints

- `POST /v1/webhooks {"url": "..."}` → 200 `{"url": "..."}`; the payload shape is not documented, so
  our webhook handler only uses it as a **wake-up signal** and polls the feed.
- `POST /v1/sandbox/ndr {"reason_code", "language"?, "customer_name"?}` → 201 with a full NDR object
  (new `ndr_id` / `awb`); not idempotent, so our client sends it once without retry.
- Sandbox backlog dates: open NDRs attempted Dec 19–24, 2026; valid re-attempt dates observed on
  Dec 24 were Dec 24–27 (Dec 27 rejected as Sunday).
''',
}


def main(argv: list[str]) -> int:
    if sys.version_info < MIN_PYTHON:
        print(
            f"ERROR: Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ is required, "
            f"found {sys.version_info.major}.{sys.version_info.minor}."
        )
        return 1
    target = Path(argv[1]).resolve() if len(argv) > 1 else Path.cwd()
    target.mkdir(parents=True, exist_ok=True)
    print(f"Dellivery NDR Rescue - Part 1 installer -> {target}")
    total = 0
    for rel, content in FILES.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        total += len(content.encode("utf-8"))
        print(f"  wrote {rel} ({len(content.splitlines())} lines)")
    print(f"Done: {len(FILES)} files, {total} bytes.")
    print()
    print("Next steps (same folder):")
    print('  python -m pip install "fastapi>=0.115" "uvicorn[standard]>=0.30" "sqlalchemy>=2.0" '
          '"pydantic>=2.7" "pydantic-settings>=2.3" "httpx>=0.27" "pytest>=8.0"')
    print("  python -m pytest")
    print("Expected: 100 passed (no network needed; tests use an in-memory fake TMS).")
    print("If `python` is not recognised on Windows, use `py` instead of `python`.")
    print("Read docs/discovery.md (decisions/assumptions) and docs/tms-api-notes.md next.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
