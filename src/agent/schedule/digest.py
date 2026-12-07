"""Welcome-back digest (P5.2, project plan 7.4): the offline window, market and macro moves,
positions, watchlist events, newsletters received and items needing the owner. Built from the
database only (no LLM call), so it is cheap, deterministic and always available.

Daily granularity; more than ``WEEKLY_AFTER`` trading days away summarises by week.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict

import psycopg

from agent.clock import ET
from agent.schedule import calendar as cal

WEEKLY_AFTER = 10
BENCHMARKS = ("SPY", "QQQ", "IWM", "TLT", "GLD")
MACRO = ("T10Y2Y", "FEDFUNDS", "BAMLH0A0HYM2", "ICSA")


def _closes(conn, ticker: str, days: list[dt.date], now: dt.datetime) -> dict[dt.date, float]:
    return {
        d: float(c)
        for d, c in conn.execute(
            "SELECT date, close FROM core.prices_daily WHERE ticker = %s AND date = ANY(%s)"
            " AND available_at <= %s",
            (ticker, days, now),
        )
    }


def _close_before(conn, ticker: str, day: dt.date, now: dt.datetime) -> float | None:
    row = conn.execute(
        "SELECT close FROM core.prices_daily WHERE ticker = %s AND date < %s AND available_at <= %s"
        " ORDER BY date DESC LIMIT 1",
        (ticker, day, now),
    ).fetchone()
    return float(row[0]) if row else None


def _market(conn, days: list[dt.date], now: dt.datetime) -> list[str]:
    weekly = len(days) > WEEKLY_AFTER
    buckets: dict[str, list[dt.date]] = defaultdict(list)
    for d in days:
        key = f"week of {d - dt.timedelta(days=d.weekday())}" if weekly else str(d)
        buckets[key].append(d)
    lines = []
    for t in BENCHMARKS:
        closes = _closes(conn, t, days, now)
        if not closes:
            continue
        prev = _close_before(conn, t, days[0], now)
        parts = []
        for label, ds in buckets.items():
            last = [closes[d] for d in ds if d in closes]
            if not last:
                continue
            if prev:
                parts.append(f"{label} {last[-1] / prev - 1:+.1%}")
            prev = last[-1]
        if parts:
            lines.append(f"- {t}: " + ", ".join(parts))
    return lines


def _macro(conn, start: dt.datetime, now: dt.datetime) -> list[str]:
    lines = []
    for s in MACRO:
        rows = conn.execute(
            """SELECT DISTINCT ON (k) k, value FROM (
                 SELECT 'before' AS k, value, obs_date, available_at FROM core.macro_obs
                  WHERE series_id = %s AND available_at <= %s
                 UNION ALL
                 SELECT 'now', value, obs_date, available_at FROM core.macro_obs
                  WHERE series_id = %s AND available_at <= %s) x
               ORDER BY k, obs_date DESC, available_at DESC""",
            (s, start, s, now),
        ).fetchall()
        vals = dict(rows)
        if vals.get("now") is not None and vals.get("before") != vals.get("now"):
            before = "n/a" if vals.get("before") is None else f"{float(vals['before']):g}"
            lines.append(f"- {s}: {before} -> {float(vals['now']):g}")
    return lines


def _positions(conn, now: dt.datetime) -> list[str]:
    rows = conn.execute(
        """SELECT ticker, market_value FROM core.broker_positions
           WHERE as_of = (SELECT max(as_of) FROM core.broker_positions WHERE available_at <= %s)
           ORDER BY market_value DESC NULLS LAST""",
        (now,),
    ).fetchall()
    total = sum(float(v or 0) for _, v in rows)
    if not rows or total <= 0:
        return []
    return ["- " + ", ".join(f"{t} {float(v or 0) / total:.0%}" for t, v in rows[:10])]


def _events(conn, start: dt.datetime, now: dt.datetime) -> list[str]:
    rows = conn.execute(
        """SELECT event_date, ticker, event_type FROM core.events
           WHERE available_at > %s AND available_at <= %s ORDER BY event_date, ticker LIMIT 15""",
        (start, now),
    ).fetchall()
    ins = conn.execute(
        """SELECT ticker, count(*) FROM agent.signals WHERE signal_type = 'insider'
           AND available_at > %s AND available_at <= %s GROUP BY 1 ORDER BY 2 DESC LIMIT 5""",
        (start, now),
    ).fetchall()
    out = [f"- {d} {t or ''} {e}".replace("  ", " ") for d, t, e in rows]
    out += [f"- insider activity: {t} ({n} filing signal(s))" for t, n in ins]
    return out


def _newsletters(conn, start: dt.datetime, now: dt.datetime) -> list[str]:
    rows = conn.execute(
        """SELECT coalesce(title, '(untitled)') FROM text.documents WHERE source = 'gmail'
           AND available_at > %s AND available_at <= %s ORDER BY available_at""",
        (start, now),
    ).fetchall()
    if not rows:
        return []
    titles = "; ".join(t[:60] for (t,) in rows[:5])
    more = f" (+{len(rows) - 5} more)" if len(rows) > 5 else ""
    return [f"- {len(rows)} received: {titles}{more}"]


def _needs_owner(conn) -> list[str]:
    mem = conn.execute(
        "SELECT count(*) FROM agent.memory_items WHERE status = 'proposed'"
    ).fetchone()[0]
    props = conn.execute(
        "SELECT count(*) FROM agent.change_proposals WHERE status = 'proposed'"
    ).fetchone()[0]
    try:
        with conn.transaction():
            watch = conn.execute(
                "SELECT count(*) FROM agent.watchlist_changes WHERE status = 'proposed'"
            ).fetchone()[0]
    except psycopg.Error:  # a login without access to the watchlist table
        watch = 0
    out = []
    if mem:
        out.append(f"- {mem} memory proposal(s) waiting for ✅ or ❌")
    if watch:
        out.append(f"- {watch} watchlist change(s) waiting for ✅ or ❌")
    if props:
        out.append(f"- {props} change proposal(s) in #proposals")
    return out


def build(
    conn: psycopg.Connection,
    since: dt.datetime,
    now: dt.datetime,
    owner_items: psycopg.Connection | None = None,
) -> str:
    """``conn`` reads market data (agent_reader); ``owner_items`` (evaluator in production)
    counts memory and change proposals waiting for the owner. Defaults to ``conn``."""
    start_day, end_day = since.astimezone(ET).date(), now.astimezone(ET).date()
    days = cal.trading_days(start_day, end_day)
    missed_reports = [d for d in days if d < end_day or now.astimezone(ET).hour >= 12]
    head = (
        f"**Welcome back.** Offline {since.astimezone(ET):%a, %Y-%m-%d %H:%M} to "
        f"{now.astimezone(ET):%a, %Y-%m-%d %H:%M} ET; {len(missed_reports)} daily report(s) "
        "were not posted (missed reports are folded into this digest, never reconstructed)."
    )
    sections = [
        ("Market" + (" (by week)" if len(days) > WEEKLY_AFTER else ""), _market(conn, days, now)),
        ("Macro", _macro(conn, since, now)),
        ("Positions", _positions(conn, now)),
        ("Watchlist events", _events(conn, since, now)),
        ("Newsletters", _newsletters(conn, since, now)),
        ("Needs you", _needs_owner(owner_items or conn)),
    ]
    body = [head]
    for title, lines in sections:
        body.append(f"**{title}**\n" + ("\n".join(lines) if lines else "- nothing new"))
    return "\n\n".join(body)
