"""When facts become knowable (point-in-time rules shared by sources).

The rules are deliberately conservative: a fact is never visible earlier than it could have
been known, at the cost of sometimes appearing a few hours later than it really was.
"""

from __future__ import annotations

import datetime as dt

from agent.clock import ET, at_et

EOD_HOUR = 18  # end-of-day facts (prices, FRED vintages) are visible from 18:00 ET


def end_of_day(day: dt.date) -> dt.datetime:
    """Daily bars and data vintages dated ``day`` are knowable from 18:00 ET that day."""
    return at_et(day, EOD_HOUR)


def parse_date(text: str) -> dt.date:
    """'2026-11-20' or '2026-11-20T00:00:00.000Z' -> date."""
    return dt.date.fromisoformat(text[:10])


def from_unix(ts: int | float) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).astimezone(ET)
