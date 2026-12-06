"""Expected runs (P5.1): ``agent.schedule_slots`` holds every due job for the next week, from
the same job table the simulator uses. A slot still ``pending`` after its deadline is missed;
recovery (P5.2) decides whether to catch it up, run it now, or fold it.
"""

from __future__ import annotations

import datetime as dt

import psycopg

from agent.schedule.jobs import JOBS, JobSpec, due_between

HORIZON_DAYS = 7


def generate_slots(
    conn: psycopg.Connection,
    start: dt.date,
    days: int = HORIZON_DAYS,
    jobs: tuple[JobSpec, ...] = JOBS,
) -> int:
    """Insert pending slots for [start, start + days). Idempotent. Returns slots created."""
    created = 0
    for due in due_between(start, start + dt.timedelta(days=days - 1), jobs):
        row = conn.execute(
            "INSERT INTO agent.schedule_slots (job_name, due_at, deadline_at, status)"
            " VALUES (%s, %s, %s, 'pending') ON CONFLICT (job_name, due_at) DO NOTHING"
            " RETURNING slot_id",
            (due.name, due.at, due.deadline_at),
        ).fetchone()
        created += row is not None
    return created


def mark(
    conn: psycopg.Connection,
    job_name: str,
    due_at: dt.datetime,
    status: str,
    at: dt.datetime,
    run_id: int | None = None,
) -> None:
    conn.execute(
        "UPDATE agent.schedule_slots SET status = %s, resolved_at = %s, run_id = coalesce(%s,"
        " run_id) WHERE job_name = %s AND due_at = %s",
        (status, at, run_id, job_name, due_at),
    )


def missed(
    conn: psycopg.Connection, now: dt.datetime
) -> list[tuple[str, dt.datetime, dt.datetime]]:
    """Pending slots whose deadline passed, oldest first."""
    return conn.execute(
        "SELECT job_name, due_at, deadline_at FROM agent.schedule_slots"
        " WHERE status = 'pending' AND deadline_at < %s ORDER BY due_at, job_name",
        (now,),
    ).fetchall()


def overdue_open(
    conn: psycopg.Connection, now: dt.datetime
) -> list[tuple[str, dt.datetime, dt.datetime]]:
    """Pending slots that are due but still inside their deadline (can run now)."""
    return conn.execute(
        "SELECT job_name, due_at, deadline_at FROM agent.schedule_slots"
        " WHERE status = 'pending' AND due_at <= %s AND deadline_at >= %s"
        " ORDER BY due_at, job_name",
        (now, now),
    ).fetchall()
