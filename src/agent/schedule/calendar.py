"""NYSE (XNYS) trading calendar and the owner's contribution calendar.

Contribution rules (project plan Section 1):
* Expected dates are the 15th and the last day of each month; when that is not a trading day
  the expected date is the **previous** trading day.
* Candidates stay valid for a **7-trading-day window**, counting the expected date itself as
  day 1, so the window ends 6 trading days after the expected date.
* ``buy-candidates`` runs at 7:30 PM ET on the trading day before the expected date.
"""

from __future__ import annotations

import calendar as _pycal
import datetime as dt
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

from agent.clock import ET

WINDOW_TRADING_DAYS = 7
_CAL_START = "2000-01-03"
_CAL_END = "2035-12-31"


@lru_cache(maxsize=1)
def _cal() -> xcals.ExchangeCalendar:
    return xcals.get_calendar("XNYS", start=_CAL_START, end=_CAL_END)


def _ts(day: dt.date) -> pd.Timestamp:
    return pd.Timestamp(day)


def is_trading_day(day: dt.date) -> bool:
    return bool(_cal().is_session(_ts(day)))


def trading_days(start: dt.date, end: dt.date) -> list[dt.date]:
    """Trading days in ``[start, end]`` inclusive."""
    if end < start:
        return []
    return [s.date() for s in _cal().sessions_in_range(_ts(start), _ts(end))]


def previous_trading_day(day: dt.date) -> dt.date:
    """The last trading day strictly before ``day``."""
    return _cal().date_to_session(_ts(day - dt.timedelta(days=1)), direction="previous").date()


def next_trading_day(day: dt.date) -> dt.date:
    """The first trading day strictly after ``day``."""
    return _cal().date_to_session(_ts(day + dt.timedelta(days=1)), direction="next").date()


def on_or_before(day: dt.date) -> dt.date:
    """``day`` if it is a trading day, otherwise the previous trading day."""
    return _cal().date_to_session(_ts(day), direction="previous").date()


def add_trading_days(day: dt.date, n: int) -> dt.date:
    """The trading day ``n`` sessions after trading day ``day`` (``n`` may be 0)."""
    if not is_trading_day(day):
        raise ValueError(f"{day} is not a trading day")
    if n < 0:
        raise ValueError("n must be >= 0")
    return _cal().session_offset(_ts(day), n).date()


def market_open(day: dt.date) -> dt.datetime:
    return _cal().session_open(_ts(day)).to_pydatetime().astimezone(ET)


def market_close(day: dt.date) -> dt.datetime:
    return _cal().session_close(_ts(day)).to_pydatetime().astimezone(ET)


def is_early_close(day: dt.date) -> bool:
    return is_trading_day(day) and market_close(day).hour < 16


def expected_contribution_dates(year: int, month: int) -> list[dt.date]:
    """The two expected contribution dates of a month (15th and month end, shifted back)."""
    last = _pycal.monthrange(year, month)[1]
    return [
        on_or_before(dt.date(year, month, 15)),
        on_or_before(dt.date(year, month, last)),
    ]


def contribution_dates_between(start: dt.date, end: dt.date) -> list[dt.date]:
    """All expected contribution dates within ``[start, end]``."""
    out: list[dt.date] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.extend(d for d in expected_contribution_dates(y, m) if start <= d <= end)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def contribution_window_end(expected: dt.date) -> dt.date:
    """Last trading day of the 7-trading-day window that starts on ``expected``."""
    return add_trading_days(expected, WINDOW_TRADING_DAYS - 1)


def buy_candidates_day(expected: dt.date) -> dt.date:
    """``buy-candidates`` runs the evening of the trading day before the expected date."""
    return previous_trading_day(expected)


def buy_target(day: dt.date) -> dt.date:
    """The contribution a buy-candidates run on ``day`` is for: the window open on ``day``,
    otherwise the next expected date on or after it."""
    for expected in contribution_dates_between(day - dt.timedelta(days=20), day):
        if expected <= day <= contribution_window_end(expected):
            return expected
    return contribution_dates_between(day, day + dt.timedelta(days=40))[0]
