"""Hybrid retrieval (P1.11, project plan 5.4) in a single Postgres query:
ticker/time filter (point-in-time) -> full-text ranking and vector ranking separately ->
reciprocal rank fusion. ``hnsw.iterative_scan = relaxed_order`` is set per session so filtered
vector searches still return enough rows.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass

import psycopg

RRF_K = 60
POOL = 50


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    doc_id: int
    score: float
    header: str
    body: str
    doc_type: str
    available_at: dt.datetime


SQL = """
WITH candidates AS (
    SELECT c.chunk_id, c.tsv, c.embedding
    FROM text.chunks c
    JOIN text.documents d USING (doc_id)
    WHERE d.available_at <= %(as_of)s
      AND (%(since)s::timestamptz IS NULL OR d.available_at >= %(since)s)
      AND (%(tickers)s::text[] IS NULL OR EXISTS (
            SELECT 1 FROM text.doc_tickers t
            WHERE t.doc_id = d.doc_id AND t.ticker = ANY(%(tickers)s)
              AND t.relevance >= 0.5))  -- tagging.MIN_TAG_RELEVANCE: no feed-only links
),
q AS (SELECT websearch_to_tsquery('english', %(qtext)s) AS q),
fts AS (
    SELECT chunk_id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q.q) DESC, chunk_id) AS r
    FROM candidates, q
    WHERE tsv @@ q.q
    ORDER BY ts_rank_cd(tsv, q.q) DESC, chunk_id
    LIMIT %(pool)s
),
vec AS (
    SELECT chunk_id,
           row_number() OVER (ORDER BY embedding <=> %(qvec)s::vector, chunk_id) AS r
    FROM candidates
    WHERE embedding IS NOT NULL
    ORDER BY embedding <=> %(qvec)s::vector, chunk_id
    LIMIT %(pool)s
),
fused AS (
    SELECT chunk_id, sum(1.0 / (%(rrf)s + r)) AS score
    FROM (SELECT * FROM fts UNION ALL SELECT * FROM vec) u
    GROUP BY chunk_id
)
SELECT f.chunk_id, c.doc_id, f.score, c.header, c.body, d.doc_type, d.available_at
FROM fused f
JOIN text.chunks c USING (chunk_id)
JOIN text.documents d USING (doc_id)
ORDER BY f.score DESC, f.chunk_id
LIMIT %(k)s
"""


def search(
    conn: psycopg.Connection,
    query: str,
    query_vector: Sequence[float],
    as_of: dt.datetime,
    tickers: Sequence[str] | None = None,
    since: dt.datetime | None = None,
    k: int = 8,
    pool: int = POOL,
) -> list[Hit]:
    conn.execute("SET hnsw.iterative_scan = relaxed_order")
    rows = conn.execute(
        SQL,
        {
            "as_of": as_of,
            "since": since,
            "tickers": list(tickers) if tickers else None,
            "qtext": query,
            "qvec": str(list(query_vector)),
            "pool": pool,
            "rrf": RRF_K,
            "k": k,
        },
    ).fetchall()
    # rows may be tuples or dicts (the chat tools use dict_row): Hit(*dict) would unpack the
    # column NAMES, which made every chat search result garbage
    return [Hit(*(r.values() if isinstance(r, dict) else r)) for r in rows]
