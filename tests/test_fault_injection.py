"""P1.12 fault injection: rate limits (429), timeouts, malformed payloads and truncated HTML.
Retries happen; a failed run never advances its watermark and stores nothing."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.sources import ingest, last_watermark
from agent.inbox.sources.edgar import EdgarFilings
from agent.inbox.sources.finnhub import FinnhubSource
from agent.inbox.sources.fred import FredSource
from agent.inbox.sources.gmail import clean_text
from agent.inbox.sources.roic import RoicTranscripts
from agent.inbox.sources.tiingo import TiingoPrices
from agent.jobs import JobContext

pytestmark = pytest.mark.db
D = dt.date
NOW = at_et(D(2026, 3, 13), 18)
BAR = {
    "date": "2026-03-12T00:00:00.000Z",
    "open": 1,
    "high": 1,
    "low": 1,
    "close": 1,
    "volume": 1,
    "adjClose": 1,
    "divCash": 0,
    "splitFactor": 1,
}


def sequence(*responses):
    """Mock handler that returns/raises the given items in order, repeating the last."""
    items = list(responses)

    def handler(request):
        item = items.pop(0) if len(items) > 1 else items[0]
        if isinstance(item, Exception):
            raise item
        return item

    return handler


def http(name, handler, clock):
    return HttpClient(name, transport=httpx.MockTransport(handler), clock=clock, base_backoff=0)


@pytest.fixture
def ctx(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE core.prices_daily, core.macro_obs, core.events, core.insider_txns,"
            " core.fundamentals, text.documents CASCADE"
        )
        c.execute("DELETE FROM agent.job_runs WHERE job_name LIKE 'source:%'")
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute(
            "DELETE FROM raw.documents WHERE source IN ('tiingo-prices','fred','finnhub',"
            "'edgar','roic')"
        )
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.commit()
        yield JobContext(c, SimClock(NOW), "simulated")


def _raw(ctx, source):
    return ctx.conn.execute(
        "SELECT count(*) FROM raw.documents WHERE source=%s", (source,)
    ).fetchone()[0]


def test_429_then_success(ctx):
    h = sequence(httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json=[BAR]))
    src = TiingoPrices(["AAA"], "k", http("tiingo-prices", h, ctx.clock), D(2026, 3, 12))
    assert ingest(src, ctx).status == "success"
    assert _raw(ctx, "tiingo-prices") == 1


def test_timeout_then_success(ctx):
    req = httpx.Request("GET", "https://api.example.test")
    obs = {
        "observations": [
            {
                "realtime_start": "2026-03-12",
                "realtime_end": "9999-12-31",
                "date": "2026-03-11",
                "value": "1",
            }
        ]
    }
    h = sequence(httpx.ConnectTimeout("slow", request=req), httpx.Response(200, json=obs))
    src = FredSource(["T10Y2Y"], "k", http("fred", h, ctx.clock), D(2026, 3, 1))
    assert ingest(src, ctx).status == "success"


def test_persistent_429_fails_without_watermark(ctx):
    h = sequence(httpx.Response(429))
    src = TiingoPrices(["AAA"], "k", http("tiingo-prices", h, ctx.clock), D(2026, 3, 12))
    result = ingest(src, ctx)
    assert result.status == "failed" and "429" in result.error
    assert last_watermark(ctx.conn, "source:tiingo-prices") is None


def test_malformed_json_fails_and_rolls_back(ctx):
    calls = []

    def h(request):
        calls.append(1)
        if "company-news" in request.url.path:
            return httpx.Response(200, json=[{"id": 1, "datetime": 1773000000, "headline": "ok"}])
        return httpx.Response(200, content=b'{"truncated": ')

    src = FinnhubSource(["AAA"], "k", http("finnhub", h, ctx.clock), D(2026, 3, 1))
    result = ingest(src, ctx)
    assert result.status == "failed" and "malformed JSON" in result.error
    assert _raw(ctx, "finnhub") == 0  # the news item stored before the failure was rolled back
    assert last_watermark(ctx.conn, "source:finnhub") is None


def test_server_errors_exhaust_retries(ctx):
    calls = []

    def h(request):
        calls.append(1)
        return httpx.Response(503)

    src = EdgarFilings(["AAA"], http("edgar", h, ctx.clock), D(2026, 3, 1))
    src._ciks = {"AAA": 1}
    src.bind = lambda conn: None
    assert ingest(src, ctx).status == "failed"
    assert len(calls) == 4  # max_attempts


def test_truncated_transcript_json(ctx):
    h = sequence(
        httpx.Response(200, json=[{"year": 2026, "quarter": 1}]),
        httpx.Response(200, content=b'{"symbol": "AAA", "content": "Jane: hi'),
    )
    src = RoicTranscripts(["AAA"], "k", http("roic", h, ctx.clock))
    assert ingest(src, ctx).status == "failed"
    assert _raw(ctx, "roic") == 0


def test_truncated_html_still_cleans():
    text = clean_text("<html><body><h1>Power stocks</h1><p>Utilities face a grid po")
    assert "Power stocks" in text and "grid po" in text
