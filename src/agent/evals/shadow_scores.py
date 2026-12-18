"""Screen scoring v2 in shadow (owner request 2026-12-18; docs/proposals/2026-12-screen-scoring.md).

For every live daily report, each eligible stock is scored under the rules in use (v1) and the
proposed ones, after the fact: signals and prices are point-in-time, so the run's stored packet
(as_of, policy, exclusions) is enough to rebuild its screen. Nothing here feeds the screen, the
packet, the reports or the picks. Runs in the evaluator's jobs, so it can't delay a report, and
runs that were missed are filled in the next time.

A run is stored only if v1 rebuilt this way equals the scores in its packet; otherwise the
rebuilt universe isn't what the run saw and the comparison would be wrong.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass

import psycopg

from agent.clock import at_et
from agent.config import PolicyConfig
from agent.evals.outcomes import excess_at
from agent.evals.scoreboard import Arm
from agent.generate.packet import MAX_CANDIDATES
from agent.generate.screen import (
    Metrics,
    ScreenResult,
    hard_limit_reasons,
    rank_key,
    score,
    screen,
    sector_tailwinds,
)

# A: no points for themes with no clear direction; B: analyst change scaled by its size;
# C: beta and volatility taper to the hard cap; D: a big earnings miss costs points
RULES: dict[str, frozenset[str]] = {
    "v1": frozenset(),
    "v2": frozenset("ABCD"),
    **{f"v2-{c}": frozenset(c) for c in "ABCD"},
}
UNCLEAR_THEMES = {"tariff-pass-through", "consumer-trade-down", "rate-cuts"}
ANALYST_MIN, ANALYST_FULL = 0.02, 0.10
MISS_PCT, MISS_POINTS = -5.0, -0.5
# Until the fix of 2026-12-16 only the watchlist had signals, so an earlier report would compare
# the rules on inputs that were mostly missing. The first report after it is 2026-12-17's.
SINCE = at_et(dt.date(2026, 12, 17), 0)


def _taper(x: float, edge: float, cap: float) -> float:
    """1 up to ``edge``, falling evenly to 0 at ``cap``."""
    if x <= edge:
        return 1.0
    return max(0.0, (cap - x) / (cap - edge)) if cap > edge else 0.0


def score_with(
    m: Metrics, sigs: list[dict], tailwind: float, p: PolicyConfig, changes: frozenset[str]
) -> float:
    """The v1 score with the given changes. Without any, exactly ``screen.score``."""
    kept = [
        x
        for x in sigs
        if not ("A" in changes and x["type"].removeprefix("theme:") in UNCLEAR_THEMES)
    ]
    s = score(m, kept, tailwind, p)
    by_type = {x["type"]: x["value"] for x in sigs}
    analyst = by_type.get("analyst_sentiment_change", 0)
    if "B" in changes and analyst > 0:
        s += (min(1.0, analyst / ANALYST_FULL) if analyst >= ANALYST_MIN else 0.0) - 1.0
    if "C" in changes:  # inside the preferred zone v1 already gave the full point
        if m.beta is not None and m.beta > p.beta_preferred[1]:
            s += _taper(m.beta, p.beta_preferred[1], p.beta_cap)
        if m.vol is not None and m.vol > p.vol_preferred_max:
            s += _taper(m.vol, p.vol_preferred_max, p.vol_cap)
    if "D" in changes and by_type.get("earnings_surprise", 0) <= MISS_PCT:
        s += MISS_POINTS
    return round(s, 3)


def score_run(conn, cfg, as_of: dt.datetime, body: dict) -> list[tuple] | None:
    """(rules, ticker, score, rank) for one run, or None when v1 doesn't match its packet."""
    from agent.inbox.discovery import expand

    policy = PolicyConfig(**body["policy"])
    in_packet = {c["ticker"]: c["score"] for c in body["candidates"]}
    universe = expand(
        conn, cfg.universe.tickers, as_of, getattr(cfg.universe, "discovery_top_n", None)
    )
    excluded = {e["ticker"] for e in body["excluded"]}  # caps, constraints, portfolio limits
    # membership comes from the packet, not from today's constraints
    eligible = [
        r
        for r in screen(conn, [*universe, *in_packet], as_of, policy)
        if r.ticker not in excluded and not hard_limit_reasons(r.metrics, policy)
    ]
    tailwinds = sector_tailwinds(conn, as_of)
    out = []
    for rules, changes in RULES.items():
        ranked = [
            ScreenResult(
                r.ticker,
                r.name,
                r.sector_etf,
                r.metrics,
                True,
                score=score_with(
                    r.metrics, r.signals, tailwinds.get(r.sector_etf, 0.0), policy, changes
                ),
                cik=r.cik,
            )
            for r in eligible
        ]
        ranked.sort(key=rank_key)
        if rules == "v1":
            rebuilt = {r.ticker: r.score for r in ranked}
            if any(abs(rebuilt.get(t, -99.0) - s) > 1e-6 for t, s in in_packet.items()):
                return None
        seen: set[int] = set()
        n = 0
        for r in ranked:
            first = r.cik is None or r.cik not in seen  # one place per company, as in the packet
            if r.cik is not None:
                seen.add(r.cik)
            n += first
            out.append((rules, r.ticker, r.score, n if first else None))
    return out


def ready(conn) -> bool:
    """False until migration 0029 is applied (jobs run from the working tree)."""
    return conn.execute("SELECT to_regclass('agent.shadow_scores')").fetchone()[0] is not None


def record_missing(
    conn: psycopg.Connection, cfg, now: dt.datetime, since: dt.datetime = SINCE
) -> Counter:
    """Score every live daily report from ``since`` on that has no shadow scores yet."""
    from agent.watchlist import with_watchlist

    out: Counter = Counter()
    if not ready(conn):
        return out
    cfg = with_watchlist(cfg, conn)
    runs = conn.execute(
        "SELECT r.run_id, p.as_of, p.body FROM agent.runs r JOIN agent.packets p"
        " ON p.packet_hash = r.packet_hash WHERE r.mode = 'live' AND r.job_name = 'report'"
        " AND r.created_at >= %s AND r.created_at <= %s"
        " AND NOT EXISTS (SELECT 1 FROM agent.shadow_scores s WHERE s.run_id = r.run_id)"
        " ORDER BY r.run_id",
        (since, now),
    ).fetchall()
    for run_id, as_of, body in runs:
        rows = score_run(conn, cfg, as_of, body)
        if rows is None:
            out["mismatch"] += 1
            continue
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO agent.shadow_scores (run_id, rules, ticker, score, rank)"
                " VALUES (%s, %s, %s, %s, %s)",
                [(run_id, *r) for r in rows],
            )
        conn.commit()
        out["scored"] += 1
    return out


@dataclass
class RuleStats:
    rules: str
    runs: int
    mean: float  # mean over runs of the top names' mean excess return vs SPY
    vs_v1: Arm  # one paired difference per calendar month of runs


def compare(conn, now: dt.datetime, horizon: str, top: int = MAX_CANDIDATES) -> list[RuleStats]:
    """Each rule set's top names against SPY, paired with v1 on the same runs. Daily runs a
    month apart share most of their return window, so the interval is computed over calendar
    months, not over runs (which would look far more certain than it is)."""
    tops: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    posted: dict[int, dt.datetime] = {}
    for run_id, at, rules, ticker in conn.execute(
        "SELECT s.run_id, r.created_at, s.rules, s.ticker FROM agent.shadow_scores s"
        " JOIN agent.runs r USING (run_id) WHERE s.rank <= %s AND r.created_at <= %s"
        " ORDER BY s.run_id, s.rules, s.rank",
        (top, now),
    ).fetchall():
        tops[run_id][rules].append(ticker)
        posted[run_id] = at
    means: dict[str, dict[int, float]] = defaultdict(dict)
    for run_id, by_rules in tops.items():
        names = {t for ts in by_rules.values() for t in ts}
        ex = {t: excess_at(conn, t, posted[run_id], now, horizon) for t in names}
        if any(v is None for v in ex.values()):
            continue  # not resolved yet (or a missing price): the same runs for every rule set
        for rules, ts in by_rules.items():
            means[rules][run_id] = sum(ex[t] for t in ts) / len(ts)
    out = []
    for rules in RULES:
        if not (per_run := means.get(rules)):
            continue
        months: dict[str, list[float]] = defaultdict(list)
        for run_id, v in per_run.items():
            months[f"{posted[run_id]:%Y-%m}"].append(v - means["v1"][run_id])
        diffs = [sum(d) / len(d) for d in months.values()]
        mean = sum(per_run.values()) / len(per_run)
        out.append(RuleStats(rules, len(per_run), mean, Arm(rules, diffs)))
    return out


def render(conn, now: dt.datetime) -> list[str]:
    """Lines for the monthly scoreboard (empty until there are shadow scores)."""
    if not ready(conn):
        return []
    n = conn.execute("SELECT count(DISTINCT run_id) FROM agent.shadow_scores").fetchone()[0]
    if not n:
        return []
    lines = [
        f"**Screen scoring v2 in shadow** (never used for picks; top {MAX_CANDIDATES} names, "
        "excess return vs SPY)"
    ]
    for horizon in ("1m", "3m"):
        stats = compare(conn, now, horizon)
        if not stats:
            if horizon == "1m":
                lines.append(f"- {n} reports scored, none resolved yet")
            continue
        parts = []
        for s in stats:
            if s.rules == "v1":
                parts.append(f"v1 (in use) {s.mean:+.2%}")
                continue
            ci = f" ±{s.vs_v1.ci95:.1%}" if s.vs_v1.ci95 is not None else ""
            parts.append(f"{s.rules} {s.vs_v1.mean:+.2%}{ci} vs v1")
        months = stats[0].vs_v1.n
        lines.append(
            f"- {horizon}, {stats[0].runs} reports over {months} month{'s' if months != 1 else ''}"
            f": {'; '.join(parts)}"
        )
    return lines
