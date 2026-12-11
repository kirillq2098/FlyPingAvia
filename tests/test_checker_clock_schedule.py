from datetime import datetime, timezone

import pytest
from apscheduler.triggers.interval import IntervalTrigger

from flypingavia.monitoring.checker_schedule import build_checker_trigger, next_half_hour


@pytest.mark.parametrize(
    ("hour", "minute", "expected_hour", "expected_minute"),
    [(10, 14, 10, 30), (10, 31, 11, 0), (23, 59, 0, 0)],
)
def test_restart_does_not_shift_schedule(hour, minute, expected_hour, expected_minute):
    now = datetime(2026, 12, 11, hour, minute, 16, tzinfo=timezone.utc)
    trigger = build_checker_trigger(1800)
    upcoming = trigger.get_next_fire_time(None, now)
    assert upcoming == next_half_hour(now)
    assert (upcoming.hour, upcoming.minute, upcoming.second) == (
        expected_hour, expected_minute, 0
    )
    if hour == 23:
        assert upcoming.day == 12


def test_exact_boundary_and_next_planned_boundary():
    now = datetime(2026, 12, 11, 10, 30, tzinfo=timezone.utc)
    trigger = build_checker_trigger(1800)
    assert trigger.get_next_fire_time(None, now) == now
    assert next_half_hour(now).hour == 11
    assert next_half_hour(now).minute == 0


def test_custom_interval_is_preserved():
    assert isinstance(build_checker_trigger(60), IntervalTrigger)
