"""When a repeated History task is due, and how long to sleep until the next pass."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def due_after(interval_seconds: int) -> timedelta:
    """The age at which a task with this interval is due.

    A second less than the interval (a tenth of a very short one): two stamps
    one interval apart can differ by a rounded microsecond or a small clock
    correction, and a task that misses its pass waits for the whole next one (#2044).
    """

    interval = max(1, int(interval_seconds))
    return timedelta(seconds=interval - min(1.0, interval / 10))


def interval_due(last_run_at: str | None, interval_seconds: int, now: datetime) -> bool:
    if not last_run_at:
        return True
    try:
        previous = datetime.fromisoformat(last_run_at)
    except ValueError:
        return True
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc) - previous.astimezone(timezone.utc) >= due_after(interval_seconds)


def seconds_until_next_pass(elapsed: float, target_interval: float) -> tuple[float, float]:
    """The wait for the next tick, and by how much the pass overran its interval.

    A pass that overran skips the ticks it covered instead of catching up.
    """

    overrun = max(0.0, elapsed - target_interval)
    if overrun <= 0:
        return max(0.0, target_interval - elapsed), 0.0
    remainder = elapsed % target_interval
    return (target_interval if remainder < 1e-9 else target_interval - remainder), overrun
