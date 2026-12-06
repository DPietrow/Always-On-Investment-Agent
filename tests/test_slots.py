"""P5.1: schedule slots from the job table (idempotent; missed / overdue detection)."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.schedule import slots
from agent.schedule.jobs import JOBS, due_between

pytestmark = pytest.mark.db
MON = dt.date(2026, 3, 9)


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.schedule_slots")
        yield c
        c.rollback()


def test_generate_week_is_idempotent(conn):
    n = slots.generate_slots(conn, MON)
    assert n == len(due_between(MON, MON + dt.timedelta(days=6), JOBS)) > 0
    assert slots.generate_slots(conn, MON) == 0
    names = {r[0] for r in conn.execute("SELECT job_name FROM agent.schedule_slots")}
    assert "report" in names


def test_missed_and_overdue(conn):
    slots.generate_slots(conn, MON, days=1)
    report = next(d for d in due_between(MON, MON, JOBS) if d.name == "report")
    inside = report.at + (report.deadline_at - report.at) / 2
    assert ("report", report.at, report.deadline_at) in slots.overdue_open(conn, inside)
    assert all(m[0] != "report" for m in slots.missed(conn, inside))
    after = report.deadline_at + dt.timedelta(minutes=1)
    assert ("report", report.at, report.deadline_at) in slots.missed(conn, after)
    slots.mark(conn, "report", report.at, "done", after)
    assert all(m[0] != "report" for m in slots.missed(conn, after))


def test_scheduler_role_can_manage_slots(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.schedule_slots")
        c.execute("SET ROLE scheduler")
        assert slots.generate_slots(c, MON, days=1) > 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("DELETE FROM agent.schedule_slots")
        c.rollback()
    assert at_et(MON, 0).tzinfo is not None
