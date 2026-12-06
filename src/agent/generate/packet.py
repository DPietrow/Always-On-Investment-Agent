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
from agent.inbox.retrieval import search
from agent.schedule import calendar as cal

PACKET_VERSION = 1
MAX_CANDIDATES = 8
MAX_EXCERPTS = 8
EXCERPT_CHARS = 900
EXCERPT_DAYS = 120
MACRO_SERIES = ("T10Y2Y", "CPIAUCSL", "FEDFUNDS", "ICSA", "RSAFS", "BAMLH0A0HYM2")


@dataclass(frozen=True)
class Packet:
    body: dict
    hash: str

    @property
    def excerpt_ids(self) -> set[str]:
        return {e["cite"] for c in self.body["candidates"] for e in c["excerpts"]} | {
            e["cite"] for e in self.body.get("market_excerpts", [])
        }


def canonical(body: dict) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def packet_hash(body: dict) -> str:
    return hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def excerpts_for(conn, embedder, r: ScreenResult, as_of: dt.datetime) -> list[dict]:
    query = f"{r.name or r.ticker} demand outlook margins risks guidance"
    hits = search(
        conn,
        query,
        embedder.embed_query(query),
        as_of,
        [r.ticker],
        since=as_of - dt.timedelta(days=EXCERPT_DAYS),
        k=MAX_EXCERPTS * 2,
    )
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


def build_packet(
    conn: psycopg.Connection, cfg: AppConfig, embedder, as_of: dt.datetime, run_date: dt.date
) -> Packet:
    results = screen(conn, cfg.universe.tickers, as_of, cfg.policy)
    passed = [r for r in results if r.passed][:MAX_CANDIDATES]
    candidates = []
    for r in passed:
        candidates.append(
            {
                "ticker": r.ticker,
                "name": r.name,
                "sector_etf": r.sector_etf,
                "metrics": asdict(r.metrics),
                "score": r.score,
                "signals": r.signals,
                "excerpts": excerpts_for(conn, embedder, r, as_of),
                "position": None,  # Phase 6: weight in the taxable account (weights, not dollars)
            }
        )
    body = {
        "version": PACKET_VERSION,
        "as_of": as_of.isoformat(),
        "run_date": run_date.isoformat(),
        "policy": cfg.policy.model_dump(mode="json"),
        "macro": macro_snapshot(conn, as_of),
        "benchmarks": benchmark_moves(conn, cfg.universe.benchmarks, as_of),
        "candidates": candidates,
        "excluded": [{"ticker": r.ticker, "reasons": r.reasons} for r in results if not r.passed],
        "events": watchlist_events(conn, cfg.universe.tickers, as_of),
        "newsletters": newsletters(conn, as_of),
        "memory": memory(conn),
        "contribution": contribution_context(run_date),
    }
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
