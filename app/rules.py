"""Deterministic business rules (no LLM here).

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
