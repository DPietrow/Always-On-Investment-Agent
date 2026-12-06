"""P6.4: boundary tests (just under / at / just over) for every volatility and concentration
limit, plus overlap, cash sizing and the wash-sale flag. Limits are inclusive."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.config import PolicyConfig
from agent.generate.screen import Metrics, hard_limit_reasons
from agent.portfolio import checks as pc

NOW = at_et(dt.date(2026, 3, 13), 7)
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
LOOSE = POLICY.model_copy(update={"single_stock_cap": 1.0, "portfolio_beta_cap": 5.0})
D = 0.001  # "just" under/over


def port(cash=10_000.0, **holdings):
    return pc.Portfolio({t: pc.Holding(t, *h) for t, h in holdings.items()}, cash, NOW)


def cand(ticker="NEW", etf=None, sic=None, beta=1.0):
    return pc.Candidate(ticker, etf, sic, beta)


@pytest.mark.parametrize(("beta", "ok"), [(1.4 - D, True), (1.4, True), (1.4 + D, False)])
def test_beta_cap(beta, ok):
    assert (hard_limit_reasons(Metrics(beta, 0.2, 0, 0, 500), POLICY) == []) is ok


@pytest.mark.parametrize(("vol", "ok"), [(0.45 - D, True), (0.45, True), (0.45 + D, False)])
def test_vol_cap(vol, ok):
    assert (hard_limit_reasons(Metrics(1.0, vol, 0, 0, 500), POLICY) == []) is ok


def test_missing_history_fails_closed():
    assert hard_limit_reasons(Metrics(None, 0.2, 0, 0, 10), POLICY)


@pytest.mark.parametrize(("amount", "ok"), [(999, True), (1000, True), (1001, False)])
def test_single_stock_cap(amount, ok):
    r = pc.check_pick(port(), cand(), amount, POLICY)
    assert r.passed is ok and r.weight_after == pytest.approx(amount / 10_000)


@pytest.mark.parametrize(("amount", "ok"), [(999, True), (1000, True), (1001, False)])
def test_tech_sector_cap(amount, ok):
    p = port(cash=7000, XLKCO=(3000, None, "XLK", 7372, 1.0))
    r = pc.check_pick(p, cand(etf="SMH"), amount, LOOSE)  # XLK and SMH both count as tech
    assert r.passed is ok, r.reasons
    assert any("technology" in x for x in r.reasons) is not ok


def test_non_tech_candidate_ignores_tech_cap():
    p = port(cash=5000, XLKCO=(5000, None, "XLK", 7372, 1.0))  # already 50% tech
    assert pc.check_pick(p, cand(etf="XLE"), 500, LOOSE).passed


@pytest.mark.parametrize(("amount", "ok"), [(999, True), (1000, True), (1001, False)])
def test_sub_industry_cap(amount, ok):
    p = port(cash=9000, SEMI=(1000, None, None, 3674, 1.0))
    r = pc.check_pick(p, cand(sic=3674), amount, LOOSE)
    assert r.passed is ok and any("sub-industry" in x for x in r.reasons) is not ok


@pytest.mark.parametrize(("cbeta", "ok"), [(1.4 - 0.01, True), (1.4, True), (1.4 + 0.01, False)])
def test_portfolio_beta_cap(cbeta, ok):
    # 9,000 at beta b + 1,000 at beta 1.4 over 10,000 = exactly 1.15 at the cap
    b = (1.15 * 10_000 - 1.4 * 1000) / 9000
    p = port(cash=1000, OLD=(9000, None, None, None, b))
    r = pc.check_pick(p, cand(beta=cbeta), 1000, POLICY.model_copy(update={"single_stock_cap": 1}))
    assert r.passed is ok and r.portfolio_beta_after == pytest.approx(1.15 + (cbeta - 1.4) / 10)


def test_unknown_beta_is_assumed_one_and_stated():
    r = pc.check_pick(
        port(cash=9000, ETF=(1000, None, None, None, None)), cand(beta=None), 500, POLICY
    )
    assert len(r.assumptions) == 2 and r.passed


def test_overlap_add_to_existing_with_gain():
    r = pc.check_pick(port(cash=9500, NEW=(500, 400, None, None, 1.0)), cand(), 500, POLICY)
    assert r.add_to_existing and r.gain_vs_basis == pytest.approx(0.25)
    assert r.weight_now == pytest.approx(0.05) and r.weight_after == pytest.approx(0.10)
    assert "500" not in str(r.for_packet())  # weights only: no dollars for the LLM


def test_no_snapshot_skips_weights_with_assumption():
    p = pc.Portfolio({}, 2500, None, cash_is_fallback=True)
    r = pc.check_pick(p, cand(), 833, POLICY)
    assert r.passed and "no broker snapshot" in r.assumptions[0]


@pytest.mark.parametrize(
    ("cash", "names", "no_cash"),
    [
        (499, 0, True),
        (500, 1, False),
        (999, 1, False),
        (1000, 2, False),
        (1499, 2, False),
        (1500, 3, False),
        (10_000, 3, False),
    ],
)
def test_sizing(cash, names, no_cash):
    s = pc.sizing(cash, POLICY)
    assert (s.max_names, s.no_cash) == (names, no_cash)
    if names:
        assert s.per_position >= POLICY.min_position_usd


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.broker_positions, core.broker_txns CASCADE")
        c.execute(
            "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity, cost_basis,"
            " market_value, available_at) VALUES (%s, 'taxable', 'EXM', 10, 1000, 900, %s)",
            (at_et(dt.date(2026, 2, 20), 19), at_et(dt.date(2026, 2, 20), 19)),
        )
        yield c
        c.rollback()


def _sell(conn, day, price):
    conn.execute(
        "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
        " quantity, price, available_at) VALUES (%s, 'taxable', %s, 'SELL', 'EXM', -10, %s, %s)",
        (f"t-{day}-{price}", day, price, at_et(day, 19)),
    )


@pytest.mark.db
def test_wash_sale_loss_within_30_days_flags_with_ira_caveat(conn):
    _sell(conn, dt.date(2026, 3, 2), 90)  # avg cost 100 -> loss
    flag = pc.wash_sale_flag(conn, "taxable", "EXM", NOW)
    assert "sold at a loss on 2026-03-02" in flag and "IRAs" in flag and "Not tax advice" in flag


@pytest.mark.db
def test_wash_sale_gain_or_old_sale_no_flag(conn):
    _sell(conn, dt.date(2026, 3, 2), 110)  # gain
    _sell(conn, dt.date(2026, 2, 1), 80)  # loss but > 30 days ago
    assert pc.wash_sale_flag(conn, "taxable", "EXM", NOW) is None


@pytest.mark.db
def test_wash_sale_unknown_basis_still_flags(conn):
    conn.execute("TRUNCATE core.broker_positions")
    _sell(conn, dt.date(2026, 3, 10), 50)
    assert "not verifiable" in pc.wash_sale_flag(conn, "taxable", "EXM", NOW)
