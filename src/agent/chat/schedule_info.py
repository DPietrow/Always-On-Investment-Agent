"""What the chat knows about the schedule (owner report 2026-12-12: asked about the buy
candidates due December 14th, the chat said none were coming because it only knew the
contribution date from old reports).

Computed from the job table and the contribution calendar on every turn, never from the model's
memory: now (ET), the next daily report, the open or next contribution window and its scheduled
buy-candidates run, with whether that run has posted.
"""

from __future__ import annotations

import datetime as dt

import psycopg

from agent.clock import ET
from agent.schedule import calendar as cal
from agent.schedule.jobs import JOBS


def _job(name: str):
    return next(j for j in JOBS if j.name == name)


def _day(d: dt.date) -> str:
    return f"{d.isoformat()} ({d:%A})"


def _time(hour: int, minute: int) -> str:
    return dt.time(hour, minute).strftime("%I:%M %p").lstrip("0")


def next_report_day(now: dt.datetime) -> dt.date:
    report = _job("report")
    today = now.astimezone(ET).date()
    if cal.is_trading_day(today) and (now.astimezone(ET).hour, now.astimezone(ET).minute) < (
        report.hour,
        report.minute,
    ):
        return today
    return cal.next_trading_day(today)


def _buy_line(conn: psycopg.Connection, expected: dt.date, now: dt.datetime) -> str:
    job = _job("buy-candidates")
    day = cal.buy_candidates_day(expected)
    row = conn.execute(
        "SELECT run_id FROM agent.runs WHERE job_name = 'buy-candidates' AND run_date = %s"
        " AND mode = 'live' ORDER BY run_id DESC LIMIT 1",
        (day,),
    ).fetchone()
    when = f"{_day(day)} at {_time(job.hour, job.minute)} ET, posted in the daily-report channel"
    if row:
        return f"its scheduled buy-candidates analysis ran {when} (run {row[0]})"
    due = dt.datetime.combine(day, dt.time(job.hour, job.minute), ET)
    state = "not posted yet" if now >= due else "coming"
    return f"its scheduled buy-candidates analysis is {when} ({state})"


def schedule_context(conn: psycopg.Connection, now: dt.datetime) -> str:
    """A short block for the chat model, rebuilt on every message."""
    local = now.astimezone(ET)
    today = local.date()
    report = _job("report")
    lines = [
        f"Now: {_day(today)} {local:%H:%M} ET.",
        f"Daily report: {_time(report.hour, report.minute)} ET on trading days; next on "
        f"{_day(next_report_day(now))}.",
    ]
    nxt = cal.contribution_dates_between(today, today + dt.timedelta(days=40))[0]
    open_for = cal.buy_target(today)
    if open_for <= today:  # a window is open now
        lines.append(
            f"Contribution window open now: expected {_day(open_for)}, through "
            f"{_day(cal.contribution_window_end(open_for))}; "
            + _buy_line(conn, open_for, now)
            + "."
        )
        after = cal.contribution_dates_between(
            today + dt.timedelta(days=1), today + dt.timedelta(days=40)
        )
        nxt = after[0] if after else nxt
    lines.append(
        f"Next contribution: expected {_day(nxt)}, window through "
        f"{_day(cal.contribution_window_end(nxt))}; " + _buy_line(conn, nxt, now) + "."
    )
    lines.append(
        "On-demand buy-candidates runs (run_buy_candidates) are extra; they don't replace the "
        "scheduled one."
    )
    return "\n".join(lines)
