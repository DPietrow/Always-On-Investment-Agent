"""The daily packet (P2.1, project plan 5.6): the only input the generator sees.

For each screened candidate as of report time: structured signals with values and dates, up
to ~8 cited excerpts (chunk ids, source, available_at) marked as **untrusted quoted data**,
position/weight (Phase 6), and applicable memory items (constraints are already applied as
filters). The packet is serialised canonically, hashed and stored in ``agent.packets``, which
makes every run reproducible and replayable.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from dataclasses import asdict, dataclass

import psycopg
from psycopg.types.json import Jsonb

from agent.config import AppConfig
from agent.generate.screen import ScreenResult, screen
from agent.inbox.outlets import is_crypto
from agent.inbox.retrieval import search
from agent.schedule import calendar as cal

# v2: portfolio checks (weights only); v3: independent_sources, pick_eligible; v4: market stories
# v5: crypto news in the market stories; v6: crypto newsletters (CoinDesk) share its limit
# v7: `focus`, the owner's single-stock buy run (the named stock, its screen result and rank)
PACKET_VERSION = 7
FOCUS_TOP = 5  # the top-ranked names shown beside the focus stock's rank
MAX_CANDIDATES = 8
MAX_EXCERPTS = 8
EXCERPT_CHARS = 900
EXCERPT_DAYS = 120
MACRO_SERIES = ("T10Y2Y", "CPIAUCSL", "FEDFUNDS", "ICSA", "RSAFS", "BAMLH0A0HYM2")
# Market synopsis (owner request 2026-12-07): stories from the general news feed and the
# newsletters since the last close, ranked by how many outlets cover them.
STORY_SIM = 0.74  # same story; calibrated on live news (same event >= ~0.74, related ~0.70)
STORY_MIN_CHARS = 120  # shorter chunks are newsletter section labels or bare headlines
MAX_STORIES = 8
MIN_STORIES = 4  # single-outlet stories fill up to this many when few are corroborated
STORY_EXCERPTS = 2
STORY_CHARS = 600
SEED_TYPES = ("market_news", "newsletter", "crypto_news")
# Crypto outlets echo each other and the feed is large: a story only crypto news (the feed or a
# crypto outlet's newsletter, agent.inbox.outlets) tells takes at most this many slots (it still
# corroborates any story); the best covered one wins.
MAX_CRYPTO_STORIES = 1


@dataclass(frozen=True)
class Packet:
    body: dict
    hash: str

    @property
    def excerpts(self) -> dict[str, dict]:
        """Every citable excerpt by cite id: the candidates' and the market stories'."""
        out = {e["cite"]: e for c in self.body["candidates"] for e in c["excerpts"]}
        for s in (self.body.get("market") or {}).get("stories", []):
            for e in s["excerpts"]:
                out.setdefault(e["cite"], e)
        return out

    @property
    def excerpt_ids(self) -> set[str]:
        return set(self.excerpts)


def canonical(body: dict) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def packet_hash(body: dict) -> str:
    return hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def excerpts_for(conn, embedder, r: ScreenResult, as_of: dt.datetime, reranker=None) -> list[dict]:
    """``reranker(query, hits, k)``: optional LLM re-ranking of a larger pool (H12)."""
    from agent.inbox.rerank import POOL

    query = f"{r.name or r.ticker} demand outlook margins risks guidance"
    hits = search(
        conn,
        query,
        embedder.embed_query(query),
        as_of,
        [r.ticker],
        since=as_of - dt.timedelta(days=EXCERPT_DAYS),
        k=POOL if reranker else MAX_EXCERPTS * 2,
    )
    if reranker is not None:
        hits = reranker(query, hits, MAX_EXCERPTS * 2)
    out, seen_clusters = [], set()
    meta = {
        row[0]: row[1:]
        for row in conn.execute(
            "SELECT c.chunk_id, d.source, d.cluster_id, d.trust_tier FROM text.chunks c"
            " JOIN text.documents d USING (doc_id) WHERE c.chunk_id = ANY(%s)",
            ([h.chunk_id for h in hits],),
        )
    }
    for h in hits:
        source, cluster, tier = meta[h.chunk_id]
        key = cluster or -h.doc_id
        if key in seen_clusters:
            continue  # one excerpt per duplicate cluster
        seen_clusters.add(key)
        out.append(
            {
                "cite": f"c{h.chunk_id}",
                "chunk_id": h.chunk_id,
                "doc_type": h.doc_type,
                "source": source,
                "header": h.header,
                "available_at": h.available_at.isoformat(),
                "cluster_id": cluster or h.doc_id,
                "trust_tier": tier,
                "untrusted": True,
                "text": _clean(h.body)[:EXCERPT_CHARS],
            }
        )
        if len(out) >= MAX_EXCERPTS:
            break
    return out


def macro_snapshot(conn, as_of: dt.datetime) -> list[dict]:
    out = []
    for sid in MACRO_SERIES:
        row = conn.execute(
            """SELECT obs_date, value FROM core.macro_obs
               WHERE series_id = %s AND available_at <= %s
               ORDER BY obs_date DESC, realtime_start DESC LIMIT 1""",
            (sid, as_of),
        ).fetchone()
        if row:
            out.append({"series_id": sid, "obs_date": row[0].isoformat(), "value": float(row[1])})
    return out


def benchmark_moves(conn, tickers, as_of: dt.datetime) -> list[dict]:
    out = []
    for t in tickers:
        rows = conn.execute(
            "SELECT date, close FROM core.prices_daily WHERE ticker=%s AND available_at <= %s"
            " ORDER BY date DESC LIMIT 21",
            (t, as_of),
        ).fetchall()
        if len(rows) < 2:
            continue
        closes = [float(c) for _, c in rows]

        def chg(n, closes=closes):
            return round(closes[0] / closes[n] - 1, 4) if len(closes) > n else None

        out.append(
            {
                "ticker": t,
                "date": rows[0][0].isoformat(),
                "close": closes[0],
                "chg_1d": chg(1),
                "chg_5d": chg(5),
                "chg_20d": chg(20),
            }
        )
    return out


def watchlist_events(conn, tickers, as_of: dt.datetime) -> list[dict]:
    rows = conn.execute(
        """
        SELECT ticker, event_type, event_date, payload FROM core.events
        WHERE ticker = ANY(%s) AND available_at <= %s
          AND ((event_type = 'earnings' AND event_date BETWEEN %s::date AND %s::date + 14)
               OR (event_type = '8-K' AND event_date >= %s::date - 3))
        ORDER BY event_date, ticker
        """,
        (list(tickers), as_of, as_of, as_of, as_of),
    ).fetchall()
    events = [
        {
            "ticker": t,
            "type": e,
            "date": d.isoformat(),
            "detail": (p or {}).get("items") or (p or {}).get("hour"),
        }
        for t, e, d, p in rows
    ]
    insiders = conn.execute(
        """SELECT ticker, insider, role, txn_date, code, shares, price FROM core.insider_txns
           WHERE ticker = ANY(%s) AND available_at <= %s AND available_at > %s - interval '7 days'
             AND code IN ('P', 'S') ORDER BY txn_date, ticker""",
        (list(tickers), as_of, as_of),
    ).fetchall()
    events += [
        {
            "ticker": t,
            "type": "insider",
            "date": d.isoformat(),
            "detail": f"{name} ({role or 'insider'}) {code} {float(sh or 0):,.0f} sh"
            f" @ {float(px or 0):.2f}",
        }
        for t, name, role, d, code, sh, px in insiders
    ]
    return events


def newsletters(conn, as_of: dt.datetime) -> list[dict]:
    rows = conn.execute(
        """SELECT doc_id, source, title, available_at FROM text.documents
           WHERE doc_type = 'newsletter' AND available_at <= %s
             AND available_at > %s - interval '24 hours' ORDER BY available_at""",
        (as_of, as_of),
    ).fetchall()
    return [
        {"doc_id": i, "source": s.removeprefix("gmail:"), "title": t, "available_at": a.isoformat()}
        for i, s, t, a in rows
    ]


def market_since(run_date: dt.date, as_of: dt.datetime) -> dt.datetime:
    """Start of the synopsis window: the previous close (Friday's on a Monday), at least 24h."""
    return min(as_of - dt.timedelta(hours=24), cal.market_close(cal.previous_trading_day(run_date)))


STORY_POOL = """
WITH pool AS (
    SELECT c.chunk_id, c.embedding, c.header, c.body, d.doc_id, d.doc_type, d.source,
           d.available_at, d.cluster_id, d.trust_tier
    FROM text.chunks c JOIN text.documents d USING (doc_id)
    WHERE d.available_at > %(since)s AND d.available_at <= %(as_of)s
      AND d.doc_type IN ('market_news', 'newsletter', 'crypto_news', 'news')
      AND c.embedding IS NOT NULL AND length(c.body) >= %(min_chars)s
)
"""
STORY_CHUNKS = (
    STORY_POOL
    + """
SELECT chunk_id, doc_type, source, header, body, available_at,
       coalesce(cluster_id, doc_id), trust_tier
FROM pool
"""
)
STORY_PAIRS = (
    STORY_POOL
    + """
SELECT s.chunk_id, o.chunk_id
FROM pool s JOIN pool o ON o.doc_id <> s.doc_id AND (s.embedding <=> o.embedding) < 1 - %(sim)s
WHERE s.doc_type = ANY(%(seeds)s)
"""
)


def market_stories(conn, as_of: dt.datetime, since: dt.datetime) -> list[dict]:
    """The day's biggest market stories, for the synopsis.

    Seeds are chunks of the general news feed, the crypto feed and the newsletters in the
    window (at most MAX_CRYPTO_STORIES stories told by crypto news alone, CoinDesk's
    newsletters included). Two chunks
    tell the same story when their embeddings are within STORY_SIM; a story's weight is the
    number of distinct outlets telling it. Company news in the window corroborates a story (and
    can supply its second excerpt) but never starts one. Greedy leader grouping: the
    most-covered seed starts a story and takes its same-story seeds. Stories covered by two or
    more outlets come first; single-outlet ones fill up to MIN_STORIES. Each story keeps up to
    STORY_EXCERPTS excerpts, one per outlet."""
    params = {
        "since": since,
        "as_of": as_of,
        "min_chars": STORY_MIN_CHARS,
        "seeds": list(SEED_TYPES),
        "sim": STORY_SIM,
    }
    keys = ("chunk_id", "doc_type", "source", "header", "body", "available_at", "cluster_id")
    info = {
        row[0]: {**dict(zip(keys, row, strict=False)), "trust_tier": row[7]}
        for row in conn.execute(STORY_CHUNKS, params).fetchall()
    }
    near: dict[int, set[int]] = {c: set() for c in info}
    for a, b in conn.execute(STORY_PAIRS, params).fetchall():
        near[a].add(b)
    seeds = {c: i for c, i in info.items() if i["doc_type"] in SEED_TYPES}
    outlets = {c: {info[c]["source"]} | {info[o]["source"] for o in near[c]} for c in seeds}

    def rank(c: int) -> tuple:  # most outlets, then newest
        return (-len(outlets[c]), -info[c]["available_at"].timestamp(), c)

    def newest(c: int) -> tuple:
        return (-info[c]["available_at"].timestamp(), c)

    taken: set[int] = set()
    stories = []
    crypto_only = 0
    for lead in sorted(seeds, key=rank):
        if lead in taken:
            continue
        members = [
            lead,
            *sorted((c for c in near[lead] if c in seeds and c not in taken), key=rank),
        ]
        if all(is_crypto(info[m]["doc_type"], info[m]["source"]) for m in members):
            if crypto_only >= MAX_CRYPTO_STORIES:
                continue
            crypto_only += 1
        taken.update(members)
        told_by = set().union(*(outlets[m] for m in members))
        corroborating = sorted((c for c in near[lead] if c not in seeds), key=newest)
        picked, seen = [], set()
        for c in [*members, *corroborating]:  # one excerpt per outlet
            if info[c]["source"] in seen:
                continue
            seen.add(info[c]["source"])
            picked.append(info[c])
            if len(picked) >= STORY_EXCERPTS:
                break
        stories.append((len(told_by), info[lead]["available_at"], picked))
    corroborated = [s for s in stories if s[0] >= 2]
    single = [s for s in stories if s[0] < 2]
    chosen = (corroborated + single[: max(0, MIN_STORIES - len(corroborated))])[:MAX_STORIES]
    return [
        {
            "outlets": n,
            "excerpts": [
                {
                    "cite": f"c{m['chunk_id']}",
                    "chunk_id": m["chunk_id"],
                    "doc_type": m["doc_type"],
                    "source": m["source"],
                    "header": m["header"],
                    "available_at": m["available_at"].isoformat(),
                    "cluster_id": m["cluster_id"],
                    "trust_tier": m["trust_tier"],
                    "untrusted": True,
                    "text": _clean(m["body"])[:STORY_CHARS],
                }
                for m in picked
            ],
        }
        for n, _, picked in chosen
    ]


def memory(conn) -> dict:
    rows = conn.execute(
        "SELECT item_id, kind, content, structured FROM agent.memory_items"
        " WHERE status = 'active' ORDER BY item_id"
    ).fetchall()
    out: dict[str, list] = {
        "constraints": [],
        "preferences": [],
        "theses": [],
        "open_questions": [],
        # P4.5: constraints with no machine-readable form can't be filters; the report lists
        # them so the owner knows they are notes, not enforced rules.
        "unenforced": [],
    }
    key = {
        "constraint": "constraints",
        "preference": "preferences",
        "thesis": "theses",
        "open_question": "open_questions",
    }
    for i, k, c, structured in rows:
        out[key[k]].append({"item_id": i, "content": c})
        if k == "constraint" and not structured:
            out["unenforced"].append({"item_id": i, "content": c})
    return out


def contribution_context(run_date: dt.date) -> dict:
    expected = cal.contribution_dates_between(run_date, run_date + dt.timedelta(days=40))
    nxt = expected[0] if expected else None
    open_window = any(
        e <= run_date <= cal.contribution_window_end(e)
        for e in cal.contribution_dates_between(run_date - dt.timedelta(days=20), run_date)
    )
    return {"next_expected": nxt.isoformat() if nxt else None, "window_open": open_window}


def portfolio_checks(
    conn,
    cfg: AppConfig,
    results: list[ScreenResult],
    as_of: dt.datetime,
    focus: str | None = None,
):
    """P6.4: run the portfolio checks for every screen survivor (and for ``focus``, the
    owner's named stock, even when it fails the screen, so its portfolio fit is still shown).
    Returns (packet context, {ticker: PickCheck}). Context has weights and counts only."""
    from agent.generate.screen import _prices, compute_metrics, daily_returns, weekly_returns
    from agent.portfolio import checks as pchk

    spy = weekly_returns(
        daily_returns(_prices(conn, "SPY", as_of, (as_of - dt.timedelta(days=800)).date()))
    )

    def beta_of(t: str) -> float | None:
        return compute_metrics(conn, t, spy, as_of).beta

    alias = cfg.broker.taxable_alias if getattr(cfg, "broker", None) else "taxable"
    port = pchk.load_portfolio(conn, alias, as_of, beta_of, cfg.policy.fallback_contribution_usd)
    size = pchk.sizing(port.cash, cfg.policy)
    out = {}
    for r in results:
        if not r.passed and r.ticker != focus:
            continue
        cand = pchk.Candidate(r.ticker, r.sector_etf, r.sic, r.metrics.beta)
        flag = pchk.wash_sale_flag(conn, alias, r.ticker, as_of)
        out[r.ticker] = pchk.check_pick(port, cand, size.per_position, cfg.policy, flag)
    total = port.total
    ctx = {
        "snapshot": port.as_of.isoformat() if port.as_of else None,
        "cash_source": "fallback assumption" if port.cash_is_fallback else "broker sync",
        "cash_weight": round(port.cash / total, 4)
        if total > 0 and not port.cash_is_fallback
        else None,
        "names_this_period": size.max_names,
        "no_cash": size.no_cash,
        "holdings_weights": {
            t: round(h.value / total, 4)
            for t, h in sorted(port.holdings.items(), key=lambda kv: -kv[1].value)
        }
        if total > 0 and not port.cash_is_fallback
        else {},
    }
    return ctx, out


def one_per_company(
    ranked: list[ScreenResult], watchlist: set[str], checks: dict
) -> list[ScreenResult]:
    """Share classes of one company (same CIK: GOOG / GOOGL, BRK-A / BRK-B) take a single
    candidate slot. The class kept: the one already held, else the one on the watchlist, else
    the best-ranked. Order otherwise unchanged."""

    def held(r: ScreenResult) -> bool:
        pc = checks.get(r.ticker)
        return bool(pc is not None and getattr(pc, "add_to_existing", False))

    groups: dict[int, list[tuple[int, ScreenResult]]] = {}
    for n, r in enumerate(ranked):
        if r.cik is not None:
            groups.setdefault(r.cik, []).append((n, r))
    keep = {
        cik: max(g, key=lambda nr: (held(nr[1]), nr[1].ticker in watchlist, -nr[0]))[1]
        for cik, g in groups.items()
    }
    out, seen = [], set()
    for r in ranked:
        if r.cik is None:
            out.append(r)
        elif r.cik not in seen:  # the company keeps its best-ranked class's place
            seen.add(r.cik)
            out.append(keep[r.cik])
    return out


def build_packet(
    conn: psycopg.Connection,
    cfg: AppConfig,
    embedder,
    as_of: dt.datetime,
    run_date: dt.date,
    reranker=None,
    focus: str | None = None,
) -> Packet:
    """``focus``: the owner's single-stock run (owner request 2026-12-16). The whole universe
    is still screened and ranked, so the named stock gets its real rank, but it is the only
    candidate, whether or not it passes; the policy's limits still decide if it can be a pick
    (its screen result is in the packet and Layer 1 rejects a pick that failed it)."""
    from agent.inbox.discovery import expand

    universe = expand(
        conn, cfg.universe.tickers, as_of, getattr(cfg.universe, "discovery_top_n", None)
    )
    if focus and focus not in universe:
        universe = [*universe, focus]
    results = screen(conn, universe, as_of, cfg.policy)
    port_ctx, checks_by_ticker = portfolio_checks(conn, cfg, results, as_of, focus)
    for r in results:  # P6.4: concentration / portfolio-beta limits exclude a candidate too
        pc = checks_by_ticker.get(r.ticker)
        if pc is not None and not pc.passed and (r.passed or r.ticker == focus):
            r.passed, r.reasons = False, [*r.reasons, *pc.reasons]
    ranked = one_per_company(
        [r for r in results if r.passed], set(cfg.universe.tickers), checks_by_ticker
    )
    passed = ranked[:MAX_CANDIDATES]
    focus_body = None
    if focus:
        hit = next((r for r in results if r.ticker == focus), None)
        if hit is None:
            raise ValueError(f"{focus} is not an operating company with a profile")
        same = [
            n
            for n, r in enumerate(ranked, 1)
            if r.ticker == focus or (hit.cik is not None and r.cik == hit.cik)
        ]
        focus_body = {
            "ticker": focus,
            "passed": hit.passed,
            "reasons": hit.reasons,
            "score": hit.score if hit.passed else None,
            "rank": same[0] if same and hit.passed else None,
            "ranked": len(ranked),
            "scheduled_slots": MAX_CANDIDATES,
            "top": [{"ticker": r.ticker, "score": r.score} for r in ranked[:FOCUS_TOP]],
        }
        passed = [hit]
    candidates = []
    for r in passed:
        excerpts = excerpts_for(conn, embedder, r, as_of, reranker)
        sources = len({e["cluster_id"] for e in excerpts})
        candidates.append(
            {
                "ticker": r.ticker,
                "name": r.name,
                "sector_etf": r.sector_etf,
                "metrics": asdict(r.metrics),
                "score": r.score,
                "signals": r.signals,
                "excerpts": excerpts,
                # a pick needs >= 2 independent sources (clusters); computed here, not by the LLM
                "independent_sources": sources,
                "pick_eligible": sources >= 2 and r.passed,
                # weights in the taxable account after a typical-size pick (never dollars)
                "position": checks_by_ticker[r.ticker].for_packet()
                if r.ticker in checks_by_ticker
                else None,
            }
        )
    if focus_body:  # the named stock may have failed the screen: say so beside its evidence
        candidates[0]["screen_passed"] = focus_body["passed"]
        candidates[0]["screen_reasons"] = focus_body["reasons"]
    body = {
        "version": PACKET_VERSION,
        "as_of": as_of.isoformat(),
        "run_date": run_date.isoformat(),
        "policy": cfg.policy.model_dump(mode="json"),
        "macro": macro_snapshot(conn, as_of),
        "market": {
            "since": (since := market_since(run_date, as_of)).isoformat(),
            "stories": market_stories(conn, as_of, since),
        },
        "benchmarks": benchmark_moves(conn, cfg.universe.benchmarks, as_of),
        "candidates": candidates,
        "excluded": [
            {"ticker": r.ticker, "reasons": r.reasons}
            for r in results
            if not r.passed and r.ticker != focus
        ],
        "events": watchlist_events(conn, cfg.universe.tickers, as_of),
        "newsletters": newsletters(conn, as_of),
        "memory": memory(conn),
        "contribution": contribution_context(run_date),
        "portfolio": port_ctx,
    }
    if focus_body:
        body["focus"] = focus_body
    return Packet(body, packet_hash(body))


def store_packet(conn: psycopg.Connection, packet: Packet, created_at: dt.datetime) -> None:
    conn.execute(
        "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (packet_hash) DO NOTHING",
        (
            packet.hash,
            packet.body["run_date"],
            packet.body["as_of"],
            Jsonb(packet.body),
            created_at,
        ),
    )
