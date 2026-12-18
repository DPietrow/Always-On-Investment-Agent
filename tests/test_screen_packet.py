"""P2.1: screen hard caps (boundary tests), scoring inputs, constraints and packet determinism."""

import datetime as dt
import math
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.config import PolicyConfig
from agent.generate import screen as scr
from agent.generate.packet import build_packet, store_packet
from agent.inbox.embed import EMBED_DIMS
from agent.schedule import calendar as cal

D = dt.date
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
AS_OF = at_et(D(2026, 3, 13), 18)


def test_returns_with_dividend_and_split():
    rows = [(D(2026, 3, 2), 100, 0, 1), (D(2026, 3, 3), 101, 1, 1), (D(2026, 3, 4), 25.5, 0, 4)]
    r = scr.daily_returns(rows)
    assert r[0][1] == pytest.approx(0.02)  # (101 + 1) / 100 - 1
    assert r[1][1] == pytest.approx(25.5 * 4 / 101 - 1)  # 4:1 split, no false crash


def _metrics(beta, vol):
    return scr.Metrics(beta, vol, 0.0, 0.0, 300)


@pytest.mark.parametrize(
    ("beta", "vol", "passes"),
    [
        (1.39, 0.30, True),
        (1.4, 0.30, True),
        (1.41, 0.30, False),  # beta cap 1.4
        (1.0, 0.449, True),
        (1.0, 0.45, True),
        (1.0, 0.451, False),  # vol cap 45%
        (None, 0.30, False),
        (1.0, None, False),  # insufficient history: fail closed
    ],
)
def test_hard_cap_boundaries(monkeypatch, beta, vol, passes, conn_with_universe):
    monkeypatch.setattr(scr, "compute_metrics", lambda *a, **k: _metrics(beta, vol))
    [r] = [x for x in scr.screen(conn_with_universe, ["EXM"], AS_OF, POLICY) if x.ticker == "EXM"]
    assert r.passed is passes


@pytest.mark.parametrize(
    ("beta", "vol", "expected"),
    [(0.8, 0.35, 2.0), (1.25, 0.36, 1.0), (1.26, 0.20, 1.0), (0.79, 0.50, 0.0)],
)
def test_preferred_zone_scoring(beta, vol, expected):
    assert scr.score(_metrics(beta, vol), [], 0.0, POLICY) == expected


def test_signal_scoring():
    sigs = [
        {"type": "analyst_sentiment_change", "value": 0.1},
        {"type": "insider_net_buying", "value": 1000.0},
        {"type": "earnings_surprise", "value": -2.0},
        {"type": "theme:grid", "value": 10.0},
    ]
    assert scr.score(_metrics(None, None), sigs, -1.0, POLICY) == 1 + 1 - 0.5 + 1


def test_score_parts_explain_the_whole_score():
    """Owner report 2026-12-18: live AAPL and GOOG inputs; the chat misjudged the 2.3 gap."""
    aapl = [
        {"type": "analyst_sentiment_change", "value": 0.0104},
        {"type": "earnings_surprise", "value": 3.6372},
        {"type": "insider_net_buying", "value": -169976572.11},
        {"type": "theme:ai-inference", "value": 2.0},
        {"type": "theme:tariff-pass-through", "value": 30.0},
        {"type": "theme:consumer-trade-down", "value": 0.0},
    ]
    parts = {x["item"]: x for x in scr.score_parts(_metrics(0.965, 0.2522), aapl, 0.0, POLICY)}
    assert {k: x["points"] for k, x in parts.items()} == {
        "beta": 1,
        "volatility": 1,
        "analyst_sentiment_change": 1,
        "earnings_surprise": 0.5,
        "insider_net_buying": 0,
        "sector_macro_tailwind": 0,
        "theme_mentions": 1,
    }
    assert parts["theme_mentions"]["input"] == {"ai-inference": 2.0, "tariff-pass-through": 30.0}
    assert scr.score(_metrics(0.965, 0.2522), aapl, 0.0, POLICY) == 4.5
    goog = [
        {"type": "analyst_sentiment_change", "value": -0.0294},
        {"type": "earnings_surprise", "value": -14.0954},
        {"type": "theme:ai-inference", "value": 1.0},
    ]
    assert scr.score(_metrics(1.2386, 0.3421), goog, 0.0, POLICY) == 2.2


# ---------------------------------------------------------------- DB fixtures


def _price_path(spy_returns, k):
    prices, p = [], 100.0
    for r in spy_returns:
        p *= 1 + k * r
        prices.append(p)
    return prices


@pytest.fixture
def conn_with_universe(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE core.prices_daily, core.securities, core.company_profile,"
            " agent.signals, agent.memory_items, agent.packets, core.broker_positions,"
            " core.broker_txns CASCADE"
        )
        days = cal.trading_days(D(2024, 1, 2), D(2026, 3, 13))
        spy_r = [0.01 * math.sin(i * 0.7) + 0.002 * ((i % 5) - 2) for i in range(len(days))]
        series = {
            "SPY": _price_path(spy_r, 1.0),
            "EXM": _price_path(spy_r, 1.2),
            "HOT": _price_path(spy_r, 1.6),
            "QQQ": _price_path(spy_r, 1.1),
        }
        rows = [
            (t, d, p, at_et(d, 18))
            for t, ps in series.items()
            for d, p in zip(days, ps, strict=True)
        ]
        rows.append(("SHORT", D(2026, 3, 12), 10.0, at_et(D(2026, 3, 12), 18)))
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES (%s, %s, %s, 'test', %s)",
                rows,
            )
        for t, name, sic in [
            ("EXM", "Example Corp", 3674),
            ("HOT", "Hot Corp", 7372),
            ("SHORT", "New Listing", 2834),
        ]:
            c.execute("INSERT INTO core.securities VALUES (%s, 1, %s, %s)", (t, name, AS_OF))
            c.execute(
                "INSERT INTO core.company_profile VALUES (%s, %s, 'x', %s, %s)",
                (t, sic, {3674: "SMH", 7372: "XLK", 2834: "XLV"}[sic], AS_OF),
            )
        yield c
        c.rollback()


@pytest.mark.db
def test_beta_computed_from_prices(conn_with_universe):
    res = {
        r.ticker: r
        for r in scr.screen(conn_with_universe, ["EXM", "HOT", "SHORT", "QQQ"], AS_OF, POLICY)
    }
    assert res["EXM"].metrics.beta == pytest.approx(1.2, abs=1e-3)
    assert res["EXM"].passed
    assert not res["HOT"].passed and "beta 1.60" in res["HOT"].reasons[0]
    assert not res["SHORT"].passed and "insufficient" in res["SHORT"].reasons[0]
    assert "QQQ" not in res  # ETF without a company profile is never a candidate


@pytest.mark.db
@pytest.mark.parametrize(
    ("structured", "excluded"),
    [
        ({"type": "exclude_ticker", "value": "EXM"}, True),
        ({"type": "exclude_sector", "value": "SMH"}, True),
        ({"type": "exclude_sector", "value": "semiconductor stocks"}, True),  # word -> SIC 3674
        ({"type": "exclude_sector", "value": "defense"}, False),
        ({"type": "beta_cap", "value": 1.1}, True),
        ({"type": "beta_cap", "value": 1.3}, False),
    ],
)
def test_active_constraints_filter(conn_with_universe, structured, excluded):
    c = conn_with_universe
    c.execute(
        "INSERT INTO agent.memory_items (kind, content, structured, status, created_at)"
        " VALUES ('constraint', 'owner rule', %s, 'active', %s)",
        (Jsonb(structured), AS_OF),
    )
    c.execute(
        "INSERT INTO agent.memory_items (kind, content, structured, status, created_at)"
        " VALUES ('constraint', 'unconfirmed', %s, 'proposed', %s)",
        (Jsonb({"type": "exclude_ticker", "value": "EXM"}), AS_OF),
    )
    [r] = [x for x in scr.screen(c, ["EXM"], AS_OF, POLICY) if x.ticker == "EXM"]
    assert r.passed is not excluded


class FakeEmbedder:
    def embed_query(self, q):
        return [0.1] * EMBED_DIMS


@pytest.mark.db
def test_packet_is_deterministic_and_point_in_time(conn_with_universe):
    c = conn_with_universe
    cfg = SimpleNamespace(
        universe=SimpleNamespace(tickers=["SPY", "EXM", "HOT"], benchmarks=["SPY"]),
        policy=POLICY,
    )
    p1 = build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13))
    p2 = build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13))
    assert p1.hash == p2.hash
    assert [x["ticker"] for x in p1.body["candidates"]] == ["EXM"]
    assert p1.body["excluded"][0]["ticker"] == "HOT"
    # A fact that became available after as_of must not change the packet.
    c.execute(
        "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
        " VALUES ('SPY', '2026-03-16', 1, 'test', %s)",
        (at_et(D(2026, 3, 16), 18),),
    )
    assert build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13)).hash == p1.hash
    store_packet(c, p1, AS_OF)
    store_packet(c, p1, AS_OF)  # idempotent
    assert c.execute("SELECT count(*) FROM agent.packets").fetchone()[0] == 1


@pytest.mark.db
def test_commodity_trust_with_sec_profile_is_never_a_candidate(conn_with_universe):
    c = conn_with_universe
    c.execute("INSERT INTO core.securities VALUES ('GLDX', 2, 'Gold Trust', %s)", (AS_OF,))
    c.execute(
        "INSERT INTO core.company_profile VALUES ('GLDX', 6221, 'Commodity contracts', NULL, %s)",
        (AS_OF,),
    )
    res = {r.ticker for r in scr.screen(c, ["EXM", "GLDX"], AS_OF, POLICY)}
    assert res == {"EXM"}


# ------------------------------------------------- ranking ties and share classes (2026-12-07)


def _res(t, score, vol, beta, cik=None, passed=True):
    return scr.ScreenResult(
        t, t, None, scr.Metrics(beta, vol, 0, 0, 300), passed, score=score, cik=cik
    )


def test_equal_scores_rank_lower_volatility_first_not_alphabetical():
    rs = [
        _res("AXP", 1.5, 0.30, 1.1),
        _res("JPM", 1.5, 0.20, 1.0),
        _res("BAC", 1.5, 0.20, 0.9),
        _res("ZZZ", 2.0, 0.40, 1.3),
        _res("AAA", 3.0, 0.10, 0.5, passed=False),
    ]
    assert [r.ticker for r in sorted(rs, key=scr.rank_key)] == ["ZZZ", "BAC", "JPM", "AXP", "AAA"]


def test_share_classes_take_one_slot():
    from agent.generate.packet import one_per_company

    ranked = [
        _res("GOOG", 2, 0.3, 1, cik=7),
        _res("GE", 2, 0.3, 1, cik=8),
        _res("GOOGL", 2, 0.3, 1, cik=7),
        _res("NEW", 1, 0.3, 1),
    ]
    # best-ranked class kept, in its place; a ticker without a CIK is never merged
    assert [r.ticker for r in one_per_company(ranked, set(), {})] == ["GOOG", "GE", "NEW"]
    # the watchlist's class wins, in the company's best place
    assert [r.ticker for r in one_per_company(ranked, {"GOOGL"}, {})] == ["GOOGL", "GE", "NEW"]
    # a held class beats the watchlist
    held = {"GOOG": SimpleNamespace(add_to_existing=True)}
    assert one_per_company(ranked, {"GOOGL"}, held)[0].ticker == "GOOG"


def test_generator_prompt_sizes_picks_and_keeps_runners_up():
    from agent.llm import load_prompt

    text = load_prompt("generator").text
    assert "portfolio.names_this_period" in text and "runners-up" in text
    assert "never fewer picks or watch items" in text


# ------------------------------------------- single-stock run (owner request 2026-12-16)


@pytest.mark.db
def test_focus_packet_holds_only_the_named_stock_with_its_screen_and_rank(conn_with_universe):
    c = conn_with_universe
    cfg = SimpleNamespace(
        universe=SimpleNamespace(tickers=["SPY", "EXM", "HOT"], benchmarks=["SPY"]),
        policy=POLICY,
    )
    p = build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13), focus="EXM")
    assert [x["ticker"] for x in p.body["candidates"]] == ["EXM"]
    f = p.body["focus"]
    assert (f["ticker"], f["passed"], f["rank"], f["ranked"]) == ("EXM", True, 1, 1)
    assert f["top"][0]["ticker"] == "EXM" and p.body["candidates"][0]["screen_passed"] is True
    # a stock failing a cap is still analyzed, but marked and never pick-eligible
    hot = build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13), focus="HOT")
    [cand] = hot.body["candidates"]
    assert cand["ticker"] == "HOT" and cand["screen_passed"] is False
    assert cand["pick_eligible"] is False and "beta 1.60" in cand["screen_reasons"][0]
    assert hot.body["focus"]["rank"] is None and hot.body["focus"]["ranked"] == 1
    assert "HOT" not in {e["ticker"] for e in hot.body["excluded"]}
    # a stock outside the configured universe is still screened and ranked
    out = SimpleNamespace(
        universe=SimpleNamespace(tickers=["SPY", "HOT"], benchmarks=["SPY"]), policy=POLICY
    )
    p2 = build_packet(c, out, FakeEmbedder(), AS_OF, D(2026, 3, 13), focus="EXM")
    assert p2.body["focus"]["passed"] and p2.body["focus"]["rank"] == 1
    # the normal run is unchanged: no focus key
    assert "focus" not in build_packet(c, cfg, FakeEmbedder(), AS_OF, D(2026, 3, 13)).body


def test_chat_score_breakdown_matches_the_screen(conn_with_universe, chat_dsn):
    """The chat's tool runs as chat_reader and gives the screen's own score, now or for a run."""
    from agent.chat.tools import ToolContext, ToolError, score_breakdown

    c = conn_with_universe
    for kind, value in (("analyst_sentiment_change", 0.01), ("theme:tariff-pass-through", 4)):
        c.execute(
            "INSERT INTO agent.signals (ticker, signal_type, value, as_of, available_at)"
            " VALUES ('EXM', %s, %s, %s, %s)",
            (kind, value, AS_OF, AS_OF),
        )
    body = {"policy": POLICY.model_dump(mode="json"), "candidates": [{"ticker": "EXM", "score": 9}]}
    c.execute(
        "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
        " VALUES ('brk', %s, %s, %s, %s)",
        (AS_OF.date(), AS_OF - dt.timedelta(hours=1), Jsonb(body), AS_OF),
    )
    run_id = c.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, packet_hash, created_at)"
        " VALUES ('report', %s, 'live', 'brk', %s) RETURNING run_id",
        (AS_OF.date(), AS_OF),
    ).fetchone()[0]
    c.commit()
    ctx = ToolContext(chat_dsn, AS_OF, policy=POLICY)
    screened = {r.ticker: r for r in scr.screen(c, ["EXM", "HOT"], AS_OF, POLICY)}
    out = score_breakdown(ctx, ["$exm", "HOT", "NOPE"])
    exm, hot, nope = out["stocks"]
    assert exm["score"] == screened["EXM"].score == round(sum(x["points"] for x in exm["parts"]), 3)
    assert not screened["HOT"].passed and hot["score"] is None and "above cap" in hot["reason"]
    assert nope["score"] is None and "no company profile" in nope["reason"]
    assert "gap" not in out
    # as the run saw it: the signals arrived an hour later, so they earn nothing there
    then = score_breakdown(ctx, ["EXM"], run_id=run_id)["stocks"][0]
    assert then["score"] == pytest.approx(exm["score"] - 1.8) and then["score_in_run"] == 9
    gap = score_breakdown(ctx, ["EXM", "EXM"])  # one stock named twice: nothing to compare
    assert len(gap["stocks"]) == 1 and "gap" not in gap
    for tickers, run in (([], None), (["not a ticker"], None), (["EXM"], run_id + 999)):
        with pytest.raises(ToolError):
            score_breakdown(ctx, tickers, run_id=run)
    with pytest.raises(ToolError, match="unavailable"):
        score_breakdown(ToolContext(chat_dsn, AS_OF), ["EXM"])
