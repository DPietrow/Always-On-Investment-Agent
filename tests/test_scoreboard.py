"""P7.5: calibration and scoreboard on simulated data (hand-computed expectations)."""

import datetime as dt

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.evals import scoreboard as sb
from agent.schedule import calendar as cal

pytestmark = pytest.mark.db
MAR, APR = at_et(dt.date(2026, 3, 1), 0), at_et(dt.date(2026, 4, 1), 0)
NOW = at_et(dt.date(2026, 5, 20), 20)


@pytest.fixture
def conn(migrated_dsn, role_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.runs, agent.recommendations, agent.outcomes, agent.human_labels,"
            " agent.verifier_scores, core.prices_daily, core.broker_txns CASCADE"
        )
        for t, r in (("SPY", 0.001), ("OWN", 0.002)):
            p = 100.0
            for d in cal.trading_days(dt.date(2026, 2, 1), dt.date(2026, 5, 20)):
                p *= 1 + r
                c.execute(
                    "INSERT INTO core.prices_daily (ticker, date, close, source,"
                    " available_at) VALUES (%s, %s, %s, 'syn', %s)",
                    (t, d, p, at_et(d, 18)),
                )
        # 10 report runs in March: L2 verdict pass on 0-5, fail on 6-9; owner up on 0-3 and 6,
        # down on 4, 5, 7, 8, 9 -> agree on 0-3 and 7-9 (7 of 10)
        for i in range(10):
            at = at_et(dt.date(2026, 3, 2 + i), 8, 30)
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, created_at)"
                " VALUES ('report', %s, 'live', %s) RETURNING run_id",
                (at.date(), at),
            ).fetchone()[0]
            for dim in ("groundedness", "reasoning"):
                ok = i <= 5 or dim == "reasoning"
                c.execute(
                    "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score,"
                    " passed, evidence, verifier_version, created_at) VALUES (%s, 2, %s,"
                    " %s, %s, %s, 'v0', %s)",
                    (rid, dim, 5 if ok else 2, ok, Jsonb({}), at),
                )
            up = i <= 3 or i == 6
            c.execute(
                "INSERT INTO agent.human_labels (run_id, reaction, labeled_at) VALUES (%s, %s, %s)",
                (rid, "up" if up else "down", at + dt.timedelta(hours=2)),
            )
            for kind, ex in (("pick", 0.02 * (i % 3)), ("control", -0.01)):
                rec = c.execute(
                    "INSERT INTO agent.recommendations (run_id, ticker, kind,"
                    " posted_at) VALUES (%s, 'X', %s, %s) RETURNING rec_id",
                    (rid, kind, at + dt.timedelta(minutes=1)),
                ).fetchone()[0]
                c.execute(
                    "INSERT INTO agent.outcomes (rec_id, horizon, benchmark, ticker_return,"
                    " benchmark_return, excess, measured_at) VALUES (%s, '1m', 'SPY',"
                    " 0, 0, %s, %s)",
                    (rec, ex, NOW),
                )
        c.execute(
            "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action,"
            " ticker, quantity, available_at) VALUES ('o1', 'taxable', '2026-03-10', 'BUY',"
            " 'OWN', 1, %s)",
            (at_et(dt.date(2026, 3, 10), 19),),
        )
        c.commit()
    with psycopg.connect(role_dsn("evaluator")) as ev:
        yield ev


def test_calibration(conn):
    c = sb.calibration(conn, MAR, APR)
    assert (c.n, c.agree, c.verifier_pass_owner_down, c.verifier_fail_owner_up) == (10, 7, 2, 1)
    assert c.agreement == pytest.approx(0.7) and not c.needs_rubric_review  # 70% is not < 70%


def test_scoreboard_arms(conn):
    arms, spy = sb.scoreboard(conn, "taxable", MAR, APR, NOW)
    by = {a.name: a for a in arms}
    llm = by["LLM recommendations"]
    assert llm.n == 10 and llm.mean == pytest.approx((0 + 0.02 + 0.04) * 3 / 10 + 0)  # i%3 sums
    assert by["Rules-only control"].mean == pytest.approx(-0.01)
    own = by["Your actual buys"]
    n = len(cal.trading_days(dt.date(2026, 3, 10), dt.date(2026, 4, 10))) - 1
    assert own.n == 1 and own.mean == pytest.approx(1.002**n - 1.001**n, rel=1e-6)
    m = len(cal.trading_days(dt.date(2026, 2, 27), dt.date(2026, 3, 31))) - 1
    assert spy == pytest.approx(1.001**m - 1, rel=1e-9)
    text = sb.render("2026-03", sb.calibration(conn, MAR, APR), arms, spy, "1m")
    assert "LLM recommendations: +1.80%" in text and "(n=10)" in text and "agreement 70%" in text


def test_rubric_alert_below_threshold():
    c = sb.Calibration(12, 7, 3, 2)
    assert c.needs_rubric_review
    assert "Only you edit" in sb.render("2026-03", c, [], None, "1m")


def test_on_demand_picks_are_tracked_not_scored(conn, migrated_dsn):
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    at = at_et(dt.date(2026, 3, 20), 21)
    with psycopg.connect(migrated_dsn) as c:
        rid = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at)"
            " VALUES (%s, %s, 'live', %s) RETURNING run_id",
            (ON_DEMAND_BUY_JOB, at.date(), at),
        ).fetchone()[0]
        rec = c.execute(
            "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
            " VALUES (%s, 'X', 'pick', %s) RETURNING rec_id",
            (rid, at),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO agent.outcomes (rec_id, horizon, benchmark, ticker_return,"
            " benchmark_return, excess, measured_at) VALUES (%s, '1m', 'SPY', 0, 0, 0.5, %s)",
            (rec, NOW),
        )
        c.commit()
    arms, _ = sb.scoreboard(conn, "taxable", MAR, APR, NOW)
    assert {a.name: a for a in arms}["LLM recommendations"].n == 10  # unchanged


def test_pick_slot_stats(conn, migrated_dsn):
    """Owner request 2026-12-08: how often reports leave pick slots empty, and why."""
    rows = [  # (job, mode, slots, eligible, made)
        ("report", "live", 2, 8, 2),  # filled
        ("report", "live", 2, 8, 0),  # no picks: judgment
        ("report", "live", 2, 1, 1),  # partly: only 1 eligible
        ("report", "live", 0, 8, 0),  # window closed
        ("buy-candidates", "live", 3, 8, 3),
        ("buy-candidates-chat", "live", 2, 8, 0),  # on demand: not measured
        ("report", "simulated", 2, 8, 0),  # simulations: not measured
        ("control", "live", None, None, None),
    ]
    with psycopg.connect(migrated_dsn) as owner:  # the evaluator only reads agent.runs
        for i, (job, mode, slots, eligible, made) in enumerate(rows):
            owner.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, created_at, pick_slots,"
                " pick_eligible, picks_made) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    job,
                    dt.date(2026, 4, 1 + i),
                    mode,
                    at_et(dt.date(2026, 4, 1 + i), 8, 30),
                    slots,
                    eligible,
                    made,
                ),
            )
    s = sb.pick_slot_stats(conn, APR, at_et(dt.date(2026, 5, 1), 0))
    assert (s.reports, s.open, s.closed, s.slots, s.picks) == (5, 4, 1, 9, 6)
    assert (s.none, s.partly, s.eligible_short) == (1, 1, 1)
    text = sb.render("2026-03", sb.Calibration(0, 0, 0, 0), [], None, "1m", slots=("2026-04", s))
    assert "**Pick slots: reports in 2026-04**" in text
    assert "- 6 of 9 slots filled (67%) across 4 reports with slots open" in text
    assert "- 1 with no picks, 1 partly filled (1 because too few candidates" in text
    assert "- 1 with the contribution window closed" in text
    assert "no scheduled reports" in "\n".join(sb.render_slots("2026-05", sb.SlotStats()))
