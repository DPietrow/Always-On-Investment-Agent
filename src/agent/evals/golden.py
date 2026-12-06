"""Golden sets for retrieval and tagging (P1.11, gate H12).

Exports go to the private data folder (``%USERPROFILE%\\.investment-agent\\labels``) because
they contain real content; the owner fills in the label column, then ``agent eval retrieval``
and ``agent eval tagging`` compute recall@8 and tagging precision.
"""

from __future__ import annotations

import csv
import datetime as dt
import random
import re
from collections.abc import Sequence
from pathlib import Path

import psycopg

from agent.inbox.retrieval import search

RETRIEVAL_FILE = "retrieval_candidates.csv"
TAGGING_FILE = "tagging_sample.csv"
QUERY_TEMPLATES = (
    "What did {t} management say about demand and the outlook?",
    "What are the main risk factors for {t}?",
    "How are {t} margins and pricing trending?",
)
THEME_QUERIES = (
    "Which companies benefit from data center electricity demand and grid power shortages?",
    "Where is AI data center capital spending heading?",
    "How are tariffs affecting costs and prices?",
    "What are companies saying about consumer spending weakness?",
    "Interest rate cuts and their effect on financing and valuations",
)


def golden_queries(conn: psycopg.Connection, n: int = 20) -> list[dict]:
    """Theme queries plus one distinct question per company: operating companies (SEC profile,
    no trusts or funds) with filings or transcripts, spread across sectors round-robin, the
    question type rotating. (The first version cycled 3 tickers and repeated questions.)"""
    from agent.inbox.sectors import NON_OPERATING_SIC

    rows = conn.execute(
        """
        SELECT t.ticker, coalesce(p.sector_etf, '?'), count(*)
        FROM text.doc_tickers t JOIN text.documents d USING (doc_id)
        JOIN core.company_profile p ON p.ticker = t.ticker
        WHERE d.doc_type IN ('transcript', '10-K', '10-Q') AND t.relevance >= 0.8
          AND NOT (p.sic = ANY(%s))
        GROUP BY t.ticker, p.sector_etf ORDER BY count(*) DESC, t.ticker
        """,
        (list(NON_OPERATING_SIC),),
    ).fetchall()
    by_sector: dict[str, list[str]] = {}
    for t, sector, _ in rows:
        by_sector.setdefault(sector, []).append(t)
    picked: list[str] = []
    while len(picked) < n - len(THEME_QUERIES) and any(by_sector.values()):
        for sector in sorted(by_sector):
            if by_sector[sector] and len(picked) < n - len(THEME_QUERIES):
                picked.append(by_sector[sector].pop(0))
    queries = [{"query": q, "tickers": None} for q in THEME_QUERIES]
    for i, t in enumerate(picked):
        template = QUERY_TEMPLATES[i % len(QUERY_TEMPLATES)]
        queries.append({"query": template.format(t=t), "tickers": [t]})
    return queries[:n]


def export_retrieval_candidates(
    conn, embedder, as_of: dt.datetime, out_dir: Path, n_queries: int = 20, per_query: int = 20
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / RETRIEVAL_FILE
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "query_id",
                "query",
                "tickers",
                "rank",
                "chunk_id",
                "header",
                "snippet",
                "relevant (y/n)",
            ]
        )
        for qi, q in enumerate(golden_queries(conn, n_queries)):
            hits = search(
                conn,
                q["query"],
                embedder.embed_query(q["query"]),
                as_of,
                q["tickers"],
                k=per_query,
                pool=max(per_query * 3, 50),
            )
            for rank, h in enumerate(hits, 1):
                snippet = re.sub(r"\s+", " ", h.body)[:400]
                w.writerow(
                    [
                        qi,
                        q["query"],
                        ",".join(q["tickers"] or []),
                        rank,
                        h.chunk_id,
                        h.header,
                        snippet,
                        "",
                    ]
                )
    return path


def export_tagging_sample(conn, out_dir: Path, n: int = 100, seed: int = 7) -> Path:
    """Random sample of tagged (document, ticker) pairs with a snippet around the mention."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        """
        SELECT d.doc_id, d.doc_type, d.title, t.ticker, t.relevance, s.name,
               string_agg(c.body, ' ' ORDER BY c.seq) AS body
        FROM text.doc_tickers t
        JOIN text.documents d USING (doc_id)
        JOIN text.chunks c USING (doc_id)
        LEFT JOIN core.securities s ON s.ticker = t.ticker
        WHERE d.doc_type IN ('newsletter', 'news', 'transcript') AND t.relevance >= 0.8
        GROUP BY d.doc_id, d.doc_type, d.title, t.ticker, t.relevance, s.name
        """
    ).fetchall()
    rng = random.Random(seed)  # noqa: S311 - reproducible sampling, not security
    sample = rng.sample(rows, min(n, len(rows)))
    path = out_dir / TAGGING_FILE
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "doc_id",
                "doc_type",
                "title",
                "ticker",
                "company",
                "method",
                "snippet",
                "correct (y/n)",
            ]
        )
        for doc_id, doc_type, title, ticker, rel, name, body in sample:
            w.writerow(
                [
                    doc_id,
                    doc_type,
                    title,
                    ticker,
                    name or "",
                    _method(rel),
                    _snippet(body or "", ticker, name),
                    "",
                ]
            )
    return path


def _method(relevance: float) -> str:
    return {
        1.0: "source/strong",
        0.9: "name",
        0.8: "bare ticker",
        0.7: "llm",
        0.3: "feed-only",
    }.get(round(float(relevance), 1), str(relevance))


def _snippet(body: str, ticker: str, name: str | None, width: int = 400) -> str:
    text = re.sub(r"\s+", " ", body)
    needles = [ticker] + ([name.split()[0]] if name else [])
    for needle in needles:
        m = re.search(rf"\b{re.escape(needle)}\b", text, re.I)
        if m:
            return text[max(0, m.start() - width) : m.end() + width]
    return text[: 2 * width]


# ------------------------------------------------------------------------ metrics


def _yes(v: str) -> bool:
    return v.strip().lower() in ("y", "yes", "1", "true", "x")


FAIR_SEARCH = 60  # search depth when collecting the owner-judged passages for a question
FAIR_POOL = 20  # judged passages handed to the re-ranker (the sheet has 20 per question)
# Owner decision (H12, 2026-12-06, final): achievable recall@8 >= 0.70 with the re-ranker on the
# fair metric, scored as the mean of RECALL_RUNS runs. The plan's 0.80 was set before measuring;
# owner/model relevance agreement (kappa 0.28) puts these gaps within the labelling noise.
# History: 0.75, then 0.74 on two favourable runs (0.745, 0.755); 13 runs on 2026-12-06
# averaged ~0.72 (range 0.69-0.75), so single runs flipped around any bar near the mean.
RECALL_BAR = 0.70
RECALL_RUNS = 3  # the re-ranker is not deterministic: average out run-to-run swings


def recall_at_k(
    conn, embedder, as_of: dt.datetime, labels: Path, k: int = 8, reranker=None
) -> float:
    """Achievable recall@k (owner decision 2026-12-06): of the relevant passages a top-k could
    hold (at most k per question), the share that is in the top k. Plain recall@k is capped
    below 1 when a question has more than k relevant passages (18 of 20 for one question).
    ``reranker(query, hits, k)``: optional re-ranking of a larger pool."""
    by_query: dict[str, dict] = {}
    with labels.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            q = by_query.setdefault(
                row["query"], {"tickers": row["tickers"], "relevant": set(), "labelled": set()}
            )
            q["labelled"].add(int(row["chunk_id"]))
            if _yes(row["relevant (y/n)"]):
                q["relevant"].add(int(row["chunk_id"]))
    found = possible = 0
    for query, q in by_query.items():
        if not q["relevant"]:
            continue
        tickers = q["tickers"].split(",") if q["tickers"] else None
        vec = embedder.embed_query(query)
        # The owner's "fair" metric (H12, 2026-12-06): rank only passages the owner judged,
        # so an unlabelled passage (relevant or not) can't count against the search
        pool = [
            h
            for h in search(conn, query, vec, as_of, tickers, k=FAIR_SEARCH)
            if h.chunk_id in q["labelled"]
        ][:FAIR_POOL]
        hits = pool[:k] if reranker is None else reranker(query, pool, k)
        found += len(q["relevant"] & {h.chunk_id for h in hits})
        possible += min(k, len(q["relevant"]))
    if possible == 0:
        raise ValueError("no relevant chunks labeled")
    return found / possible


def tagging_precision(labels: Path) -> tuple[float, int]:
    with labels.open(encoding="utf-8") as fh:
        marks = [r["correct (y/n)"] for r in csv.DictReader(fh) if r["correct (y/n)"].strip()]
    if not marks:
        raise ValueError("no tagging labels filled in")
    return sum(_yes(m) for m in marks) / len(marks), len(marks)


def labels_dir() -> Path:
    from agent.config import agent_home

    return agent_home() / "labels"


def write_queries_preview(queries: Sequence[dict]) -> str:
    return "\n".join(f"{i}: {q['query']}" for i, q in enumerate(queries))


ADJUDICATED = "adjudicated (y/n)"


def owner_mark(row: dict) -> str:
    """The owner's label; an adjudication (the owner's later ruling on a disagreement with the
    tagger, H12 2026-12-06) replaces the original mark. Both are kept in the file."""
    return (row.get(ADJUDICATED) or "").strip() or row["correct (y/n)"].strip()


def tagging_rescore(conn, labels: Path) -> dict:
    """The owner's labels applied to the current tags: a labelled (document, ticker) pair is
    still a tag about the company if its relevance is >= ABOUT. Precision is measured on the pairs
    still tagged; ``lost_correct`` counts correct tags the stricter tagger dropped.
    ``precision_original`` ignores adjudications."""
    from agent.inbox.tagging import ABOUT

    kept_yes = kept_no = lost_yes = removed_no = orig_yes = adjudicated = 0
    with labels.open(encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            original = row["correct (y/n)"].strip()
            mark = owner_mark(row)
            if not mark:
                continue
            rel = conn.execute(
                "SELECT relevance FROM text.doc_tickers WHERE doc_id = %s AND ticker = %s",
                (int(row["doc_id"]), row["ticker"]),
            ).fetchone()
            kept = rel is not None and rel[0] is not None and float(rel[0]) >= ABOUT
            adjudicated += mark != original
            orig_yes += kept and _yes(original)
            if _yes(mark):
                kept_yes, lost_yes = kept_yes + kept, lost_yes + (not kept)
            else:
                kept_no, removed_no = kept_no + kept, removed_no + (not kept)
    kept = kept_yes + kept_no
    return {
        "precision": kept_yes / kept if kept else None,
        "precision_original": orig_yes / kept if kept else None,
        "adjudicated": adjudicated,
        "kept": kept,
        "wrong_removed": removed_no,
        "wrong_still_tagged": kept_no,
        "lost_correct": lost_yes,
    }
