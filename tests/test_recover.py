"""P5.2: recovery plan/executor and the welcome-back digest."""

import datetime as dt

import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.schedule import digest, recover, slots

MON = dt.date(2026, 3, 9)


def test_plan_orders_and_folds():
    t = at_et(MON, 8, 30)
    missed = [
        ("report", t, t),
        ("judge-weekly", t, t),
        ("ingest-morning", t, t),
        ("missing-report-check", t, t),
        ("ingest-evening", t, t),
        ("report", t, t),
    ]
    p = recover.plan(missed, [("report", t, t), ("ingest-morning", t, t)])
    assert p.run == ["ingest-evening", "ingest-morning", "judge-weekly"]
    assert len(p.fold) == 2 and len(p.skip) == 1 and p.digest_since == t
    assert p.open_now == [("report", t)]  # ingest-morning's open slot is covered by catch-up
    assert len(p.missed_by_job["ingest-morning"]) == 2


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.schedule_slots, core.prices_daily, agent.memory_items CASCADE")
        c.commit()
        yield c
        c.rollback()
        c.execute("TRUNCATE agent.schedule_slots, core.prices_daily, agent.memory_items CASCADE")
        c.commit()


def _run_recovery(conn, back_at):
    ran, digests = [], []
    out = recover.recover(
        conn, SimClock(back_at), lambda j: ran.append(j) or "success", digests.append
    )
    return out, ran, digests


@pytest.mark.db
def test_short_outage_gives_late_report_only(conn):
    slots.generate_slots(conn, MON, days=1)
    _, ran, digests = _run_recovery(conn, at_et(MON, 9, 0))
    assert digests == [] and "report" in ran and ran[-1] == "report"
    assert (
        conn.execute("SELECT status FROM agent.schedule_slots WHERE job_name='report'").fetchone()[
            0
        ]
        == "done"
    )


@pytest.mark.db
def test_multi_day_outage_folds_and_digests(conn):
    slots.generate_slots(conn, MON - dt.timedelta(days=7), days=8)
    for i, d in enumerate([MON - dt.timedelta(days=k) for k in range(8, 0, -1)]):
        conn.execute(
            "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
            " VALUES ('SPY', %s, %s, 'synthetic', %s)",
            (d, 500 + i, at_et(d, 18)),
        )
    conn.execute(
        "INSERT INTO agent.memory_items (kind, content, status, created_at) VALUES"
        " ('preference', 'short reports', 'proposed', now())"
    )
    conn.commit()
    out, ran, digests = _run_recovery(conn, at_et(MON, 10, 0))
    assert out.folded == 5 and len(digests) == 1
    assert ran.index("ingest-evening") < ran.index("judge-weekly") < ran.index("report")
    assert "Welcome back" in digests[0] and "SPY" in digests[0]
    assert "1 memory proposal(s)" in digests[0]
    assert (
        conn.execute(
            "SELECT count(*) FROM agent.schedule_slots WHERE status='pending' AND due_at <= %s",
            (at_et(MON, 10, 0),),
        ).fetchone()[0]
        == 0
    )


@pytest.mark.db
def test_long_absence_digest_is_weekly(conn):
    start = MON - dt.timedelta(days=21)
    for d in [start + dt.timedelta(days=k) for k in range(21)]:
        conn.execute(
            "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
            " VALUES ('SPY', %s, 500, 'synthetic', %s)",
            (d, at_et(d, 18)),
        )
    text = digest.build(conn, at_et(start, 8), at_et(MON, 10))
    assert "Market (by week)" in text and "week of 2026-02-16" in text


def test_wait_ready_times_out_on_sim_clock():
    clock = SimClock(at_et(MON, 7))
    calls = []
    assert recover.wait_ready(
        lambda: calls.append(1) or len(calls) > 3, clock, dt.timedelta(minutes=5)
    )
    assert not recover.wait_ready(lambda: False, clock, dt.timedelta(minutes=1))
