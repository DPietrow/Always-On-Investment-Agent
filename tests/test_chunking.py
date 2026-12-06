"""P1.9: golden chunking tests on synthetic documents + the index pipeline (fake embedder)."""

import base64
import datetime as dt
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import SimClock, at_et
from agent.inbox import chunking
from agent.inbox.embed import EMBED_DIMS, Embedder
from agent.inbox.index import IndexStats, run_index
from agent.inbox.sources.roic import parse_turns
from agent.inbox.tagging import Universe
from agent.jobs import JobContext

D = dt.date
TRANSCRIPT = (
    "Operator: Welcome to the Example Corp call.\n"
    "Jane Doe: Thanks everyone. Data center revenue grew 40% on strong demand for accelerators.\n"
    "Operator: Our first question comes from Alex.\n"
    "Alex Analyst: How durable is demand into next year given power constraints?\n"
    "Jane Doe: Orders remain strong and supply is improving through next year.\n"
)


def test_transcript_chunks_per_turn_with_sections():
    chunks = chunking.chunk_transcript("EXM", "Q1 FY26 call", parse_turns(TRANSCRIPT))
    assert [c.header for c in chunks] == [
        "[EXM | Q1 FY26 call | Jane Doe | Prepared remarks]",
        "[EXM | Q1 FY26 call | Alex Analyst | Q&A]",
        "[EXM | Q1 FY26 call | Jane Doe | Q&A]",
    ]
    assert [c.seq for c in chunks] == [0, 1, 2]
    assert all("Welcome" not in c.body for c in chunks)  # operator boilerplate dropped


def test_filing_section_split_by_size():
    para = "Supply constraints could limit growth. " * 60  # ~600 tokens
    text = "\n\n".join([para] * 4)
    chunks = chunking.chunk_filing_section("EXM", "10-K 2025-12-31", "Item 1A", text)
    assert len(chunks) >= 3
    assert all(c.header == "[EXM | 10-K 2025-12-31 | Item 1A]" for c in chunks)
    assert all(chunking.approx_tokens(c.body) <= chunking.MAX_TOKENS + 50 for c in chunks)


def test_newsletter_split_into_articles():
    text = (
        "Power stocks to watch\n\nUtilities face a grid power shortage. Vistra benefits.\n\n"
        "Chip demand\n\nSemiconductor orders rose again this month.\n\n"
        "Short take\n\nRates were flat."
    )
    chunks = chunking.chunk_newsletter("24/7 Wall St", "2026-03-02", "Morning brief", text)
    assert [c.section for c in chunks] == ["Power stocks to watch", "Chip demand", "Short take"]
    assert chunks[0].header == '[24/7 Wall St | 2026-03-02 | "Morning brief"]'


def test_news_is_one_chunk():
    [c] = chunking.chunk_news("VST", "2026-03-01", "Vistra signs PPA", "A 20-year deal.")
    assert c.header == "[VST | Finnhub | 2026-03-01]" and "20-year" in c.body


def test_giant_sentence_is_still_bounded():
    pieces = chunking.split_long("x" * 20_000)
    assert all(chunking.approx_tokens(p) <= chunking.MAX_TOKENS for p in pieces)


# ----------------------------------------------------------------------- pipeline


class FakeClient:
    def embed(self, *, model, input):
        return SimpleNamespace(
            embeddings=[[0.01 * (i + 1)] * EMBED_DIMS for i, _ in enumerate(input)]
        )


def _b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


@pytest.mark.db
def test_index_pipeline(migrated_dsn):
    now = at_et(D(2026, 3, 2), 9)
    nl_html = (
        "<p>Power stocks</p><p>Vistra (NYSE: VST) and Constellation Energy gain as "
        "data center demand rises.</p>"
    )
    gmail_msg = {
        "id": "m1",
        "internalDate": "0",
        "payload": {
            "mimeType": "text/html",
            "headers": [{"name": "From", "value": "24/7 Wall St <a@b.c>"}],
            "body": {"data": _b64(nl_html)},
        },
    }
    docs = [
        (
            "roic",
            "transcript",
            "EXM Q1 FY26 earnings call",
            "EXM",
            {
                "symbol": "EXM",
                "year": 2026,
                "quarter": 1,
                "date": "2026-03-01",
                "content": TRANSCRIPT,
            },
        ),
        ("gmail", "newsletter", "Morning brief", None, gmail_msg),
        (
            "finnhub",
            "news",
            "Vistra signs PPA",
            "VST",
            {
                "kind": "news",
                "item": {
                    "id": 1,
                    "headline": "Vistra signs PPA",
                    "summary": "A 20-year power deal.",
                },
            },
        ),
        (
            "edgar",
            "10-K",
            "EXM | 10-K 2025-12-31 | Item 1A",
            "EXM",
            {
                "kind": "report",
                "filing": {"ticker": "EXM"},
                "sections": {"Item 1A": "Risks include supply constraints."},
            },
        ),
    ]
    with psycopg.connect(migrated_dsn) as conn:
        conn.execute("TRUNCATE text.documents CASCADE")
        conn.execute("DELETE FROM agent.job_runs WHERE job_name = 'index-text'")
        for i, (source, doc_type, title, ticker, payload) in enumerate(docs):
            raw_id = conn.execute(
                "INSERT INTO raw.documents (source, external_id, fetched_at, available_at,"
                " content_hash, payload) VALUES (%s, %s, %s, %s, %s, %s) RETURNING raw_id",
                (f"pipe-{source}", str(i), now, now, f"pipeline-test-{i}-{now}", Jsonb(payload)),
            ).fetchone()[0]
            doc_id = conn.execute(
                "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
                " known_at, title, trust_tier) VALUES (%s, %s, %s, %s, %s, %s, %s, 2)"
                " RETURNING doc_id",
                (raw_id, source, doc_type, now, now, now, title),
            ).fetchone()[0]
            if ticker:
                conn.execute("INSERT INTO text.doc_tickers VALUES (%s, %s, 1.0)", (doc_id, ticker))
        conn.commit()

        uni = Universe(
            [
                ("VST", "Vistra Corp"),
                ("CEG", "Constellation Energy Corp"),
                ("STZ", "Constellation Brands Inc"),
                ("EXM", "Example Corp"),
            ],
            prior=["VST", "EXM"],
        )
        stats = IndexStats()
        ctx = JobContext(conn, SimClock(now), "simulated")
        result = run_index(ctx, Embedder(client=FakeClient()), uni, None, stats=stats)
        assert result.status == "success"
        assert stats.documents == 4
        rows = conn.execute(
            "SELECT header, embedding IS NOT NULL, embed_model FROM text.chunks"
        ).fetchall()
        assert rows and all(h.startswith("[") and has_vec and m for h, has_vec, m in rows)
        newsletter_tickers = {
            r[0]
            for r in conn.execute(
                "SELECT t.ticker FROM text.doc_tickers t JOIN text.documents d USING (doc_id)"
                " WHERE d.doc_type = 'newsletter'"
            )
        }
        assert newsletter_tickers == {"VST", "CEG"}
        # second run: nothing pending
        stats2 = IndexStats()
        run_index(ctx, Embedder(client=FakeClient()), uni, None, stats=stats2)
        assert stats2.documents == 0
