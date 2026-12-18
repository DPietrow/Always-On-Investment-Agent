"""P7.1: outcome checkpoints at 1, 3, 6, 12 and 24 months (project plan 11.5).

For every recommendation (LLM picks, watch items and the rules-only control arm) and every
shadow candidate: total return (dividends and splits included) from the last close before the
post to the last close on or before the checkpoint date, vs SPY and vs the pick's sector ETF.
A checkpoint is written once, when its date has a close available; point-in-time throughout.
"""

from __future__ import annotations

import calendar
import datetime as dt
from collections import Counter

import psycopg

from agent.generate.screen import _prices, daily_returns

HORIZONS = {"1m": 1, "3m": 3, "6m": 6, "12m": 12, "24m": 24}
PRIMARY = "SPY"


def add_months(day: dt.date, months: int) -> dt.date:
    y, m = divmod(day.month - 1 + months, 12)
    y, m = day.year + y, m + 1
    return dt.date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def total_return(conn, ticker: str, start: dt.date, end: dt.date, now: dt.datetime) -> float | None:
    """Compounded daily total return over closes after ``start`` up to ``end`` (inclusive);
    None unless a close exists on ``start`` and one on/before ``end`` past ``start``."""
    rows = [r for r in _prices(conn, ticker, now, start) if r[0] <= end]
    if len(rows) < 2 or rows[0][0] != start:
        return None
    growth = 1.0
    for _, r in daily_returns(rows):
        growth *= 1 + r
    return growth - 1


def _base_date(conn, ticker: str, posted: dt.datetime) -> dt.date | None:
    row = conn.execute(
        "SELECT max(date) FROM core.prices_daily WHERE ticker = %s AND available_at <= %s",
        (ticker, posted),
    ).fetchone()
    return row[0]


def _last_close_on_or_before(conn, ticker: str, day: dt.date, now: dt.datetime) -> dt.date | None:
    row = conn.execute(
        "SELECT max(date) FROM core.prices_daily WHERE ticker = %s AND date <= %s"
        " AND available_at <= %s",
        (ticker, day, now),
    ).fetchone()
    return row[0]


def _checkpoints(conn, ticker: str, posted: dt.datetime, now: dt.datetime, done: set):
    """Yield (horizon, benchmark, ticker_ret, bench_ret) for checkpoints now measurable."""
    base = _base_date(conn, ticker, posted)
    if base is None:
        return
    profile = conn.execute(
        "SELECT sector_etf FROM core.company_profile WHERE ticker = %s", (ticker,)
    ).fetchone()
    benches = [PRIMARY] + ([profile[0]] if profile and profile[0] else [])
    for h, months in HORIZONS.items():
        target = add_months(posted.date(), months)
        if target > now.date():
            break
        end = _last_close_on_or_before(conn, ticker, target, now)
        if end is None or end <= base:
            continue
        tr = total_return(conn, ticker, base, end, now)
        for b in benches:
            if (h, b) in done:
                continue
            br = total_return(conn, b, base, end, now)
            if tr is None or br is None:
                continue
            yield h, b, tr, br


def excess_at(
    conn, ticker: str, posted: dt.datetime, now: dt.datetime, horizon: str, benchmark: str = PRIMARY
) -> float | None:
    """Excess return at one checkpoint, measured as in ``_checkpoints``; None if not resolved."""
    target = add_months(posted.date(), HORIZONS[horizon])
    base = _base_date(conn, ticker, posted)
    if base is None or target > now.date():
        return None
    end = _last_close_on_or_before(conn, ticker, target, now)
    if end is None or end <= base:
        return None
    tr, br = (total_return(conn, t, base, end, now) for t in (ticker, benchmark))
    return None if tr is None or br is None else tr - br


def measure_all(conn: psycopg.Connection, now: dt.datetime) -> Counter:
    out: Counter = Counter()
    recs = conn.execute(
        "SELECT rec_id, ticker, posted_at FROM agent.recommendations WHERE posted_at <= %s", (now,)
    ).fetchall()
    for rec_id, ticker, posted in recs:
        done = set(
            conn.execute(
                "SELECT horizon, benchmark FROM agent.outcomes WHERE rec_id = %s", (rec_id,)
            ).fetchall()
        )
        for h, b, tr, br in _checkpoints(conn, ticker, posted, now, done):
            conn.execute(
                "INSERT INTO agent.outcomes (rec_id, horizon, benchmark, ticker_return,"
                " benchmark_return, excess, measured_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT DO NOTHING",
                (rec_id, h, b, tr, br, tr - br, now),
            )
            out["recommendation"] += 1
    shadows = conn.execute(
        """SELECT s.run_id, s.ticker, r.created_at FROM agent.shadow_candidates s
           JOIN agent.runs r USING (run_id) WHERE r.created_at <= %s""",
        (now,),
    ).fetchall()
    for run_id, ticker, posted in shadows:
        done = set(
            conn.execute(
                "SELECT horizon, benchmark FROM agent.shadow_outcomes"
                " WHERE run_id = %s AND ticker = %s",
                (run_id, ticker),
            ).fetchall()
        )
        for h, b, tr, br in _checkpoints(conn, ticker, posted, now, done):
            conn.execute(
                "INSERT INTO agent.shadow_outcomes (run_id, ticker, horizon, benchmark,"
                " ticker_return, benchmark_return, excess, measured_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (run_id, ticker, h, b, tr, br, tr - br, now),
            )
            out["shadow"] += 1
    conn.commit()
    return out
