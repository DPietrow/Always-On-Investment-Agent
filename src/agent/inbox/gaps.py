"""Gap checks against the trading calendar (P1.12, weekly data-quality check).

* Prices: every NYSE trading day in the window has a bar for every ticker (from the ticker's
  first stored bar, so recent listings don't show false gaps).
* FRED daily series: every trading day except bond-market-only holidays (Columbus Day and
  Veterans Day, when SIFMA closes the bond market while the NYSE trades).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable

import psycopg

from agent.schedule import calendar as cal

DAILY_FRED = ("T10Y2Y", "BAMLH0A0HYM2")


def bond_only_holidays(year: int) -> set[dt.date]:
    oct1 = dt.date(year, 10, 1)
    columbus = oct1 + dt.timedelta(days=(7 - oct1.weekday()) % 7 + 7)  # 2nd Monday of October
    veterans = dt.date(year, 11, 11)
    if veterans.weekday() == 5:
        veterans -= dt.timedelta(days=1)
    elif veterans.weekday() == 6:
        veterans += dt.timedelta(days=1)
    return {columbus, veterans}


def price_gaps(
    conn: psycopg.Connection, tickers: Iterable[str], start: dt.date, end: dt.date
) -> dict[str, list[dt.date]]:
    out: dict[str, list[dt.date]] = {}
    days = cal.trading_days(start, end)
    for t in tickers:
        have = {
            r[0]
            for r in conn.execute(
                "SELECT date FROM core.prices_daily WHERE ticker = %s AND date BETWEEN %s AND %s",
                (t, start, end),
            )
        }
        listed = conn.execute(
            "SELECT first_date FROM core.listings WHERE ticker = %s", (t,)
        ).fetchone()
        if not have:
            if listed and listed[0] > end:
                continue  # not trading yet during this window: nothing can be missing
            # a known listing inside the window counts gaps from that date; otherwise all
            start_from = listed[0] if listed else start
            missing_all = [d for d in days if d >= start_from]
            if missing_all:
                out[t] = missing_all
            continue
        first = min(have)
        missing = [d for d in days if d >= first and d not in have]
        if missing:
            out[t] = missing
    return out


def fred_gaps(
    conn: psycopg.Connection, start: dt.date, end: dt.date, series: Iterable[str] = DAILY_FRED
) -> dict[str, list[dt.date]]:
    out: dict[str, list[dt.date]] = {}
    bond_closed = set().union(*(bond_only_holidays(y) for y in range(start.year, end.year + 1)))
    # FRED publishes a daily value with a one-day lag: allow the last trading day to be absent.
    days = [d for d in cal.trading_days(start, end) if d not in bond_closed][:-1]
    for s in series:
        have = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT obs_date FROM core.macro_obs WHERE series_id = %s"
                " AND obs_date BETWEEN %s AND %s",
                (s, start, end),
            )
        }
        missing = [d for d in days if d not in have]
        if missing:
            out[s] = missing
    return out


def rows_without_available_at(conn: psycopg.Connection) -> int:
    """Belt and braces: NOT NULL constraints already enforce this; the exit check queries it."""
    tables = (
        "raw.documents",
        "core.prices_daily",
        "core.fundamentals",
        "core.macro_obs",
        "core.insider_txns",
        "core.estimates_snap",
        "core.events",
        "text.documents",
    )
    return sum(
        conn.execute(
            f"SELECT count(*) FROM {t} WHERE available_at IS NULL"  # noqa: S608
        ).fetchone()[0]
        for t in tables
    )
