"""``agent run <job>``: day rules, per-job roles, slot marking, missing-report alert, recovery."""

import datetime as dt
from types import SimpleNamespace as NS

import psycopg
import pytest

from agent import runner
from agent.clock import SimClock, at_et
from agent.outbox import FakeDiscord
from agent.schedule import slots

pytestmark = pytest.mark.db
FRI, SAT = dt.date(2026, 3, 13), dt.date(2026, 3, 14)


@pytest.fixture
def rt(migrated_dsn, role_dsn, tmp_path):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.schedule_slots, agent.job_runs, agent.away_periods")
        c.commit()
    cfg = NS(backup_dir=lambda which: tmp_path / which)
    fake = FakeDiscord()

    def make(at):
        return runner.Runtime(cfg, "test", SimClock(at), role_dsn, outbox_factory=lambda: fake)

    make.fake, make.owner = fake, migrated_dsn
    return make


def _job_runs(dsn):
    with psycopg.connect(dsn) as c:
        return c.execute(
            "SELECT job_name, status FROM agent.job_runs ORDER BY job_run_id"
        ).fetchall()


def test_not_due_on_weekend(rt):
    assert runner.dispatch("missing-report-check", rt(at_et(SAT, 9, 15))) == "not-due"
    assert _job_runs(rt.owner) == []


def test_missing_report_alert_posts_to_log_and_marks_slot(rt):
    r = rt(at_et(FRI, 9, 15))
    with psycopg.connect(r.dsn("scheduler")) as sc:
        slots.generate_slots(sc, FRI, days=1)
        sc.commit()
    assert runner.dispatch("missing-report-check", r) == "success"
    assert rt.fake.posts and rt.fake.posts[0][0] == "log"
    assert "No daily report for March 13th, 2026" in rt.fake.posts[0][1]
    with psycopg.connect(rt.owner) as c:
        assert (
            c.execute(
                "SELECT status FROM agent.schedule_slots WHERE job_name = 'missing-report-check'"
            ).fetchone()[0]
            == "done"
        )


def test_stub_job_runs_under_its_role(rt, monkeypatch):
    monkeypatch.delitem(runner.HANDLERS, "judge-weekly")  # without a handler, the stub runs
    assert runner.dispatch("judge-weekly", rt(at_et(SAT, 18)), force=True) == "success"
    assert _job_runs(rt.owner) == [("judge-weekly", "success")]


def test_recover_runs_missed_jobs_and_posts_digest(rt, monkeypatch):
    ran = []
    for name in [n for n in runner.HANDLERS if n != "recover"]:  # never real work or LLM calls
        monkeypatch.setitem(runner.HANDLERS, name, lambda r, c, n=name: ran.append(n))
    r = rt(at_et(FRI, 13, 0))  # back after noon: Thursday's and Friday's reports are folded
    with psycopg.connect(r.dsn("scheduler")) as sc:
        slots.generate_slots(sc, FRI - dt.timedelta(days=1), days=2)
        sc.commit()
    assert runner.dispatch("recover", r) == "success"
    assert ran[:2] == ["ingest-evening", "ingest-morning"] and "report" not in ran
    assert any(ch == "daily_report" and "Welcome back" in t for ch, t in rt.fake.posts)
    with psycopg.connect(rt.owner) as c:
        assert (
            c.execute(
                "SELECT count(*) FROM agent.schedule_slots WHERE job_name='report'"
                " AND status='folded'"
            ).fetchone()[0]
            == 2
        )


def test_on_demand_buy_candidates_returns_the_posted_analysis(rt):
    """Owner report 2026-12-12: given only tickers, the chat said it hadn't read the rationale."""
    r = rt(at_et(FRI, 21))

    def handler(ctx):
        ctx.extra["run_id"] = ctx.conn.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, model,"
            " packet_hash, report_text, created_at) VALUES ('buy-candidates-chat', %s, 'live',"
            " 'v9', 'm', 'h', %s, %s) RETURNING run_id",
            (FRI, "**Buy candidates for the ...**\nWhy now: the pullback", at_et(FRI, 21)),
        ).fetchone()[0]
        ctx.conn.commit()

    out = runner.on_demand_buy_candidates(r, handler)
    assert (
        out["report"].endswith("Why now: the pullback") and "full analysis" in out["about_report"]
    )


def test_on_demand_buy_candidates_capped_per_day(rt):
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    r = rt(at_et(FRI, 21))
    ran = []

    def handler(ctx):
        ran.append(1)
        ctx.extra["run_id"] = None

    assert runner.on_demand_buy_candidates(r, handler, check_only=True)["runs_left_today"] == 2
    assert runner.on_demand_buy_candidates(r, handler)["runs_left_today"] == 1
    check = runner.on_demand_buy_candidates(r, handler, check_only=True)
    assert (check["used_today"], check["runs_left_today"], len(ran)) == (1, 1, 1)  # ran nothing
    assert runner.on_demand_buy_candidates(r, handler)["runs_left_today"] == 0
    third = runner.on_demand_buy_candidates(r, handler)
    assert third["status"] == "daily limit reached" and len(ran) == 2
    # the next day (ET) starts over
    assert runner.on_demand_buy_candidates(rt(at_et(SAT, 9)), handler)["runs_left_today"] == 1
    with psycopg.connect(rt.owner) as c:
        assert (
            c.execute(
                "SELECT count(*) FROM agent.job_runs WHERE job_name = %s", (ON_DEMAND_BUY_JOB,)
            ).fetchone()[0]
            == 3
        )


@pytest.mark.db
def test_signals_cover_the_discovery_universe(migrated_dsn):
    """The screen ranks config tickers plus ETF top holdings; signals must cover all of them."""
    cfg = NS(universe=NS(tickers=["SPY", "AAPL"], discovery_top_n=2))
    with psycopg.connect(migrated_dsn) as c:
        c.execute("DELETE FROM core.universe_members WHERE etf = 'XLZ'")
        for rank, t in enumerate(("ZZNA", "ZZNB", "ZZNC"), 1):
            c.execute(
                "INSERT INTO core.universe_members (etf, reporting_period, ticker, rank,"
                " available_at) VALUES ('XLZ', '2026-09-30', %s, %s, '2026-11-01')",
                (t, rank),
            )
        got = runner.signal_tickers(c, cfg, at_et(dt.date(2026, 12, 15), 6))
        c.rollback()
    assert got[:2] == ["SPY", "AAPL"] and {"ZZNA", "ZZNB"} <= set(got) and "ZZNC" not in got
