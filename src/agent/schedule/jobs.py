"""The job schedule from project plan 7.1, as data.

Each :class:`JobSpec` says on which days a job is due and at what time (US/Eastern). The
simulator and (from P5.1) the ``schedule_slots`` generator both read this table, so the
simulated schedule is the real one. Times the plan leaves open are marked "assumed".
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from agent.clock import at_et
from agent.schedule import calendar as cal

DayRule = Callable[[dt.date], bool]


def weekdays(day: dt.date) -> bool:
    return day.weekday() < 5


def every_day(day: dt.date) -> bool:
    return True


def sundays(day: dt.date) -> bool:
    return day.weekday() == 6


def first_of_month(day: dt.date) -> bool:
    return day.day == 1


def trading_days(day: dt.date) -> bool:
    return cal.is_trading_day(day)


def buy_candidates_days(day: dt.date) -> bool:
    """The trading day before an expected contribution date."""
    if not cal.is_trading_day(day):
        return False
    return cal.next_trading_day(day) in cal.expected_contribution_dates(
        *_year_month(cal.next_trading_day(day))
    )


def contribution_window_days(day: dt.date) -> bool:
    """Trading days inside an open 7-trading-day contribution window."""
    if not cal.is_trading_day(day):
        return False
    first = day - dt.timedelta(days=20)
    return any(
        expected <= day <= cal.contribution_window_end(expected)
        for expected in cal.contribution_dates_between(first, day)
    )


def _year_month(day: dt.date) -> tuple[int, int]:
    return day.year, day.month


@dataclass(frozen=True)
class JobSpec:
    name: str
    hour: int
    minute: int
    runs_on: DayRule
    deadline: dt.timedelta
    role: str
    note: str = ""

    def due_at(self, day: dt.date) -> dt.datetime | None:
        return at_et(day, self.hour, self.minute) if self.runs_on(day) else None


H = dt.timedelta(hours=1)
M = dt.timedelta(minutes=1)

JOBS: tuple[JobSpec, ...] = (
    JobSpec(
        "maintenance",
        2,
        0,
        every_day,
        4 * H,
        "maintenance",
        "pg_dump, clustering, theme counts, next week's schedule_slots (role: P5.4)",
    ),
    JobSpec(
        "backup-offsite",
        3,
        0,
        sundays,
        4 * H,
        "maintenance",
        "weekly encrypted copy (time assumed; role: P5.4)",
    ),
    JobSpec(
        "ingest-morning",
        6,
        0,
        trading_days,
        2 * H,
        "ingest_writer",
        "FRED, overnight news, today's earnings calendar",
    ),
    JobSpec(
        "calibrate-monthly",
        7,
        0,
        first_of_month,
        12 * H,
        "evaluator",
        "1st of month (time assumed)",
    ),
    JobSpec(
        "sync-portfolio",
        8,
        0,
        trading_days,
        25 * M,
        "broker_sync",
        "fresh positions for the report",
    ),
    JobSpec(
        "cash-check",
        8,
        5,
        contribution_window_days,
        25 * M,
        "agent_reader",
        "after the morning sync, during an open window",
    ),
    JobSpec(
        "newsletter-poll",
        8,
        10,
        trading_days,
        30 * M,
        "ingest_writer",
        "every 2 minutes until the newsletter arrives, until 8:40",
    ),
    JobSpec(
        "report",
        8,
        30,
        trading_days,
        3 * H + 30 * M,
        "agent_reader",
        "late reports post until noon, then fold",
    ),
    JobSpec(
        "missing-report-check",
        9,
        15,
        trading_days,
        30 * M,
        "agent_reader",
        "bot check: no report in job_runs -> #log",
    ),
    JobSpec(
        "ingest-evening",
        18,
        0,
        weekdays,
        6 * H,
        "ingest_writer",
        "prices, EDGAR, Finnhub news + snapshots, embeddings, outcome checkpoints",
    ),
    JobSpec(
        "judge-weekly", 18, 0, sundays, 6 * H, "evaluator", "change proposals and themes digest"
    ),
    JobSpec(
        "cost-report",
        20,
        0,
        every_day,
        3 * H,
        "evaluator",
        "LLM spend: budget alerts (50/80/100%) daily, weekly summary on Sundays; #log + e-mail",
    ),
    JobSpec(
        "sync-portfolio",
        19,
        0,
        every_day,
        2 * H,
        "broker_sync",
        "positions and transactions; reconcile",
    ),
    JobSpec(
        "cash-check",
        19,
        5,
        contribution_window_days,
        2 * H,
        "agent_reader",
        "after the evening sync, during an open window",
    ),
    JobSpec(
        "buy-candidates",
        19,
        30,
        buy_candidates_days,
        3 * H,
        "agent_reader",
        "deeper Opus run the evening before the expected date",
    ),
    JobSpec(
        "memory-consolidate",
        23,
        0,
        every_day,
        2 * H,
        "agent_reader",
        "extract memory items from the day's conversations",
    ),
)


@dataclass(frozen=True, order=True)
class Due:
    at: dt.datetime
    name: str
    deadline_at: dt.datetime


def due_between(start: dt.date, end: dt.date, jobs: tuple[JobSpec, ...] = JOBS) -> list[Due]:
    """Every due job in ``[start, end]`` (inclusive), in time order."""
    out: list[Due] = []
    day = start
    while day <= end:
        for spec in jobs:
            when = spec.due_at(day)
            if when is not None:
                out.append(Due(when, spec.name, when + spec.deadline))
        day += dt.timedelta(days=1)
    return sorted(out)
