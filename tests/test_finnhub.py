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

MARKET_NEWS = [
    {
        "id": 7001,
        "datetime": int(at_et(D(2026, 3, 13), 7).timestamp()),
        "category": "top news",
        "headline": "Fed holds rates steady, signals patience",
        "related": "",
        "source": "Reuters",
        "summary": "The Federal Reserve left rates unchanged.",
        "url": "https://news.example.test/m1",
        "image": "",
    },
    {
        "id": 7002,
        "datetime": int(at_et(D(2026, 3, 13), 8).timestamp()),
        "category": "top news",
        "headline": "Oil falls as supply rises",
        "related": "",
        "source": "CNBC",
        "summary": "Crude dropped.",
        "url": "https://news.example.test/m2",
        "image": "",
    },
]

CRYPTO_NEWS = [
    {
        "id": 8001,
        "datetime": int(at_et(D(2026, 3, 13), 6).timestamp()),
        "category": "crypto",
        "headline": "Bitcoin slides as spot ETF outflows grow",
        "related": "",
        "source": "CoinDesk",
        "summary": "Bitcoin fell 6% overnight.",
        "url": "https://news.example.test/c1",
        "image": "",
    },
]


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
    if request.url.path == "/api/v1/news":  # the general market feed (no symbol)
        category = request.url.params["category"]
        assert category in ("general", "crypto")
        return httpx.Response(200, json=MARKET_NEWS if category == "general" else CRYPTO_NEWS)
    if request.url.params["symbol"] == "FUNDX":  # free tier: no access for this symbol
        return httpx.Response(403, json={"error": "You don't have access to this resource."})
    return httpx.Response(200, json=_routes(request.url.params["symbol"])[request.url.path])


def test_no_access_symbol_is_skipped_not_fatal(ctx):
    src = _source(ctx, ["FUNDX", "AAA"])
    assert ingest(src, ctx).status == "success"
    assert src.skipped and all(s.startswith("FUNDX/") for s in src.skipped)
    assert (
        ctx.conn.execute("SELECT count(*) FROM text.documents WHERE doc_type = 'news'").fetchone()[
            0
        ]
        == 2
    )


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


def _source(ctx, tickers=("AAA", "BBB", "ETF"), crypto=False):
    http = HttpClient("finnhub", transport=httpx.MockTransport(_handler), clock=ctx.clock)
    return FinnhubSource(list(tickers), "test-token", http, D(2026, 1, 1), crypto=crypto)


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


def test_market_news_is_stored_without_a_ticker_label_live_only(ctx):
    assert ingest(_source(ctx), ctx).status == "success"
    rows = ctx.conn.execute(
        "SELECT d.title, d.source, d.available_at, d.trust_tier,"
        " (SELECT count(*) FROM text.doc_tickers t WHERE t.doc_id = d.doc_id)"
        " FROM text.documents d WHERE d.doc_type = 'market_news' ORDER BY d.available_at"
    ).fetchall()
    assert rows == [
        (
            "Fed holds rates steady, signals patience",
            "finnhub:Reuters",
            at_et(D(2026, 3, 13), 7),
            2,
            0,
        ),
        ("Oil falls as supply rises", "finnhub:CNBC", at_et(D(2026, 3, 13), 8), 2, 0),
    ]
    ingest(_source(ctx), ctx)  # a rerun stores nothing new
    n = "SELECT count(*) FROM text.documents WHERE doc_type = 'market_news'"
    assert ctx.conn.execute(n).fetchone()[0] == 2
    # a backfill window in the past never asks the feed (it has no history)
    ctx.conn.execute("TRUNCATE text.documents CASCADE")
    ctx.conn.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
    ctx.conn.execute("DELETE FROM raw.documents WHERE source = 'finnhub'")
    ctx.conn.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
    ctx.conn.commit()
    http = HttpClient("finnhub", transport=httpx.MockTransport(_handler), clock=ctx.clock)
    past = FinnhubSource(["AAA"], "test-token", http, D(2026, 1, 1), D(2026, 2, 1))
    assert ingest(past, ctx).status == "success"
    assert ctx.conn.execute(n).fetchone()[0] == 0


def test_crypto_news_only_when_switched_on_live_only(ctx):
    n = "SELECT count(*) FROM text.documents WHERE doc_type = 'crypto_news'"
    ingest(_source(ctx, ["AAA"]), ctx)  # off by default: the crypto feed is never asked
    assert ctx.conn.execute(n).fetchone()[0] == 0
    assert ingest(_source(ctx, ["AAA"], crypto=True), ctx).status == "success"
    rows = ctx.conn.execute(
        "SELECT d.title, d.source, d.available_at, d.trust_tier,"
        " (SELECT count(*) FROM text.doc_tickers t WHERE t.doc_id = d.doc_id)"
        " FROM text.documents d WHERE d.doc_type = 'crypto_news'"
    ).fetchall()
    assert rows == [
        (
            "Bitcoin slides as spot ETF outflows grow",
            "finnhub:CoinDesk",
            at_et(D(2026, 3, 13), 6),
            2,
            0,
        )
    ]
    # the general feed is unchanged by the switch
    q = "SELECT count(*) FROM text.documents WHERE doc_type = 'market_news'"
    assert ctx.conn.execute(q).fetchone()[0] == 2
    ingest(_source(ctx, ["AAA"], crypto=True), ctx)  # a rerun stores nothing new
    assert ctx.conn.execute(n).fetchone()[0] == 1
    # a backfill window in the past never asks the feed (it has no history)
    http = HttpClient("finnhub", transport=httpx.MockTransport(_handler), clock=ctx.clock)
    past = FinnhubSource(["AAA"], "test-token", http, D(2026, 1, 1), D(2026, 2, 1), crypto=True)
    assert not [p for p in past.fetch(None, ctx.clock) if p.body["kind"] == "crypto_news"]


def test_crypto_news_chunks_are_labelled_crypto():
    from agent.inbox.index import document_chunks

    row = {
        "payload": {"kind": "crypto_news", "item": CRYPTO_NEWS[0]},
        "tickers": None,
        "published_at": at_et(D(2026, 3, 13), 6),
        "doc_type": "crypto_news",
        "title": CRYPTO_NEWS[0]["headline"],
    }
    _, chunks = document_chunks(row)
    assert [c.header for c in chunks] == ["[Crypto | Finnhub | 2026-03-13]"]


def test_market_news_chunks_are_labelled_market():
    from agent.inbox.index import document_chunks

    row = {
        "payload": {"kind": "market_news", "item": MARKET_NEWS[0]},
        "tickers": None,
        "published_at": at_et(D(2026, 3, 13), 7),
        "doc_type": "market_news",
        "title": MARKET_NEWS[0]["headline"],
    }
    text, chunks = document_chunks(row)
    assert text.startswith("Fed holds rates steady")
    assert [c.header for c in chunks] == ["[Market | Finnhub | 2026-03-13]"]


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
    # no company documents for the ETF (the general market feed is not per ticker)
    q = "SELECT count(*) FROM text.documents WHERE doc_type <> 'market_news'"
    assert ctx.conn.execute(q).fetchone()[0] == 0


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
