import datetime as dt

import psycopg
import pytest

from agent import db
from agent.clock import ET, SimClock, at_et
from agent.jobs import JobContext, run_job
from agent.pit import as_of, visible
from agent.schedule.jobs import JOBS, due_between
from agent.sim import Scenario, run_simulation

pytestmark = pytest.mark.db
D = dt.date

# Mon 2026-03-09 .. Fri 2026-03-13: 5 trading days. 13th is the expected contribution date
# (15th is a Sunday), so buy-candidates runs Thu 12th and cash-check runs on the 13th.
START, END = D(2026, 3, 9), D(2026, 3, 13)


@pytest.fixture
def clean_job_runs(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.job_runs")
        c.commit()
        yield c


def test_schedule_order_on_a_contribution_eve():
    names = [(d.at.strftime("%H:%M"), d.name) for d in due_between(D(2026, 3, 12), D(2026, 3, 12))]
    assert names == [
        ("02:00", "maintenance"),
        ("06:00", "ingest-morning"),
        ("08:00", "sync-portfolio"),
        ("08:10", "newsletter-poll"),
        ("08:30", "report"),
        ("09:15", "missing-report-check"),
        ("18:00", "ingest-evening"),
        ("19:00", "sync-portfolio"),
        ("19:30", "buy-candidates"),
        ("20:00", "cost-report"),
        ("23:00", "memory-consolidate"),
    ]


def test_weekend_and_holiday_schedule():
    sunday = [d.name for d in due_between(D(2026, 3, 15), D(2026, 3, 15))]
    assert sunday == [
        "maintenance",
        "backup-offsite",
        "judge-weekly",
        "sync-portfolio",
        "cost-report",
        "memory-consolidate",
    ]
    good_friday = [d.name for d in due_between(D(2026, 4, 3), D(2026, 4, 3))]
    assert "report" not in good_friday and "ingest-evening" in good_friday  # weekday, not trading


def test_five_trading_day_simulation(clean_job_runs):
    conn = clean_job_runs
    executed = run_simulation(conn, START, END)
    assert all(e.result and e.result.status == "success" for e in executed)
    times = [e.due.at for e in executed]
    assert times == sorted(times)

    expected = due_between(START, END)
    assert [(e.due.at, e.due.name) for e in executed] == [(d.at, d.name) for d in expected]

    reports = [e.due.at for e in executed if e.due.name == "report"]
    assert reports == [at_et(START + dt.timedelta(days=i), 8, 30) for i in range(5)]
    assert [e.due.at for e in executed if e.due.name == "buy-candidates"] == [
        at_et(D(2026, 3, 12), 19, 30)
    ]
    # Mar 9 is the last day of February's window (expected Fri Feb 27: Feb 27, Mar 2-6, Mar 9);
    # Mar 13 opens March's first window.
    assert {e.due.at.date() for e in executed if e.due.name == "cash-check"} == {
        D(2026, 3, 9),
        D(2026, 3, 13),
    }

    rows = conn.execute(
        "SELECT job_name, mode, started_at, status FROM agent.job_runs ORDER BY job_run_id"
    ).fetchall()
    assert [(r[0], r[2]) for r in rows] == [(d.name, d.at) for d in expected]
    assert {r[1] for r in rows} == {"simulated"}
    assert {r[3] for r in rows} == {"success"}


def test_offline_window_skips_jobs(clean_job_runs):
    off = Scenario(
        "asleep",
        offline=((at_et(D(2026, 3, 10), 0), at_et(D(2026, 3, 10), 9)),),
    )
    executed = run_simulation(clean_job_runs, D(2026, 3, 10), D(2026, 3, 10), off)
    missed = [e.due.name for e in executed if e.result is None]
    assert missed == [
        "maintenance",
        "ingest-morning",
        "sync-portfolio",
        "newsletter-poll",
        "report",
    ]


def test_point_in_time_query_excludes_later_rows(conn):
    insert = (
        "INSERT INTO core.macro_obs (series_id, obs_date, value, realtime_start, available_at)"
        " VALUES ('CPI', %s, %s, %s, %s)"
    )
    conn.execute(insert, (D(2026, 1, 1), 1.0, D(2026, 2, 11), at_et(D(2026, 2, 11), 8, 30)))
    conn.execute(insert, (D(2026, 2, 1), 2.0, D(2026, 3, 11), at_et(D(2026, 3, 11), 8, 30)))
    clock = SimClock(at_et(D(2026, 3, 1), 9))
    query = "SELECT value FROM core.macro_obs WHERE series_id='CPI' AND {} ORDER BY obs_date"
    from psycopg import sql

    q = sql.SQL(query).format(visible())
    assert [r[0] for r in conn.execute(q, {"as_of": as_of(clock)})] == [1]
    clock.set(at_et(D(2026, 3, 11), 8, 30))
    assert [r[0] for r in conn.execute(q, {"as_of": as_of(clock)})] == [1, 2]


def test_lock_contention_second_run_is_skipped(migrated_dsn):
    with psycopg.connect(migrated_dsn) as holder, psycopg.connect(migrated_dsn) as runner:
        with db.try_advisory_lock(holder, "job:report") as got:
            assert got
            ctx = JobContext(runner, SimClock(at_et(START, 8, 30)), "simulated")
            result = run_job("report", ctx, {"report": lambda c: None})
        assert result.status == "skipped"


def test_failed_job_is_logged_not_raised(migrated_dsn):
    def boom(ctx):
        raise ValueError("source returned malformed JSON")

    with psycopg.connect(migrated_dsn) as c:
        ctx = JobContext(c, SimClock(at_et(START, 18)), "simulated")
        result = run_job("ingest-evening", ctx, {"ingest-evening": boom})
        assert result.status == "failed"
        status, error, wm = c.execute(
            "SELECT status, error, watermark FROM agent.job_runs WHERE job_run_id=%s",
            (result.job_run_id,),
        ).fetchone()
    assert status == "failed" and "malformed JSON" in error and wm is None


def test_every_scheduled_job_runs_on_eastern_time():
    for spec in JOBS:
        for d in due_between(D(2026, 7, 1), D(2026, 7, 7), (spec,)):
            assert d.at.tzinfo == ET
