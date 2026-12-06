"""P7.1: outcome checkpoints on synthetic price paths (exact expected returns)."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.evals import outcomes
from agent.schedule import calendar as cal

pytestmark = pytest.mark.db
POST = dt.date(2026, 1, 5)


@pytest.fixture
def conn(migrated_dsn, role_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE core.prices_daily, core.company_profile, core.securities, agent.runs,"
            " agent.recommendations, agent.outcomes, agent.shadow_outcomes,"
            " agent.shadow_candidates CASCADE"
        )
        days = cal.trading_days(dt.date(2025, 12, 1), dt.date(2028, 2, 1))
        # EXM rises 0.1%/day, SPY 0.05%/day, SMH flat; one 2:1 split on EXM and one dividend
        for t, r in (("EXM", 0.001), ("SPY", 0.0005), ("SMH", 0.0)):
            p = 100.0
            for d in days:
                split, div = 1.0, 0.0
                if t == "EXM" and d == dt.date(2026, 3, 2):
                    p, split = p / 2, 0.5  # close halves on the split day, return unchanged
                if t == "SPY" and d == dt.date(2026, 2, 2):
                    div = 1.0
                p = p * (1 + r) - div
                c.execute(
                    "INSERT INTO core.prices_daily (ticker, date, close, div_cash, split_factor,"
                    " source, available_at) VALUES (%s, %s, %s, %s, %s, 'syn', %s)",
                    (t, d, p, div, 1 / split if split != 1 else 1, at_et(d, 18)),
                )
        c.execute("INSERT INTO core.securities VALUES ('EXM', 1, 'Example', now())")
        c.execute("INSERT INTO core.company_profile VALUES ('EXM', 3674, 'Semis', 'SMH', now())")
        run = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES ('report',"
            " %s, 'live', %s) RETURNING run_id",
            (POST, at_et(POST, 8, 30)),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at) VALUES"
            " (%s, 'EXM', 'pick', %s)",
            (run, at_et(POST, 8, 31)),
        )
        c.execute(
            "INSERT INTO agent.shadow_candidates (run_id, ticker, rank) VALUES (%s, 'EXM', 2)",
            (run,),
        )
        c.commit()
    with psycopg.connect(role_dsn("evaluator")) as ev:
        yield ev


def _n_sessions(start, end):
    return len(cal.trading_days(start, end)) - 1


def test_checkpoints_vs_spy_and_sector(conn):
    now = at_et(dt.date(2026, 7, 10), 20)
    out = outcomes.measure_all(conn, now)
    rows = {
        (h, b): (float(tr), float(br), float(ex))
        for h, b, tr, br, ex in conn.execute(
            "SELECT horizon, benchmark, ticker_return, benchmark_return, excess FROM agent.outcomes"
        )
    }
    assert set(rows) == {(h, b) for h in ("1m", "3m", "6m") for b in ("SPY", "SMH")}
    base = dt.date(2026, 1, 2)  # last close before the 08:31 post on 2026-01-05
    end_3m = dt.date(2026, 4, 3)  # last close on/before 2026-04-05 (Sunday)
    n = _n_sessions(base, end_3m)
    tr, br_smh = rows[("3m", "SMH")][0], rows[("3m", "SMH")][1]
    assert tr == pytest.approx(1.001**n - 1, rel=1e-9)  # the split doesn't distort the return
    assert br_smh == pytest.approx(0.0, abs=1e-12)
    assert rows[("3m", "SPY")][2] == pytest.approx(tr - rows[("3m", "SPY")][1])
    assert out["recommendation"] == 6 and out["shadow"] == 6
    assert outcomes.measure_all(conn, now) == {}  # each checkpoint written once


def test_future_checkpoints_not_written_and_point_in_time(conn):
    out = outcomes.measure_all(conn, at_et(dt.date(2026, 2, 4), 17))  # 1m close not yet available
    assert out == {}
    out = outcomes.measure_all(conn, at_et(dt.date(2026, 2, 5), 19))
    assert out["recommendation"] == 2  # 1m vs SPY and SMH


def test_add_months_clamps_month_end():
    assert outcomes.add_months(dt.date(2026, 1, 31), 1) == dt.date(2026, 2, 28)
    assert outcomes.add_months(dt.date(2026, 11, 30), 3) == dt.date(2027, 2, 28)
