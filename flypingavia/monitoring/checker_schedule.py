"""Wall-clock scheduling for the standard half-hour price checker."""
from datetime import datetime, timedelta, timezone

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger


def build_checker_trigger(interval_seconds: int):
    """Align the standard production interval to UTC :00 and :30."""
    if interval_seconds == 1800:
        return CronTrigger(minute="0,30", second=0, timezone=timezone.utc)
    return IntervalTrigger(seconds=interval_seconds)


def next_half_hour(now: datetime) -> datetime:
    """Return the next strictly future half-hour boundary."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    boundary = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
    return boundary + timedelta(minutes=30)
