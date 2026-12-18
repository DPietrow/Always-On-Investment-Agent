"""Candidate screen (P2.1): hard limits in code, then scoring with preferred zones.

Hard limits (screened out): beta vs SPY (2-year weekly) above ``policy.beta_cap``; annualised
volatility (1-year daily) above ``policy.vol_cap``; insufficient price history (fail closed);
active owner constraints (memory items). Portfolio limits arrive in Phase 6.

Scoring (v1 weights, documented; changed only via the judge -> owner approval loop):
+1 beta in the preferred zone, +1 volatility in the preferred zone, +1 positive analyst
sentiment change, +0.5 positive earnings surprise, +1 insider net buying, +0.5 x sector macro
tailwind (-1..1), + up to 1 for theme mentions (count / 5).
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np
import psycopg

from agent.config import PolicyConfig
from agent.inbox.sectors import NON_OPERATING_SIC, sector_word_matches

MIN_WEEKS = 52
MIN_DAYS = 200
BETA_WEEKS = 104
VOL_DAYS = 252


@dataclass
class Metrics:
    beta: float | None
    vol: float | None
    ret_20d: float | None
    ret_60d: float | None
    n_days: int


@dataclass
class ScreenResult:
    ticker: str
    name: str | None
    sector_etf: str | None
    metrics: Metrics
    passed: bool
    reasons: list[str] = field(default_factory=list)
    score: float = 0.0
    signals: list[dict] = field(default_factory=list)
    sic: int | None = None
    cik: int | None = None  # same CIK = same company (share classes such as GOOG / GOOGL)


def _prices(conn, ticker, as_of: dt.datetime, since: dt.date):
    return conn.execute(
        "SELECT date, close, div_cash, split_factor FROM core.prices_daily"
        " WHERE ticker = %s AND available_at <= %s AND date >= %s ORDER BY date",
        (ticker, as_of, since),
    ).fetchall()


def daily_returns(rows) -> list[tuple[dt.date, float]]:
    out = []
    for (_, c0, _, _), (d1, c1, div1, split1) in itertools.pairwise(rows):
        if c0 and c1:
            out.append((d1, (float(c1) * float(split1 or 1) + float(div1 or 0)) / float(c0) - 1))
    return out


def weekly_returns(daily: Sequence[tuple[dt.date, float]]) -> dict[tuple[int, int], float]:
    weeks: dict[tuple[int, int], float] = {}
    for d, r in daily:
        key = d.isocalendar()[:2]
        weeks[key] = (1 + weeks.get(key, 0.0)) * (1 + r) - 1
    return weeks


def compute_metrics(conn, ticker: str, spy_weekly: dict, as_of: dt.datetime) -> Metrics:
    rows = _prices(conn, ticker, as_of, (as_of - dt.timedelta(days=BETA_WEEKS * 7 + 14)).date())
    daily = daily_returns(rows)
    beta = vol = None
    weekly = weekly_returns(daily)
    common = sorted(set(weekly) & set(spy_weekly))[-BETA_WEEKS:]
    if len(common) >= MIN_WEEKS:
        x = np.array([spy_weekly[k] for k in common])
        y = np.array([weekly[k] for k in common])
        var = float(np.var(x, ddof=1))
        beta = float(np.cov(x, y, ddof=1)[0, 1] / var) if var > 0 else None
    recent = [r for _, r in daily[-VOL_DAYS:]]
    if len(recent) >= MIN_DAYS:
        vol = float(np.std(recent, ddof=1) * math.sqrt(252))
    closes = [float(r[1]) for r in rows]

    def ret(n):
        if len(daily) < n:
            return None
        return float(np.prod([1 + r for _, r in daily[-n:]]) - 1)

    _ = closes
    return Metrics(_round(beta), _round(vol), _round(ret(20)), _round(ret(60)), len(daily))


def hard_limit_reasons(m: Metrics, policy: PolicyConfig) -> list[str]:
    """Hard caps (inclusive: exactly at a cap passes). Missing history fails closed."""
    if m.beta is None or m.vol is None:
        return ["insufficient price history for beta/volatility"]
    reasons = []
    if m.beta > policy.beta_cap:
        reasons.append(f"beta {m.beta:.2f} above cap {policy.beta_cap}")
    if m.vol > policy.vol_cap:
        reasons.append(f"volatility {m.vol:.0%} above cap {policy.vol_cap:.0%}")
    return reasons


def _round(x: float | None, nd: int = 4) -> float | None:
    return None if x is None else round(x, nd)


def active_constraints(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT item_id, content, structured FROM agent.memory_items"
        " WHERE kind = 'constraint' AND status = 'active' AND structured IS NOT NULL"
        " ORDER BY item_id"
    ).fetchall()
    return [{"item_id": i, "content": c, **s} for i, c, s in rows]


def _constraint_violation(
    c: dict,
    ticker: str,
    sector_etf: str | None,
    sic_desc: str | None,
    m: Metrics,
    sic: int | None = None,
) -> str | None:
    kind, value = c.get("type"), c.get("value")
    if kind == "exclude_ticker" and str(value).upper() == ticker:
        return f"owner constraint #{c['item_id']}: {c['content']}"
    if (
        kind == "exclude_sector"
        and value
        and (
            str(value).upper() == (sector_etf or "")
            or str(value).lower() in (sic_desc or "").lower()
            or sector_word_matches(str(value), sic)
        )
    ):
        return f"owner constraint #{c['item_id']}: {c['content']}"
    if kind == "beta_cap" and m.beta is not None and m.beta > float(value):
        return f"owner constraint #{c['item_id']}: beta {m.beta:.2f} > {value}"
    if kind == "vol_cap" and m.vol is not None and m.vol > float(value):
        return f"owner constraint #{c['item_id']}: volatility {m.vol:.0%} > {value}"
    return None


def latest_signals(conn, ticker: str, as_of: dt.datetime) -> list[dict]:
    rows = conn.execute(
        """
        SELECT DISTINCT ON (signal_type) signal_type, value, as_of FROM agent.signals
        WHERE ticker = %s AND available_at <= %s
          AND as_of > %s - interval '45 days'
        ORDER BY signal_type, as_of DESC
        """,
        (ticker, as_of, as_of),
    ).fetchall()
    return [{"type": t, "value": float(v), "as_of": a.isoformat()} for t, v, a in rows]


def score_parts(
    m: Metrics, sigs: list[dict], sector_tailwind: float, p: PolicyConfig
) -> list[dict]:
    """Every scoring item with the input it read, its rule and the points it gave. ``score``
    is their sum, so an explanation built from these parts can't drift from the score."""
    by_type = {x["type"]: x["value"] for x in sigs}
    lo, hi = p.beta_preferred
    themes = {
        k.removeprefix("theme:"): v for k, v in by_type.items() if k.startswith("theme:") and v
    }

    def part(item: str, value, rule: str, points: float, most: float) -> dict:
        return {"item": item, "input": value, "rule": rule, "points": points, "max": most}

    def positive(item: str, weight: float) -> dict:
        v = by_type.get(item)
        return part(
            item,
            v,
            f"{weight:g} if above 0, whatever the size; otherwise 0 (never negative)",
            weight if (v or 0) > 0 else 0.0,
            weight,
        )

    beta_ok = m.beta is not None and lo <= m.beta <= hi
    vol_ok = m.vol is not None and m.vol <= p.vol_preferred_max
    return [
        part("beta", m.beta, f"1 if between {lo:g} and {hi:g}", float(beta_ok), 1.0),
        part("volatility", m.vol, f"1 if at most {p.vol_preferred_max:g}", float(vol_ok), 1.0),
        positive("analyst_sentiment_change", 1.0),
        positive("earnings_surprise", 0.5),
        positive("insider_net_buying", 1.0),
        part(
            "sector_macro_tailwind",
            sector_tailwind,
            "0.5 x the sector's tailwind (-1 to 1)",
            0.5 * sector_tailwind,
            0.5,
        ),
        part(
            "theme_mentions",
            themes,
            "total mentions / 5, at most 1; counts mentions, good or bad for the company",
            min(1.0, sum(themes.values()) / 5),
            1.0,
        ),
    ]


def score(m: Metrics, sigs: list[dict], sector_tailwind: float, p: PolicyConfig) -> float:
    return round(sum(x["points"] for x in score_parts(m, sigs, sector_tailwind, p)), 3)


def sector_tailwinds(conn, as_of: dt.datetime) -> dict[str, float]:
    rows = conn.execute(
        """SELECT DISTINCT ON (ticker) ticker, value FROM agent.signals
           WHERE signal_type = 'macro_tailwind' AND available_at <= %s
           ORDER BY ticker, as_of DESC""",
        (as_of,),
    ).fetchall()
    return {etf: float(v or 0) for etf, v in rows}


def score_breakdown(
    conn: psycopg.Connection, tickers: Sequence[str], as_of: dt.datetime, policy: PolicyConfig
) -> list[dict]:
    """The score of each ticker as of ``as_of``, item by item, for explaining it (chat).
    Checks the hard caps only: owner constraints and portfolio limits are not read here."""
    spy_rows = _prices(conn, "SPY", as_of, (as_of - dt.timedelta(days=BETA_WEEKS * 7 + 14)).date())
    spy_weekly = weekly_returns(daily_returns(spy_rows))
    tailwinds = sector_tailwinds(conn, as_of)
    out = []
    for t in tickers:
        prof = conn.execute(
            "SELECT sector_etf, sic FROM core.company_profile WHERE ticker = %s", (t,)
        ).fetchone()
        if prof is None or prof[1] in NON_OPERATING_SIC:
            why = "no company profile in the database" if prof is None else "a fund, ETF or trust"
            out.append({"ticker": t, "score": None, "reason": f"not scored: {why}"})
            continue
        m = compute_metrics(conn, t, spy_weekly, as_of)
        parts = score_parts(m, latest_signals(conn, t, as_of), tailwinds.get(prof[0], 0.0), policy)
        reasons = hard_limit_reasons(m, policy)
        out.append(
            {
                "ticker": t,
                # like the screen: a stock over a hard cap is screened out, not scored
                "score": None if reasons else round(sum(x["points"] for x in parts), 3),
                **({"reason": "screened out: " + "; ".join(reasons)} if reasons else {}),
                "parts": parts,
            }
        )
    return out


def screen(
    conn: psycopg.Connection, tickers: Sequence[str], as_of: dt.datetime, policy: PolicyConfig
) -> list[ScreenResult]:
    spy_rows = _prices(conn, "SPY", as_of, (as_of - dt.timedelta(days=BETA_WEEKS * 7 + 14)).date())
    spy_weekly = weekly_returns(daily_returns(spy_rows))
    constraints = active_constraints(conn)
    profiles = {
        t: (n, etf, desc, sic, cik)
        for t, n, etf, desc, sic, cik in conn.execute(
            "SELECT p.ticker, s.name, p.sector_etf, p.sic_description, p.sic, s.cik"
            " FROM core.company_profile p"
            " LEFT JOIN core.securities s USING (ticker) WHERE p.ticker = ANY(%s)",
            (list(tickers),),
        )
    }
    tailwinds = sector_tailwinds(conn, as_of)
    results = []
    for t in sorted(set(tickers)):
        if t not in profiles or profiles[t][3] in NON_OPERATING_SIC:
            continue  # not an operating company (fund/ETF/trust/unknown): never a pick
        name, etf, desc, sic, cik = profiles[t]
        m = compute_metrics(conn, t, spy_weekly, as_of)
        reasons = hard_limit_reasons(m, policy)
        for c in constraints:
            v = _constraint_violation(c, t, etf, desc, m, sic)
            if v:
                reasons.append(v)
        sigs = latest_signals(conn, t, as_of)
        r = ScreenResult(t, name, etf, m, not reasons, reasons, signals=sigs, sic=sic, cik=cik)
        if r.passed:
            r.score = score(m, sigs, tailwinds.get(etf, 0.0), policy)
        results.append(r)
    results.sort(key=rank_key)
    return results


def rank_key(r: ScreenResult) -> tuple:
    """Passed first, then score. Equal scores are common (the score moves in 0.5 steps), so
    ties go to lower volatility, then lower beta (the owner's low-to-mid volatility mandate),
    with the ticker only as a last, deterministic resort."""
    inf = float("inf")
    vol = inf if r.metrics.vol is None else r.metrics.vol
    beta = inf if r.metrics.beta is None else r.metrics.beta
    return (not r.passed, -r.score, vol, beta, r.ticker)
