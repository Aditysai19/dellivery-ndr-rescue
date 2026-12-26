"""SQLAlchemy models for the NDR rescue orchestrator.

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
                     close_politely | redirect | handover
    """

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ndr_id: Mapped[str] = mapped_column(ForeignKey("ndr_events.ndr_id"), unique=True, index=True)
    awb: Mapped[str] = mapped_column(String(64), index=True)
    brand: Mapped[str] = mapped_column(String(120), default="default")
    reason_code: Mapped[str] = mapped_column(String(64))
    language: Mapped[str] = mapped_column(String(16), default="en")
    # Only set by eval conversations, which bring their own TMS tenant key.
    # Never logged, never rendered; production conversations use the env key.
    tms_api_key: Mapped[Optional[str]] = mapped_column(Text)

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
