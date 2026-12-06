"""P5.7: the six outage simulations and the concurrency test (project plan 15.1, Phase 5).

Each simulation: the schedule runs normally until the outage starts (slots done), the PC is off
(nothing runs), then recovery runs at the return time with the simulated clock. Checks: the right
digest (or none), the right folded slots, no slot left pending (no gaps), missed reports never
reconstructed, and no backdated recommendation.
"""

import datetime as dt
import threading

import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.jobs import JobContext, run_job
from agent.schedule import calendar as cal
from agent.schedule import checks, recover, slots

pytestmark = pytest.mark.db


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.schedule_slots, agent.away_periods, agent.job_runs, agent.runs,"
            " core.prices_daily CASCADE"
        )
        c.commit()
        yield c
        c.rollback()


def simulate(conn, start: dt.date, off: dt.datetime, back: dt.datetime):
    """Slots for [start, back]; everything due before ``off`` ran; recovery at ``back``."""
    slots.generate_slots(conn, start, days=(back.date() - start).days + 1)
    conn.execute(
        "UPDATE agent.schedule_slots SET status = 'done', resolved_at = due_at WHERE due_at < %s",
        (off,),
    )
    for d in cal.trading_days(start - dt.timedelta(days=30), back.date()):
        conn.execute(
            "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
            " VALUES ('SPY', %s, %s, 'synthetic', %s)",
            (d, 500 + d.toordinal() % 17, at_et(d, 18)),
        )
    conn.commit()
    clock = SimClock(back)
    ran, digests = [], []

    def run(job: str) -> str:
        ran.append(job)
        if job == "report":  # what the real report job records: a run and its picks, *now*
            rid = conn.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
                " ('report', %s, 'simulated', %s) RETURNING run_id",
                (clock.today(), clock.now()),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
                " VALUES (%s, 'EXM', 'pick', %s)",
                (rid, clock.now()),
            )
        return "success"

    out = recover.recover(conn, clock, run, digests.append)
    return out, ran, digests


def assert_invariants(conn, back: dt.datetime):
    pending = conn.execute(
        "SELECT job_name, due_at FROM agent.schedule_slots WHERE status = 'pending'"
        " AND deadline_at < %s",
        (back,),
    ).fetchall()
    assert pending == [], "slots left unresolved (gap)"
    assert (
        conn.execute(
            "SELECT count(*) FROM agent.recommendations r JOIN agent.runs u USING (run_id)"
            " WHERE r.posted_at < u.created_at OR u.run_date <> (r.posted_at AT TIME ZONE"
            " 'America/New_York')::date"
        ).fetchone()[0]
        == 0
    ), "backdated recommendation"


def folded_days(conn) -> list[dt.date]:
    return [
        (d.astimezone(at_et(dt.date(2026, 1, 1), 0).tzinfo)).date()
        for (d,) in conn.execute(
            "SELECT due_at FROM agent.schedule_slots WHERE job_name='report' AND status='folded'"
            " ORDER BY due_at"
        )
    ]


def test_overnight_sleep_late_report_no_digest(conn):
    thu, fri = dt.date(2026, 3, 12), dt.date(2026, 3, 13)
    back = at_et(fri, 9, 5)
    out, ran, digests = simulate(conn, thu, at_et(thu, 22), back)
    assert digests == [] and out.folded == 0
    assert ran[-1] == "report" and "ingest-morning" in ran
    assert_invariants(conn, back)


def test_two_trading_day_shutdown(conn):
    tue, fri = dt.date(2026, 3, 10), dt.date(2026, 3, 13)
    back = at_et(fri, 10)
    _, ran, digests = simulate(conn, tue, at_et(tue, 17), back)
    assert folded_days(conn) == [dt.date(2026, 3, 11), dt.date(2026, 3, 12)]
    assert len(digests) == 1 and "2 daily report(s)" in digests[0]
    assert "(by week)" not in digests[0]
    assert ran.index("ingest-evening") < ran.index("report") and ran.count("ingest-evening") == 1
    runs = conn.execute("SELECT run_date FROM agent.runs").fetchall()
    assert runs == [(fri,)]  # missed days are folded, never reconstructed
    assert_invariants(conn, back)


def test_twelve_trading_day_absence_weekly_digest(conn):
    start = dt.date(2026, 2, 27)
    back = at_et(dt.date(2026, 3, 17), 13)  # after noon: today's report folds too
    out, ran, digests = simulate(conn, start, at_et(start, 20), back)
    assert out.folded == 12 and "report" not in ran
    assert "Market (by week)" in digests[0] and "week of 2026-03-09" in digests[0]
    assert_invariants(conn, back)


def test_outage_spanning_contribution_date_runs_buy_candidates(conn):
    start = dt.date(2026, 3, 11)  # buy-candidates is due Thu 2026-03-12 19:30
    back = at_et(dt.date(2026, 3, 13), 11)
    _, ran, digests = simulate(conn, start, at_et(start, 21), back)
    assert "buy-candidates" in ran
    assert ran.index("buy-candidates") < ran.index("report")
    assert len(digests) == 1
    assert_invariants(conn, back)


def test_outage_spanning_market_holiday(conn):
    thu, mon = dt.date(2026, 4, 2), dt.date(2026, 4, 6)  # Good Friday 2026-04-03
    back = at_et(mon, 9, 30)
    out, ran, digests = simulate(conn, thu, at_et(thu, 17), back)
    assert out.folded == 0 and digests == []  # no trading day was missed: just a late report
    assert (
        conn.execute(
            "SELECT count(*) FROM agent.schedule_slots WHERE job_name='report'"
            " AND due_at::date = '2026-04-03'"
        ).fetchone()[0]
        == 0
    )
    assert ran[-1] == "report"
    assert_invariants(conn, back)


def test_away_period_no_alerts_then_digest(conn):
    mon, thu = dt.date(2026, 3, 9), dt.date(2026, 3, 12)
    checks.record_away(conn, at_et(mon, 7), at_et(thu, 0), "/away until Thursday")
    for d in (mon, dt.date(2026, 3, 10), dt.date(2026, 3, 11)):
        assert checks.missing_report_alert(conn, at_et(d, 9, 15)) is None
    assert checks.missing_report_alert(conn, at_et(thu, 9, 15)) is not None  # back: alerts on
    back = at_et(thu, 8, 0)
    out, _, digests = simulate(conn, mon, at_et(mon, 7), back)
    assert len(digests) == 1 and out.folded == 3
    assert_invariants(conn, back)


def test_concurrent_scheduled_and_recovery_run_exactly_one(migrated_dsn):
    started, release = threading.Event(), threading.Event()
    results = {}

    def slow(ctx):
        started.set()
        release.wait(10)

    def scheduled():
        with psycopg.connect(migrated_dsn) as c:
            ctx = JobContext(c, SimClock(at_et(dt.date(2026, 3, 13), 8, 30)), "simulated")
            results["scheduled"] = run_job("report", ctx, {"report": slow}).status

    t = threading.Thread(target=scheduled)
    t.start()
    assert started.wait(10)
    with psycopg.connect(migrated_dsn) as c:  # recovery tries the same job meanwhile
        ctx = JobContext(c, SimClock(at_et(dt.date(2026, 3, 13), 8, 31)), "simulated")
        results["recovery"] = run_job("report", ctx, {"report": lambda x: None}).status
    release.set()
    t.join(10)
    assert sorted(results.values()) == ["skipped", "success"]
    assert results["recovery"] == "skipped"
