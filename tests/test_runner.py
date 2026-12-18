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


def test_on_demand_failed_run_does_not_use_the_daily_limit(rt):
    """Owner 2026-12-18: a run that failed, or was killed mid-run, isn't one of the day's two."""
    r = rt(at_et(FRI, 21))

    def boom(ctx):
        raise ConnectionError("model unreachable")

    def ok(ctx):
        ctx.extra["run_id"] = None

    for _ in range(3):  # more failures than the limit allows runs
        failed = runner.on_demand_buy_candidates(r, boom)
        assert failed["status"].startswith("failed") and failed["runs_left_today"] == 2
    with psycopg.connect(rt.owner) as c:  # killed by a shutdown: the row stays 'running'
        c.execute(
            "INSERT INTO agent.job_runs (job_name, mode, started_at, status)"
            " VALUES ('buy-candidates-chat', 'live', %s, 'running')",
            (at_et(FRI, 20),),
        )
        c.commit()
    check = runner.on_demand_buy_candidates(r, ok, check_only=True)
    assert (check["used_today"], check["runs_left_today"]) == (0, 2)
    assert runner.on_demand_buy_candidates(r, ok)["runs_left_today"] == 1
    assert runner.on_demand_buy_candidates(r, boom)["runs_left_today"] == 1
    assert runner.on_demand_buy_candidates(r, ok)["runs_left_today"] == 0
    assert runner.on_demand_buy_candidates(r, ok)["status"] == "daily limit reached"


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


def test_single_stock_run_checks_coverage_before_spending(rt):
    """Owner request 2026-12-16: a ticker the agent has no data for is refused up front, without
    a model call or a run from the day's limit; a covered one runs with its ticker."""
    import math

    from agent.schedule import calendar as cal

    with psycopg.connect(rt.owner) as c:
        c.execute("DELETE FROM core.prices_daily WHERE ticker IN ('ZZFO', 'ZZTF')")
        c.execute("DELETE FROM core.company_profile WHERE ticker IN ('ZZFO', 'ZZTF', 'ZZNP')")
        c.execute("DELETE FROM core.securities WHERE ticker IN ('ZZFO', 'ZZTF', 'ZZNP')")
        for t, sic in (("ZZFO", 3674), ("ZZTF", 6221), ("ZZNP", 3674)):
            c.execute("INSERT INTO core.securities VALUES (%s, 1, %s, %s)", (t, t, at_et(FRI, 6)))
            c.execute(
                "INSERT INTO core.company_profile VALUES (%s, %s, 'x', 'SMH', %s)",
                (t, sic, at_et(FRI, 6)),
            )
        days = cal.trading_days(dt.date(2025, 3, 3), dt.date(2026, 3, 12))
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES ('ZZFO', %s, %s, 'test', %s)",
                [(d, 100 + math.sin(i), at_et(d, 18)) for i, d in enumerate(days)],
            )
        c.commit()
    r = rt(at_et(FRI, 21))
    seen = []

    def handler(ctx):
        seen.append(1)
        ctx.extra["run_id"] = None

    try:
        for ticker, why in (
            ("ZZXX", "no company profile"),
            ("ZZTF", "fund, ETF or trust"),
            ("ZZNP", "0 days of price history"),
            ("not a ticker!", "is not a ticker"),
        ):
            out = runner.on_demand_buy_candidates(r, handler, ticker=ticker)
            assert out["status"].startswith("not run") and why in out["reason"], out
            assert out["runs_left_today"] == 2
        assert seen == []
        ok = runner.on_demand_buy_candidates(r, handler, ticker="$zzfo")
        assert seen == [1] and ok["ticker"] == "ZZFO" and ok["runs_left_today"] == 1

        def boom(ctx):
            raise RuntimeError("bad output")

        failed = runner.on_demand_buy_candidates(r, boom, ticker="ZZFO")
        assert failed["status"].startswith("failed") and failed["runs_left_today"] == 1
    finally:
        with psycopg.connect(rt.owner) as c:
            c.execute("DELETE FROM core.prices_daily WHERE ticker = 'ZZFO'")
            c.execute("DELETE FROM core.company_profile WHERE ticker IN ('ZZFO', 'ZZTF', 'ZZNP')")
            c.execute("DELETE FROM core.securities WHERE ticker IN ('ZZFO', 'ZZTF', 'ZZNP')")
            c.commit()
