"""On-demand company documents for chat (owner decision 2026-12-06).

When the owner asks about a company whose call transcripts or 10-K/10-Q text aren't stored
(a name outside the universe, or one the nightly run hasn't reached), the chat can call
``fetch_company_documents``: the latest roic.ai transcripts and the last ~400 days of 10-K/10-Q
sections (plus XBRL facts) are ingested for that one ticker and indexed, so ``search_text``
finds them in the same conversation.

This is the chat's only path that writes ingested data. It runs as ``ingest_writer`` on its own
connection (never the chat's read-only login), takes only a ticker that exists in
``core.securities``, and is logged in ``agent.job_runs`` as ``fetch-docs:<TICKER>`` (which also
serializes concurrent fetches of the same name). It never touches a nightly source's
watermark. A fetch of the same ticker within ``COOLDOWN`` skips the network.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Sequence

import psycopg

from agent.clock import Clock
from agent.inbox.sources import IngestStats, Source, ingest_handler
from agent.jobs import JobContext, run_job

COOLDOWN = dt.timedelta(hours=12)
FIRST_FETCH_DEFAULT_S = 60.0  # a first download of a big filer measured ~50 s (GOOGL)
KNOWN_FETCH_S = 8.0  # stored filings aren't downloaded again: list calls + XBRL facts only
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
DOC_TYPES = ("transcript", "10-K", "10-Q")
MAX_LISTED = 12

SourcesFactory = Callable[[str, dt.date], Sequence[Source]]
Indexer = Callable[[psycopg.Connection, Sequence[int]], None]


def _job(ticker: str) -> str:
    return f"fetch-docs:{ticker}"


def _recently_fetched(conn: psycopg.Connection, ticker: str, now: dt.datetime) -> bool:
    row = conn.execute(
        "SELECT 1 FROM agent.job_runs WHERE job_name = %s AND status = 'success'"
        " AND started_at > %s LIMIT 1",
        (_job(ticker), now - COOLDOWN),
    ).fetchone()
    return row is not None


def _documents(conn: psycopg.Connection, ticker: str) -> list[dict]:
    """The company's own transcripts and report sections (titles start with its ticker; other
    companies' documents that merely mention it are left out)."""
    rows = conn.execute(
        "SELECT d.doc_type, d.title, d.available_at FROM text.documents d"
        " WHERE d.source IN ('roic', 'edgar') AND d.doc_type = ANY(%s) AND d.title LIKE %s"
        " ORDER BY d.available_at DESC LIMIT %s",
        (list(DOC_TYPES), f"{ticker} %", MAX_LISTED),
    ).fetchall()
    return [{"type": r[0], "title": r[1], "available_at": r[2].isoformat()} for r in rows]


def _unindexed(conn: psycopg.Connection, ticker: str) -> list[int]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT d.doc_id FROM text.documents d JOIN text.doc_tickers t USING (doc_id)"
            " WHERE t.ticker = %s AND d.source IN ('roic', 'edgar')"
            " AND NOT EXISTS (SELECT 1 FROM text.chunks c WHERE c.doc_id = d.doc_id)",
            (ticker,),
        )
    ]


def estimate_seconds(conn: psycopg.Connection, ticker: str, now: dt.datetime) -> float:
    """How long ``fetch_company_documents`` will take, for the chat's "working on it" message:
    instant inside the cooldown, a few seconds when the company's documents are stored, else
    the median of past first downloads."""
    t = (ticker or "").strip().upper()
    if not TICKER_RE.match(t) or _recently_fetched(conn, t, now):
        return 1.0
    if _documents(conn, t):
        return KNOWN_FETCH_S
    row = conn.execute(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM"
        " finished_at - started_at)) FROM (SELECT started_at, finished_at FROM agent.job_runs"
        " WHERE job_name LIKE 'fetch-docs:%%' AND status = 'success'"
        " AND finished_at - started_at > interval '20 seconds'"
        " ORDER BY job_run_id DESC LIMIT 20) recent"
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else FIRST_FETCH_DEFAULT_S


def fetch_company_documents(
    conn: psycopg.Connection,
    ticker: str,
    clock: Clock,
    make_sources: SourcesFactory,
    index: Indexer,
) -> dict:
    """Fetch and index one company's transcripts and report sections; returns a summary for
    the chat model. ``conn`` must be an ``ingest_writer`` connection."""
    t = (ticker or "").strip().upper()
    if not TICKER_RE.match(t):
        return {"ticker": t, "status": "invalid ticker"}
    if conn.execute("SELECT 1 FROM core.securities WHERE ticker = %s", (t,)).fetchone() is None:
        conn.rollback()
        return {"ticker": t, "status": "unknown ticker (not in the SEC company list)"}
    conn.rollback()
    now = clock.now()
    if _recently_fetched(conn, t, now):
        docs = _documents(conn, t)
        conn.rollback()
        return {
            "ticker": t,
            "status": "already fetched in the last 12 hours",
            "documents": docs,
            "next": "use search_text with this ticker",
        }
    notes: list[str] = []
    stored = {"count": 0}

    def handler(ctx: JobContext) -> None:
        for src in make_sources(t, clock.today()):
            stats = IngestStats()
            try:
                ingest_handler(src, stats)(ctx)  # watermark ignored: nightly runs keep theirs
            except Exception as e:  # one source failing shouldn't lose the other
                notes.append(f"{src.name}: {type(e).__name__}: {str(e)[:160]}")
                continue
            stored["count"] += stats.stored
            if getattr(src, "skipped", None):
                notes.append(f"{src.name}: no data for {t}")
        ctx.conn.commit()
        index(ctx.conn, _unindexed(ctx.conn, t))
        ctx.conn.commit()

    ctx = JobContext(conn, clock, "live")
    result = run_job(_job(t), ctx, {_job(t): handler})
    docs = _documents(conn, t)
    conn.rollback()
    out: dict = {"ticker": t, "status": result.status, "new_items": stored["count"]}
    if result.status != "success":
        out["error"] = result.error
    if notes:
        out["notes"] = notes
    out["documents"] = docs
    if not any(d["type"] == "transcript" for d in docs):
        out["transcripts"] = "none available for this ticker (roic.ai free tier: latest 2 calls)"
    out["next"] = "use search_text with this ticker to read them"
    return out


class LiveFetcher:
    """The bot's fetcher: real roic.ai / SEC clients and the nightly indexer's settings.
    Callable with a ticker; ``estimate(ticker)`` predicts the wait in seconds."""

    def __init__(self, cfg, ingest_dsn: str, embedder) -> None:
        self.cfg, self.ingest_dsn, self.embedder = cfg, ingest_dsn, embedder

    def _make_sources(self, ticker: str, today: dt.date) -> list[Source]:
        from agent.inbox.http import HttpClient
        from agent.inbox.sources.edgar import (
            CATCH_UP,
            REPORT_FORMS,
            EdgarFilings,
            edgartools_sections,
        )
        from agent.inbox.sources.extra_factories import _net_clock, _sec_http
        from agent.inbox.sources.roic import RATE, RoicTranscripts
        from agent.secrets import get_secret

        roic = RoicTranscripts(
            [ticker], get_secret("roic"), HttpClient("roic", rate=RATE, clock=_net_clock())
        )
        edgar = EdgarFilings(
            [ticker],
            _sec_http(self.cfg, None),
            today - CATCH_UP,
            today,
            sections=edgartools_sections(self.cfg.sec.user_agent),
            forms=REPORT_FORMS,
            expand=False,
        )
        return [roic, edgar]

    def estimate(self, ticker: str) -> float:
        from agent.clock import SystemClock

        try:
            with psycopg.connect(self.ingest_dsn, connect_timeout=5) as conn:
                return estimate_seconds(conn, ticker, SystemClock().now())
        except psycopg.Error:
            return FIRST_FETCH_DEFAULT_S

    def __call__(self, ticker: str) -> dict:
        from agent.clock import SystemClock
        from agent.inbox.index import index_documents
        from agent.inbox.tagging import LLMResolver, SubjectJudge, Universe
        from agent.llm import AnthropicLLM

        clock = SystemClock()

        def index(conn: psycopg.Connection, doc_ids: Sequence[int]) -> None:
            if not doc_ids:
                return
            from agent.watchlist import with_watchlist

            uni = Universe.from_db(conn, prior=with_watchlist(self.cfg, conn).universe.tickers)
            index_documents(
                conn,
                self.embedder,
                uni,
                LLMResolver(AnthropicLLM(), conn, clock),
                limit=len(doc_ids),
                judge=SubjectJudge(AnthropicLLM(), conn, clock),
                doc_ids=doc_ids,
            )

        with psycopg.connect(self.ingest_dsn) as conn:
            return fetch_company_documents(conn, ticker, clock, self._make_sources, index)


def live_fetcher(cfg, ingest_dsn: str, embedder) -> LiveFetcher:
    return LiveFetcher(cfg, ingest_dsn, embedder)
