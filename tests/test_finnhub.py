"""Recorded-response tests for the Finnhub source (P1.5). Synthetic fixtures, real shapes."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.sources import ingest
from agent.inbox.sources.finnhub import FinnhubSource
from agent.inbox.sources.timing import end_of_day
from agent.jobs import JobContext

pytestmark = pytest.mark.db
D = dt.date
NOW = at_et(D(2026, 3, 13), 18)
SHARED_NEWS = {
    "id": 9001,
    "datetime": int(at_et(D(2026, 3, 12), 9).timestamp()),
    "category": "company",
    "headline": "Chipmakers rally on data center orders",
    "related": "AAA",
    "source": "ExampleWire",
    "summary": "Orders rose.",
    "url": "https://news.example.test/1",
    "image": "",
}


def _routes(ticker):
    return {
        "/api/v1/company-news": [
            {**SHARED_NEWS, "related": ticker},
            {
                **SHARED_NEWS,
                "id": 9100 + len(ticker),
                "headline": f"{ticker} news",
                "related": ticker,
            },
        ]
        if ticker in ("AAA", "BBB")
        else [],
        "/api/v1/stock/recommendation": [
            {
                "period": "2026-03-01",
                "strongBuy": 10,
                "buy": 20,
                "hold": 5,
                "sell": 1,
                "strongSell": 0,
                "symbol": ticker,
            },
            {
                "period": "2026-02-01",
                "strongBuy": 8,
                "buy": 20,
                "hold": 7,
                "sell": 1,
                "strongSell": 0,
                "symbol": ticker,
            },
        ]
        if ticker != "ETF"
        else [],
        "/api/v1/stock/earnings": [
            {
                "actual": 1.2,
                "estimate": 1.1,
                "period": "2025-12-31",
                "quarter": 4,
                "surprise": 0.1,
                "surprisePercent": 9.09,
                "symbol": ticker,
                "year": 2025,
            },
        ]
        if ticker != "ETF"
        else [],
        "/api/v1/stock/metric": {"metric": {"beta": 1.1, "52WeekHigh": 200.0}, "symbol": ticker},
        "/api/v1/calendar/earnings": {
            "earningsCalendar": [
                {
                    "date": "2026-04-28",
                    "epsEstimate": 1.3,
                    "hour": "amc",
                    "quarter": 1,
                    "symbol": ticker,
                    "year": 2026,
                }
            ]
            if ticker != "ETF"
            else []
        },
    }


def _handler(request):
    assert request.headers["X-Finnhub-Token"] == "test-token"
    if request.url.params["symbol"] == "FUNDX":  # free tier: no access for this symbol
        return httpx.Response(403, json={"error": "You don't have access to this resource."})
    return httpx.Response(200, json=_routes(request.url.params["symbol"])[request.url.path])


def test_no_access_symbol_is_skipped_not_fatal(ctx):
    src = _source(ctx, ["FUNDX", "AAA"])
    assert ingest(src, ctx).status == "success"
    assert src.skipped and all(s.startswith("FUNDX/") for s in src.skipped)
    assert ctx.conn.execute("SELECT count(*) FROM text.documents").fetchone()[0] == 2


@pytest.fixture
def ctx(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.estimates_snap, core.events, text.documents CASCADE")
        c.execute("DELETE FROM agent.job_runs WHERE job_name LIKE 'source:%'")
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute("DELETE FROM raw.documents WHERE source = 'finnhub'")
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.commit()
        yield JobContext(c, SimClock(NOW), "simulated")


def _source(ctx, tickers=("AAA", "BBB", "ETF")):
    http = HttpClient("finnhub", transport=httpx.MockTransport(_handler), clock=ctx.clock)
    return FinnhubSource(list(tickers), "test-token", http, D(2026, 1, 1))


def test_news_stored_once_and_linked_to_both_tickers(ctx):
    assert ingest(_source(ctx), ctx).status == "success"
    docs = ctx.conn.execute(
        "SELECT d.doc_id, d.title, d.available_at, array_agg(t.ticker ORDER BY t.ticker)"
        " FROM text.documents d JOIN text.doc_tickers t USING (doc_id)"
        " GROUP BY d.doc_id ORDER BY d.title"
    ).fetchall()
    titles = {d[1]: d[3] for d in docs}
    assert titles["Chipmakers rally on data center orders"] == ["AAA", "BBB"]
    assert titles["AAA news"] == ["AAA"]
    assert len(docs) == 3
    assert docs[0][2] == at_et(D(2026, 3, 12), 9)


def test_recommendations_historical_vs_current_snapshot(ctx):
    ingest(_source(ctx, ["AAA"]), ctx)
    rows = ctx.conn.execute(
        "SELECT as_of, period, consensus, n_analysts, available_at FROM core.estimates_snap"
        " WHERE metric='rec_strongBuy' ORDER BY period"
    ).fetchall()
    feb, mar = rows
    assert feb[0] == D(2026, 2, 1) and feb[4] == end_of_day(D(2026, 2, 1))  # historical
    assert mar[0] == D(2026, 3, 13) and mar[4] == NOW  # current month: today's snapshot
    assert float(mar[2]) == 10 and mar[3] == 36


def test_earnings_surprise_visibility(ctx):
    ingest(_source(ctx, ["AAA"]), ctx)
    avail = ctx.conn.execute(
        "SELECT available_at FROM core.estimates_snap WHERE metric='eps_surprise_pct'"
    ).fetchone()[0]
    assert avail == end_of_day(D(2025, 12, 31) + dt.timedelta(days=60))  # backfill-conservative


def test_metrics_and_calendar(ctx):
    ingest(_source(ctx, ["AAA"]), ctx)
    beta = ctx.conn.execute(
        "SELECT consensus, as_of FROM core.estimates_snap WHERE metric='metric_beta'"
    ).fetchone()
    assert float(beta[0]) == 1.1 and beta[1] == D(2026, 3, 13)
    ev = ctx.conn.execute(
        "SELECT event_date, available_at FROM core.events WHERE ticker='AAA'"
    ).fetchone()
    assert ev[0] == D(2026, 4, 28)
    assert ev[1] == NOW  # min(fetch time, date - 7d) -> fetch time here


def test_etf_with_no_data_is_fine(ctx):
    result = ingest(_source(ctx, ["ETF"]), ctx)
    assert result.status == "success"
    assert ctx.conn.execute("SELECT count(*) FROM text.documents").fetchone()[0] == 0


def test_rerun_same_day_adds_nothing(ctx):
    ingest(_source(ctx), ctx)
    before = ctx.conn.execute(
        "SELECT (SELECT count(*) FROM core.estimates_snap), (SELECT count(*) FROM text.documents),"
        " (SELECT count(*) FROM core.events)"
    ).fetchone()
    ingest(_source(ctx), ctx)
    after = ctx.conn.execute(
        "SELECT (SELECT count(*) FROM core.estimates_snap), (SELECT count(*) FROM text.documents),"
        " (SELECT count(*) FROM core.events)"
    ).fetchone()
    assert before == after


def test_share_class_symbols_use_finnhubs_dot():
    from agent.inbox.sources.finnhub import finnhub_symbol

    assert finnhub_symbol("BRK-B") == "BRK.B"  # BRK-B returns no news on Finnhub
    assert finnhub_symbol("AAPL") == "AAPL"
    assert finnhub_symbol("BF-B") == "BF.B"
