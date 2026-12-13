"""Text pipeline job (P1.9): for every document without chunks -> extract text from the raw
payload -> tag tickers -> chunk with context headers -> embed -> write text.chunks.

Runs as job ``index-text`` (lock + job_runs logging). LLM tagging and embeddings are injected
so tests and CI need neither Ollama nor the API.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

import psycopg

from agent.inbox import chunking
from agent.inbox.embed import Embedder
from agent.inbox.sources.gmail import clean_text, message_html, sender_name
from agent.inbox.sources.roic import parse_turns
from agent.inbox.tagging import (
    Resolver,
    Universe,
    apply_about_caps,
    news_demotions,
    store_tags,
    tag_text,
)
from agent.jobs import JobContext, run_job

JOB = "index-text"
# Finnhub company news; the general market feed; its crypto feed
NEWS_TYPES = ("news", "market_news", "crypto_news")
FEED_LABELS = {"market_news": "Market", "crypto_news": "Crypto"}


@dataclass
class IndexStats:
    documents: int = 0
    chunks: int = 0
    tagged: int = 0


def document_chunks(row: dict) -> tuple[str, list[chunking.Chunk]]:
    """(full text for tagging, chunks) for one text.documents row joined with its raw payload."""
    body = row["payload"]
    tickers = row["tickers"] or []
    ticker = tickers[0] if tickers else "?"
    date = row["published_at"].date().isoformat() if row["published_at"] else "?"
    doc_type = row["doc_type"]
    if doc_type == "transcript":
        turns = parse_turns(body["content"])
        label = f"Q{body['quarter']} FY{body['year']} call"
        return body["content"], chunking.chunk_transcript(body["symbol"], label, turns)
    if doc_type in ("10-K", "10-Q"):
        _, form_label, item = [p.strip() for p in row["title"].split("|")]
        text = body["sections"][item]
        return text, chunking.chunk_filing_section(body["filing"]["ticker"], form_label, item, text)
    if doc_type in NEWS_TYPES:
        item = body["item"]
        text = f"{item['headline']}\n\n{item.get('summary') or ''}"
        label = FEED_LABELS.get(doc_type, ticker)
        return text, chunking.chunk_news(label, date, item["headline"], item.get("summary", ""))
    if doc_type == "newsletter":
        text = clean_text(message_html(body))
        return text, chunking.chunk_newsletter(sender_name(body), date, row["title"] or "", text)
    raise ValueError(f"no chunker for doc_type {doc_type!r}")


def pending_documents(
    conn: psycopg.Connection, limit: int, doc_ids: Sequence[int] | None = None
) -> Iterator[dict]:
    """Documents without chunks (oldest first); ``doc_ids`` limits it to those documents."""
    ids = list(doc_ids) if doc_ids is not None else None
    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    cur.execute(
        """
        SELECT d.doc_id, d.doc_type, d.title, d.published_at, r.payload,
               array_agg(t.ticker ORDER BY t.relevance DESC, t.ticker)
                 FILTER (WHERE t.ticker IS NOT NULL) AS tickers
        FROM text.documents d
        JOIN raw.documents r USING (raw_id)
        LEFT JOIN text.doc_tickers t USING (doc_id)
        WHERE NOT EXISTS (SELECT 1 FROM text.chunks c WHERE c.doc_id = d.doc_id)
          AND (%s::bigint[] IS NULL OR d.doc_id = ANY(%s::bigint[]))
        GROUP BY d.doc_id, r.payload
        ORDER BY d.available_at, d.doc_id
        LIMIT %s
        """,
        (ids, ids, limit),
    )
    yield from cur.fetchall()


def index_documents(
    conn: psycopg.Connection,
    embedder: Embedder,
    uni: Universe,
    resolver: Resolver | None,
    limit: int = 500,
    stats: IndexStats | None = None,
    judge=None,
    doc_ids: Sequence[int] | None = None,
) -> IndexStats:
    """``judge``: SubjectJudge deciding which headline company is the subject (None: rule).
    ``doc_ids``: index only these documents (the chat's on-demand fetch)."""
    stats = stats or IndexStats()
    names = dict(conn.execute("SELECT ticker, name FROM core.securities").fetchall())
    for row in list(pending_documents(conn, limit, doc_ids)):
        text, chunks = document_chunks(row)
        result = tag_text(f"{row['title'] or ''}\n{text}", uni, resolver)
        passing = (
            news_demotions(row["title"], result, uni, resolver)
            if row["doc_type"] in NEWS_TYPES
            else set()
        )
        store_tags(conn, row["doc_id"], result, passing)
        apply_about_caps(
            conn,
            row["doc_id"],
            row["doc_type"],
            row["title"],
            row["payload"],
            uni,
            resolver,
            names,
            judge,
        )
        stats.tagged += len(result.mentions)
        if not chunks:  # e.g. an empty transcript: record a placeholder so it isn't retried
            chunks = [chunking.Chunk(0, f"[{row['doc_type']}]", row["title"] or "(empty)")]
        vectors = embedder.embed_documents([f"{c.header}\n{c.body}" for c in chunks])
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO text.chunks (doc_id, seq, section, speaker, header, body, embedding,"
                " embed_model) VALUES (%s, %s, %s, %s, %s, %s, %s::vector, %s)",
                [
                    (
                        row["doc_id"],
                        c.seq,
                        c.section,
                        c.speaker,
                        c.header,
                        c.body,
                        str(v),
                        embedder.model,
                    )
                    for c, v in zip(chunks, vectors, strict=True)
                ],
            )
        conn.commit()  # per document: a crash never loses finished work
        stats.documents += 1
        stats.chunks += len(chunks)
    return stats


def run_index(
    ctx: JobContext,
    embedder: Embedder,
    uni: Universe,
    resolver: Resolver | None,
    limit: int = 500,
    stats: IndexStats | None = None,
    judge=None,
):
    stats = stats if stats is not None else IndexStats()

    def handler(c: JobContext) -> None:
        index_documents(c.conn, embedder, uni, resolver, limit, stats, judge)

    return run_job(JOB, ctx, {JOB: handler})


def retag_documents(
    conn: psycopg.Connection,
    uni: Universe,
    resolver: Resolver | None,
    stats: IndexStats,
    judge=None,
) -> IndexStats:
    """Re-tag every indexed document with the current tagger (chunks are kept): rule/model tags
    are recomputed, and news-feed labels are re-checked against the headline and summary."""
    from agent.inbox.tagging import MIN_TAG_RELEVANCE, feed_tag_relevance

    cur = conn.cursor(row_factory=psycopg.rows.dict_row)
    rows = cur.execute(
        """SELECT d.doc_id, d.doc_type, d.title, d.published_at, d.source, r.payload,
                  array_agg(t.ticker ORDER BY t.relevance DESC, t.ticker)
                    FILTER (WHERE t.ticker IS NOT NULL) AS tickers
           FROM text.documents d JOIN raw.documents r USING (raw_id)
           LEFT JOIN text.doc_tickers t USING (doc_id)
           GROUP BY d.doc_id, r.payload ORDER BY d.doc_id"""
    ).fetchall()
    names = dict(conn.execute("SELECT ticker, name FROM core.securities").fetchall())
    for row in rows:
        doc_id = row["doc_id"]
        if row["source"].startswith("finnhub:"):
            item = (row["payload"] or {}).get("item") or {}
            headline = item.get("headline") or ""
            text = headline + "\n" + (item.get("summary") or "")
            for (t,) in conn.execute(
                "SELECT ticker FROM text.doc_tickers WHERE doc_id = %s AND relevance >= 1.0",
                (doc_id,),
            ).fetchall():
                rel = feed_tag_relevance(t, names.get(t), text, headline)
                if rel < 1.0:  # summary-only (MENTION) or never named (FEED_ONLY)
                    conn.execute(
                        "UPDATE text.doc_tickers SET relevance = %s WHERE doc_id = %s"
                        " AND ticker = %s",
                        (rel, doc_id, t),
                    )
        conn.execute(
            # rule/model tags only (0.7-0.9); relevance is a float4, so never compare it to
            # FEED_ONLY exactly (0.3 stored as 0.30000001 was deleted with the tags)
            "DELETE FROM text.doc_tickers WHERE doc_id = %s AND relevance >= %s"
            " AND relevance < 0.95",
            (doc_id, MIN_TAG_RELEVANCE),
        )
        text, _ = document_chunks(row)
        result = tag_text(f"{row['title'] or ''}\n{text}", uni, resolver)
        passing = (
            news_demotions(row["title"], result, uni, resolver)
            if row["doc_type"] in NEWS_TYPES
            else set()
        )
        store_tags(conn, doc_id, result, passing)
        apply_about_caps(
            conn, doc_id, row["doc_type"], row["title"], row["payload"], uni, resolver, names, judge
        )
        stats.tagged += len(result.mentions)
        stats.documents += 1
        conn.commit()
    return stats
