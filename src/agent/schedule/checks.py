"""/away periods and the 9:15 missing-report check (P5.3)."""

from __future__ import annotations

import datetime as dt
import re

import psycopg

from agent.clock import at_et
from agent.schedule import calendar as cal
from agent.schedule.diagnose import Probes, diagnose

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
AWAY = re.compile(r"^\s*/away\s+(?:until\s+)?(.+?)\s*$", re.I)


def parse_away(text: str, now: dt.datetime) -> dt.datetime | None:
    """'/away until Monday' or '/away 2026-03-20' -> end of that day (ET), or None."""
    m = AWAY.match(text or "")
    if not m:
        return None
    arg = m[1].strip().lower().rstrip(".")
    day: dt.date | None = None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg):
        day = dt.date.fromisoformat(arg)
    elif arg in WEEKDAYS:
        delta = (WEEKDAYS.index(arg) - now.weekday()) % 7 or 7
        day = now.date() + dt.timedelta(days=delta)
    elif arg == "tomorrow":
        day = now.date() + dt.timedelta(days=1)
    if day is None or day < now.date():
        return None
    # Away *until* that day: back on that morning, so alerts resume from its start.
    return at_et(day, 0)


def record_away(conn: psycopg.Connection, start: dt.datetime, end: dt.datetime, note: str) -> None:
    conn.execute(
        "INSERT INTO agent.away_periods (start_at, end_at, note) VALUES (%s, %s, %s)",
        (start, end, note[:200]),
    )


def is_away(conn: psycopg.Connection, when: dt.datetime) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM agent.away_periods WHERE start_at <= %s AND end_at > %s LIMIT 1",
            (when, when),
        ).fetchone()
        is not None
    )


def report_posted(conn: psycopg.Connection, day: dt.date) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM agent.job_runs WHERE job_name = 'report' AND status = 'success'"
            " AND started_at >= %s AND started_at < %s LIMIT 1",
            (at_et(day, 0), at_et(day + dt.timedelta(days=1), 0)),
        ).fetchone()
        is not None
    )


def missing_report_alert(
    conn: psycopg.Connection, now: dt.datetime, probes: Probes | None = None
) -> str | None:
    """The 9:15 check: an alert text for #log, or None (posted / not a trading day / away).
    The alert names the cause (failed jobs and their errors, Ollama, a PC restart)."""
    day = now.date()
    if not cal.is_trading_day(day) or is_away(conn, now) or report_posted(conn, day):
        return None
    lines = diagnose(conn, day, now, probes or Probes())
    return "\n".join([f"⚠️ No daily report for {day} by {now:%H:%M} ET.", *lines])
