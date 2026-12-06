"""P6.4: portfolio checks for every candidate pick (project plan 1 and 10.3), in code.

* Concentration after the pick: single stock <= 10%, technology (XLK + SMH profiles and those
  ETFs themselves) <= 40%, one sub-industry (same 4-digit SIC) <= 20% of the taxable account.
* Weighted portfolio beta after the pick <= 1.15 (cash has beta 0; a holding with too little
  price history counts as beta 1.0 and is listed as an assumption).
* Overlap: an existing holding becomes "add to existing" with its gain vs cost basis.
* Cash sizing: actual cash from the broker sync (fallback ~$2,500); 1-3 names, >= ~$500 each.
* Possible wash-sale flag: the same ticker sold at a loss in the last 30 days (factual flag,
  not tax advice; IRA purchases aren't synced, so the flag can't see them).

Limits are inclusive ("<="): exactly at a cap passes. The LLM gets weights, never dollars.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import psycopg

from agent.config import PolicyConfig
from agent.inbox.sectors import TECH_ETFS
from agent.portfolio import CASH_TICKER

WASH_DAYS = 30
EPS = 1e-9
IRA_CAVEAT = (
    "Wash-sale rules also count purchases in other accounts such as IRAs, which aren't synced, "
    "so this flag can't see those. Not tax advice."
)


@dataclass
class Holding:
    ticker: str
    value: float
    cost_basis: float | None = None
    sector_etf: str | None = None
    sic: int | None = None
    beta: float | None = None


@dataclass
class Portfolio:
    holdings: dict[str, Holding]
    cash: float
    as_of: dt.datetime | None = None
    cash_is_fallback: bool = False

    @property
    def total(self) -> float:
        return self.cash + sum(h.value for h in self.holdings.values())


@dataclass
class Candidate:
    ticker: str
    sector_etf: str | None
    sic: int | None
    beta: float | None


@dataclass
class PickCheck:
    ticker: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    weight_now: float = 0.0
    weight_after: float = 0.0
    tech_after: float = 0.0
    sub_industry_after: float = 0.0
    portfolio_beta_after: float = 0.0
    add_to_existing: bool = False
    gain_vs_basis: float | None = None
    wash_sale_flag: str | None = None
    assumptions: list[str] = field(default_factory=list)

    def for_packet(self) -> dict:
        """Weights and flags only (no dollar amounts reach the LLM)."""
        r = lambda x: None if x is None else round(x, 4)  # noqa: E731
        return {
            "weight_now": r(self.weight_now),
            "weight_after": r(self.weight_after),
            "tech_weight_after": r(self.tech_after),
            "sub_industry_weight_after": r(self.sub_industry_after),
            "portfolio_beta_after": r(self.portfolio_beta_after),
            "add_to_existing": self.add_to_existing,
            "gain_vs_cost_basis": r(self.gain_vs_basis),
            "wash_sale_flag": self.wash_sale_flag,
            "assumptions": self.assumptions,
        }


def is_tech(sector_etf: str | None, ticker: str | None = None) -> bool:
    return (sector_etf in TECH_ETFS) or (ticker in TECH_ETFS)


@dataclass(frozen=True)
class Sizing:
    cash: float
    max_names: int
    per_position: float
    no_cash: bool


def sizing(cash: float, policy: PolicyConfig) -> Sizing:
    lo, hi = policy.picks_per_period
    affordable = int((cash + EPS) // policy.min_position_usd)
    names = max(0, min(hi, affordable))
    if names == 0:
        return Sizing(cash, 0, policy.min_position_usd, True)
    names = max(names, min(lo, affordable))
    return Sizing(cash, names, cash / names, False)


def check_pick(
    port: Portfolio,
    cand: Candidate,
    amount: float,
    policy: PolicyConfig,
    wash_flag: str | None = None,
) -> PickCheck:
    if port.as_of is None:  # no broker snapshot: holdings unknown, weights can't be computed
        return PickCheck(
            cand.ticker,
            True,
            wash_sale_flag=wash_flag,
            assumptions=["no broker snapshot: concentration and portfolio beta not checked"],
        )
    total = port.total if port.total > 0 else amount
    held = port.holdings.get(cand.ticker)
    pc = PickCheck(cand.ticker, True, weight_now=(held.value / total) if held else 0.0)
    after_value = (held.value if held else 0.0) + amount
    # Buying with cash already in the account: the total stays the same. If the cash isn't
    # there yet (fallback sizing), the deposit raises the total by the amount.
    denom = total if port.cash + EPS >= amount and not port.cash_is_fallback else total + amount
    pc.weight_after = after_value / denom
    tech = sum(h.value for h in port.holdings.values() if is_tech(h.sector_etf, h.ticker))
    pc.tech_after = (tech + (amount if is_tech(cand.sector_etf, cand.ticker) else 0.0)) / denom
    same_sub = sum(
        h.value for h in port.holdings.values() if cand.sic is not None and h.sic == cand.sic
    )
    pc.sub_industry_after = (same_sub + amount) / denom if cand.sic is not None else 0.0
    beta_sum = 0.0
    for h in port.holdings.values():
        b = h.beta
        if b is None:
            b = 1.0
            pc.assumptions.append(f"{h.ticker}: beta unknown, counted as 1.0")
        beta_sum += h.value * b
    cand_beta = cand.beta if cand.beta is not None else 1.0
    if cand.beta is None:
        pc.assumptions.append(f"{cand.ticker}: beta unknown, counted as 1.0")
    pc.portfolio_beta_after = (beta_sum + amount * cand_beta) / denom
    if pc.weight_after > policy.single_stock_cap + EPS:
        pc.reasons.append(
            f"single-stock weight after pick {pc.weight_after:.1%} > {policy.single_stock_cap:.0%}"
        )
    if is_tech(cand.sector_etf, cand.ticker) and pc.tech_after > policy.tech_sector_cap + EPS:
        pc.reasons.append(
            f"technology weight after pick {pc.tech_after:.1%} > {policy.tech_sector_cap:.0%}"
        )
    if cand.sic is not None and pc.sub_industry_after > policy.sub_industry_cap + EPS:
        pc.reasons.append(
            f"sub-industry (SIC {cand.sic}) weight after pick {pc.sub_industry_after:.1%}"
            f" > {policy.sub_industry_cap:.0%}"
        )
    if pc.portfolio_beta_after > policy.portfolio_beta_cap + EPS:
        pc.reasons.append(
            f"portfolio beta after pick {pc.portfolio_beta_after:.2f} > {policy.portfolio_beta_cap}"
        )
    if held:
        pc.add_to_existing = True
        if held.cost_basis:
            pc.gain_vs_basis = held.value / held.cost_basis - 1
    pc.wash_sale_flag = wash_flag
    pc.passed = not pc.reasons
    return pc


def load_portfolio(
    conn: psycopg.Connection, alias: str, as_of: dt.datetime, beta_of, fallback_cash: float
) -> Portfolio:
    """Latest broker snapshot visible at ``as_of``. ``beta_of(ticker) -> float | None``."""
    snap = conn.execute(
        "SELECT max(as_of) FROM core.broker_positions WHERE account_alias = %s"
        " AND available_at <= %s",
        (alias, as_of),
    ).fetchone()[0]
    if snap is None:
        return Portfolio({}, fallback_cash, None, cash_is_fallback=True)
    rows = conn.execute(
        """SELECT b.ticker, b.market_value, b.cost_basis, p.sector_etf, p.sic
           FROM core.broker_positions b LEFT JOIN core.company_profile p USING (ticker)
           WHERE b.account_alias = %s AND b.as_of = %s""",
        (alias, snap),
    ).fetchall()
    holdings, cash = {}, 0.0
    for t, v, basis, etf, sic in rows:
        if t == CASH_TICKER:
            cash += float(v or 0)
            continue
        holdings[t] = Holding(
            t, float(v or 0), None if basis is None else float(basis), etf, sic, beta_of(t)
        )
    return Portfolio(holdings, cash, snap)


def wash_sale_flag(
    conn: psycopg.Connection, alias: str, ticker: str, as_of: dt.datetime
) -> str | None:
    """Flag if the ticker was sold in the last 30 days below its average cost (from the last
    snapshot before the sale). Unknown basis still flags, marked as unverified."""
    since = (as_of - dt.timedelta(days=WASH_DAYS)).date()
    sales = conn.execute(
        """SELECT trade_date, price FROM core.broker_txns WHERE account_alias = %s
           AND ticker = %s AND action = 'SELL' AND trade_date >= %s AND available_at <= %s
           ORDER BY trade_date DESC""",
        (alias, ticker, since, as_of),
    ).fetchall()
    for day, price in sales:
        row = conn.execute(
            """SELECT cost_basis, quantity FROM core.broker_positions WHERE account_alias = %s
               AND ticker = %s AND as_of < %s AND cost_basis IS NOT NULL AND quantity > 0
               ORDER BY as_of DESC LIMIT 1""",
            (alias, ticker, dt.datetime.combine(day, dt.time(), tzinfo=as_of.tzinfo)),
        ).fetchone()
        if row is None or price is None:
            return (
                f"possible wash sale: {ticker} was sold on {day} (loss not verifiable: no "
                f"cost basis on record). {IRA_CAVEAT}"
            )
        avg = float(row[0]) / float(row[1])
        if float(price) < avg:
            return (
                f"possible wash sale: {ticker} was sold at a loss on {day}, within "
                f"{WASH_DAYS} days. {IRA_CAVEAT}"
            )
    return None
