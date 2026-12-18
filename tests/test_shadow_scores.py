"""Screen scoring v2 in shadow: the proposed rules, the stored rows and the comparison."""

import datetime as dt
import math
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.config import PolicyConfig
from agent.evals import scoreboard as sb
from agent.evals import shadow_scores as sh
from agent.generate import screen as scr
from agent.schedule import calendar as cal

POLICY = PolicyConfig(
    beta_cap=1.4,
    beta_preferred=(0.8, 1.25),
    vol_cap=0.45,
    vol_preferred_max=0.35,
    portfolio_beta_cap=1.15,
    single_stock_cap=0.10,
    tech_sector_cap=0.40,
    sub_industry_cap=0.20,
    min_position_usd=500,
    fallback_contribution_usd=2500,
    picks_per_period=(1, 3),
)
DAY = dt.date(2026, 3, 13)
AS_OF = at_et(DAY, 8, 30)
EARLY = at_et(dt.date(2026, 1, 1), 0)


AAPL = [
    {"type": "analyst_sentiment_change", "value": 0.0104},
    {"type": "earnings_surprise", "value": 3.6372},
    {"type": "insider_net_buying", "value": -169976572.11},
    {"type": "theme:ai-inference", "value": 2.0},
    {"type": "theme:grid-power-shortage", "value": 1.0},
    {"type": "theme:tariff-pass-through", "value": 30.0},
]
GOOG = [
    {"type": "analyst_sentiment_change", "value": -0.0294},
    {"type": "earnings_surprise", "value": -14.0954},
    {"type": "theme:ai-inference", "value": 1.0},
]


def _m(beta, vol):
    return scr.Metrics(beta, vol, 0.0, 0.0, 300)


@pytest.mark.parametrize(
    ("rules", "aapl", "goog", "googl"),
    [  # live inputs of 2026-12-18, as in the proposal's table
        ("v1", 4.5, 2.2, 1.2),
        ("v2-A", 4.1, 2.2, 1.2),
        ("v2-B", 3.5, 2.2, 1.2),
        ("v2-C", 4.5, 2.2, 2.049),
        ("v2-D", 4.5, 1.7, 0.7),
        ("v2", 3.1, 1.7, 1.549),
    ],
)
def test_rules_match_the_proposal(rules, aapl, goog, googl):
    changes = sh.RULES[rules]
    assert sh.score_with(_m(0.965, 0.2522), AAPL, 0.0, POLICY, changes) == pytest.approx(aapl)
    assert sh.score_with(_m(1.2386, 0.3421), GOOG, 0.0, POLICY, changes) == pytest.approx(goog)
    assert sh.score_with(_m(1.2726, 0.35), GOOG, 0.0, POLICY, changes) == pytest.approx(googl)


@pytest.mark.parametrize(
    ("change", "points"), [(0.0, 0), (0.019, 0), (0.02, 0.2), (0.05, 0.5), (0.1, 1), (0.4, 1)]
)
def test_analyst_point_scales_with_size(change, points):
    sigs = [{"type": "analyst_sentiment_change", "value": change}]
    got = sh.score_with(_m(None, None), sigs, 0.0, POLICY, frozenset("B"))
    assert got == pytest.approx(points)


@pytest.mark.parametrize(
    ("beta", "vol", "expected"),
    [(1.25, 0.35, 2), (1.4, 0.45, 0), (1.325, 0.40, 1), (0.79, 0.30, 1)],  # no taper below 0.8
)
def test_taper_runs_to_the_hard_cap(beta, vol, expected):
    got = sh.score_with(_m(beta, vol), [], 0.0, POLICY, frozenset("C"))
    assert got == pytest.approx(expected)


# ---------------------------------------------------------------- database

CFG = SimpleNamespace(universe=SimpleNamespace(tickers=["SPY", "AAA", "BBB"], discovery_top_n=10))


@pytest.fixture
def owner(migrated_dsn):
    """AAA leads under v1 (tariff mentions, a tiny analyst change), BBB under v2. After the
    report BBB beats SPY by more than AAA does."""
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE core.prices_daily, core.securities, core.company_profile,"
            " core.universe_members, agent.signals, agent.packets, agent.runs CASCADE"
        )
        days = cal.trading_days(dt.date(2024, 6, 3), dt.date(2026, 5, 29))
        rows = []
        for t, drift in (("SPY", 0.0), ("AAA", 0.001), ("BBB", 0.003)):
            p = 100.0
            for i, d in enumerate(days):
                p *= 1 + 0.01 * math.sin(i * 0.7) + 0.002 * ((i % 5) - 2)
                p *= 1 + (drift if d >= DAY else 0.0)
                rows.append((t, d, p, at_et(d, 18)))
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES (%s, %s, %s, 'syn', %s)",
                rows,
            )
        for n, t in enumerate(("AAA", "BBB"), 1):
            c.execute("INSERT INTO core.securities VALUES (%s, %s, %s, %s)", (t, n, t, AS_OF))
            c.execute(
                "INSERT INTO core.company_profile VALUES (%s, 3674, 'x', 'SMH', %s)", (t, AS_OF)
            )
        for t, kind, v in (
            ("AAA", "analyst_sentiment_change", 0.01),
            ("AAA", "theme:tariff-pass-through", 5),
            ("BBB", "analyst_sentiment_change", 0.1),
            ("BBB", "theme:ai-inference", 1),
        ):
            c.execute(
                "INSERT INTO agent.signals (ticker, signal_type, value, as_of, available_at)"
                " VALUES (%s, %s, %s, %s, %s)",
                (t, kind, v, AS_OF, AS_OF),
            )
        c.commit()
        yield c


def _report(c, key, scores, job="report", mode="live", excluded=()):
    body = {
        "policy": POLICY.model_dump(mode="json"),
        "candidates": [{"ticker": t, "score": s} for t, s in scores.items()],
        "excluded": [{"ticker": t, "reasons": ["limit"]} for t in excluded],
    }
    c.execute(
        "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
        " VALUES (%s, %s, %s, %s, %s)",
        (key, DAY, AS_OF, Jsonb(body), AS_OF),
    )
    run_id = c.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, packet_hash, created_at)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING run_id",
        (job, DAY, mode, key, AS_OF),
    ).fetchone()[0]
    c.commit()
    return run_id


def _v1(c):
    return {r.ticker: r.score for r in scr.screen(c, ["AAA", "BBB"], AS_OF, POLICY)}


@pytest.mark.db
def test_records_live_reports_once_as_the_evaluator(owner, role_dsn):
    v1 = _v1(owner)
    assert v1["AAA"] > v1["BBB"]
    run = _report(owner, "ok", v1)
    limited = _report(owner, "limited", {"BBB": v1["BBB"]}, excluded=["AAA"])
    _report(owner, "wrong", {"AAA": v1["AAA"] + 1})  # rebuilt scores differ: not comparable
    _report(owner, "sim", v1, mode="simulated")
    _report(owner, "chat", v1, job="buy-candidates-chat")
    with psycopg.connect(role_dsn("evaluator")) as ev:
        assert sh.record_missing(ev, CFG, AS_OF, since=EARLY) == {"scored": 2, "mismatch": 1}
        assert sh.record_missing(ev, CFG, AS_OF, since=EARLY) == {"mismatch": 1}  # each report once
        ranks = {
            (run_id, rules, t): rank
            for run_id, rules, t, rank in ev.execute(
                "SELECT run_id, rules, ticker, rank FROM agent.shadow_scores"
            ).fetchall()
        }
        assert {k[0] for k in ranks} == {run, limited}
        assert {k[1] for k in ranks} == set(sh.RULES)
        assert (ranks[run, "v1", "AAA"], ranks[run, "v1", "BBB"]) == (1, 2)
        assert (ranks[run, "v2", "AAA"], ranks[run, "v2", "BBB"]) == (2, 1)
        # excluded by the run's portfolio limits or constraints: not ranked here either
        assert (limited, "v1", "AAA") not in ranks and ranks[limited, "v1", "BBB"] == 1


@pytest.mark.db
def test_share_classes_take_one_place(owner):
    owner.execute("UPDATE core.securities SET cik = 7 WHERE ticker IN ('AAA', 'BBB')")
    v1 = _v1(owner)
    _report(owner, "classes", {"AAA": v1["AAA"]})
    sh.record_missing(owner, CFG, AS_OF, since=EARLY)
    rows = owner.execute(
        "SELECT ticker, rank FROM agent.shadow_scores WHERE rules = 'v1' ORDER BY ticker"
    ).fetchall()
    assert rows == [("AAA", 1), ("BBB", None)]


@pytest.mark.db
def test_comparison_is_paired_and_waits_for_the_checkpoint(owner):
    _report(owner, "ok", _v1(owner))
    sh.record_missing(owner, CFG, AS_OF, since=EARLY)
    assert sh.compare(owner, at_et(dt.date(2026, 4, 10), 20), "1m", top=1) == []
    assert "none resolved yet" in "\n".join(sh.render(owner, at_et(dt.date(2026, 4, 10), 20)))
    now = at_et(dt.date(2026, 4, 14), 20)
    by = {s.rules: s for s in sh.compare(owner, now, "1m", top=1)}
    from agent.evals.outcomes import excess_at

    aaa, bbb = (excess_at(owner, t, AS_OF, now, "1m") for t in ("AAA", "BBB"))
    assert bbb > aaa > 0
    assert by["v1"].mean == pytest.approx(aaa) and by["v2"].mean == pytest.approx(bbb)
    assert by["v2"].vs_v1.mean == pytest.approx(bbb - aaa)
    assert by["v2"].vs_v1.n == 1 and by["v2"].vs_v1.ci95 is None  # one month: no interval
    text = sb.render(
        "2026-03", sb.Calibration(0, 0, 0, 0), [], None, "1m", shadow=sh.render(owner, now)
    )
    assert "never used for picks" in text and "1m, 1 reports over 1 month" in text


@pytest.mark.db
def test_nothing_happens_before_the_migration(owner):
    """Scheduled jobs run from the working tree: the table may not exist yet."""
    _report(owner, "ok", _v1(owner))
    owner.execute("ALTER TABLE agent.shadow_scores RENAME TO shadow_scores_hidden")
    try:
        assert (
            sh.record_missing(owner, CFG, AS_OF, since=EARLY) == {}
            and sh.render(owner, AS_OF) == []
        )
    finally:
        owner.rollback()


@pytest.mark.db
def test_reports_before_the_signals_fix_are_left_out(owner):
    _report(owner, "ok", _v1(owner))
    assert sh.record_missing(owner, CFG, AS_OF) == {}


@pytest.mark.db
def test_job_hook_is_best_effort(owner, monkeypatch):
    """A failure, or a report that can't be rebuilt, is logged and never stops the job."""
    from agent import runner

    posts = []
    rt = SimpleNamespace(
        clock=SimpleNamespace(now=lambda: AS_OF),
        cfg=CFG,
        outbox=lambda: SimpleNamespace(post=lambda channel, text: posts.append((channel, text))),
    )
    ctx = SimpleNamespace(conn=owner)
    monkeypatch.setattr(sh.record_missing, "__defaults__", (EARLY,))
    _report(owner, "wrong", {"AAA": 99.0})
    assert runner._shadow_scores(rt, ctx) == []
    assert posts[0][0] == "log" and "skipped 1 report(s)" in posts[0][1]
    _report(owner, "ok", _v1(owner))
    assert "1 reports scored, none resolved yet" in "\n".join(runner._shadow_scores(rt, ctx))

    def boom(*a, **k):
        raise RuntimeError("no luck")

    monkeypatch.setattr(sh, "record_missing", boom)
    assert runner._shadow_scores(rt, ctx) == []
    assert posts[-1] == ("log", "Shadow scoring failed: RuntimeError: no luck")
    assert owner.execute("SELECT 1").fetchone() == (1,)  # the job's connection still works


def test_longest_scoreboard_fits_one_discord_message(monkeypatch):
    """The scoreboard is posted as a single message, which Discord caps at 2000 characters."""
    from agent.outbox import LIMIT

    stats = [sh.RuleStats(r, 250, -0.1234, sb.Arm(r, [-0.2, 0.2, -0.1])) for r in sh.RULES]
    monkeypatch.setattr(sh, "ready", lambda conn: True)
    monkeypatch.setattr(sh, "compare", lambda *a: stats)
    conn = SimpleNamespace(execute=lambda q: SimpleNamespace(fetchone=lambda: (250,)))
    names = ("LLM recommendations", "Rules-only control", "Your actual buys")
    text = sb.render(
        "2026-03",
        sb.Calibration(100, 10, 45, 45),
        [sb.Arm(n, [-0.1234, 0.2] * 100) for n in names],
        -0.1234,
        "1m",
        slots=("2026-04", sb.SlotStats(31, 10, 21, 63, 30, 10, 11, 12)),
        shadow=sh.render(conn, AS_OF),
    )
    assert "3m, 250 reports" in text and "Persistent disagreement" in text
    assert len(text) <= LIMIT, len(text)
