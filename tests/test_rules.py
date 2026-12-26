"""Tests for deterministic rules: IST dates, re-attempt window, pincodes, reminders."""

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
