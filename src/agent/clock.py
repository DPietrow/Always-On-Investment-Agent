"""The only place that reads the system time.

Every component asks a :class:`Clock` for "now". Live runs use :class:`SystemClock`;
tests and simulations use :class:`SimClock`, which is set and advanced explicitly so that
point-in-time queries see exactly what a live run would have seen (project plan 16.1).
A test (``tests/test_no_direct_time.py``) fails the build if any other module under
``src/`` reads the system time directly.
"""

from __future__ import annotations

import datetime as _dt
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = _dt.UTC


@runtime_checkable
class Clock(Protocol):
    def now(self) -> _dt.datetime:
        """Current time as a timezone-aware datetime in US/Eastern."""
        ...

    def today(self) -> _dt.date:
        """Current calendar date in US/Eastern."""
        ...

    def sleep(self, seconds: float) -> None:
        """Wait (real clock) or advance time (simulated clock)."""
        ...


class SystemClock:
    """Real wall-clock time."""

    def now(self) -> _dt.datetime:
        return _dt.datetime.now(tz=ET)

    def today(self) -> _dt.date:
        return self.now().date()

    def sleep(self, seconds: float) -> None:
        import time

        if seconds > 0:
            time.sleep(seconds)


class SimClock:
    """A settable, advanceable clock for tests and simulations. Never moves backwards."""

    def __init__(self, start: _dt.datetime) -> None:
        self._now = _require_aware(start).astimezone(ET)

    def now(self) -> _dt.datetime:
        return self._now

    def today(self) -> _dt.date:
        return self._now.date()

    def set(self, when: _dt.datetime) -> None:
        """Move to ``when``. Moving backwards is an error (it would allow lookahead bugs)."""
        when = _require_aware(when).astimezone(ET)
        if when < self._now:
            raise ValueError(f"SimClock cannot move backwards: {when} < {self._now}")
        self._now = when

    def advance(self, delta: _dt.timedelta) -> _dt.datetime:
        if delta < _dt.timedelta(0):
            raise ValueError("SimClock.advance needs a non-negative delta")
        self._now = self._now + delta
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.advance(_dt.timedelta(seconds=seconds))


def _require_aware(when: _dt.datetime) -> _dt.datetime:
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("naive datetimes are not allowed; attach a timezone")
    return when


def at_et(day: _dt.date, hour: int, minute: int = 0) -> _dt.datetime:
    """``day`` at ``hour:minute`` US/Eastern (DST-aware)."""
    return _dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET)


def stopwatch() -> float:
    """Monotonic seconds for measuring how long something takes (never a point in time, so it
    has no effect on point-in-time data; chat progress messages use it)."""
    import time

    return time.monotonic()
