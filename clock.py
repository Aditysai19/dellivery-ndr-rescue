"""IST-aware clock helpers.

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
