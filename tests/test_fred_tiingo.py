"""Recorded-response tests for FRED (P1.2) and Tiingo (P1.3). Fixtures are synthetic values
in the real response shapes; HTTP is served by httpx.MockTransport."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.sources import IngestStats, ingest, last_watermark
from agent.inbox.sources.fred import FredSource
from agent.inbox.sources.tiingo import TiingoPrices
from agent.jobs import JobContext

pytestmark = pytest.mark.db
D = dt.date
FAKE_KEY = "test-key-not-real"


def _obs(date, value, rt_start, rt_end="9999-12-31"):
    return {"realtime_start": rt_start, "realtime_end": rt_end, "date": date, "value": value}


FRED_CPI = {
    "observations": [
        _obs("2026-01-01", "320.0", "2026-02-11", "2026-03-10"),
        _obs("2026-01-01", "320.5", "2026-03-11"),  # revision published with Feb CPI
        _obs("2026-02-01", ".", "2026-03-11"),  # missing value
        _obs("2026-02-01", "321.0", "2026-03-12"),
    ]
}


def _bar(day, close, div=0.0, split=1.0):
    return {
        "date": f"{day}T00:00:00.000Z",
        "open": close,
        "high": close + 1,
        "low": close - 1,
        "close": close,
        "volume": 1000,
        "adjClose": close,
        "adjOpen": close,
        "adjHigh": close,
        "adjLow": close,
        "adjVolume": 1000,
        "divCash": div,
        "splitFactor": split,
    }


@pytest.fixture
def ctx(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        for t in ("core.macro_obs", "core.prices_daily"):
            c.execute(f"TRUNCATE {t}")
        c.execute("DELETE FROM agent.job_runs WHERE job_name LIKE 'source:%'")
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute("DELETE FROM raw.documents WHERE source IN ('fred', 'tiingo-prices')")
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.commit()
        yield JobContext(c, SimClock(at_et(D(2026, 3, 13), 6)), "simulated")


def _http(name, handler, clock):
    return HttpClient(name, transport=httpx.MockTransport(handler), clock=clock, base_backoff=0)


# ---------------- FRED ----------------


def test_fred_vintages_are_point_in_time(ctx):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=FRED_CPI)

    src = FredSource(["CPIAUCSL"], FAKE_KEY, _http("fred", handler, ctx.clock), D(2026, 1, 1))
    assert ingest(src, ctx).status == "success"
    assert seen[0]["api_key"] == FAKE_KEY and seen[0]["realtime_start"] == "2026-01-01"

    def values_as_of(when):
        return ctx.conn.execute(
            """SELECT DISTINCT ON (obs_date) obs_date, value FROM core.macro_obs
               WHERE series_id='CPIAUCSL' AND available_at <= %s
               ORDER BY obs_date, realtime_start DESC""",
            (when,),
        ).fetchall()

    early = values_as_of(at_et(D(2026, 3, 1), 9))
    assert [(d.isoformat(), float(v)) for d, v in early] == [("2026-01-01", 320.0)]
    later = values_as_of(at_et(D(2026, 3, 12), 19))
    assert [(d.isoformat(), float(v)) for d, v in later] == [
        ("2026-01-01", 320.5),
        ("2026-02-01", 321.0),
    ]
    # missing "." value skipped; vintage visible at 18:00 ET on its date, not before
    assert ctx.conn.execute("SELECT count(*) FROM core.macro_obs").fetchone()[0] == 3
    assert values_as_of(at_et(D(2026, 3, 12), 17))[-1][1] != 321.0
    assert last_watermark(ctx.conn, "source:fred") == "2026-03-13"


def test_fred_rerun_is_idempotent(ctx):
    def handler(request):
        return httpx.Response(200, json=FRED_CPI)

    src = FredSource(["CPIAUCSL"], FAKE_KEY, _http("fred", handler, ctx.clock), D(2026, 1, 1))
    ingest(src, ctx)
    stats = IngestStats()
    ingest(src, ctx, stats)  # watermark == today -> same window again
    assert stats.stored == 0 and stats.duplicates == 1
    assert ctx.conn.execute("SELECT count(*) FROM core.macro_obs").fetchone()[0] == 3


def test_fred_malformed_response_fails_without_watermark(ctx):
    def handler(request):
        return httpx.Response(200, json={"error_code": 400})

    src = FredSource(["CPIAUCSL"], FAKE_KEY, _http("fred", handler, ctx.clock), D(2026, 1, 1))
    result = ingest(src, ctx)
    assert result.status == "failed" and FAKE_KEY not in (result.error or "")
    assert last_watermark(ctx.conn, "source:fred") is None


# ---------------- Tiingo ----------------

SPY_BARS = [
    _bar("2026-03-10", 600.0),
    _bar("2026-03-11", 601.0, div=1.8),
    _bar("2026-03-12", 603.0),
]


def _tiingo_handler(calls):
    def handler(request):
        calls.append(
            (request.url.path, dict(request.url.params), request.headers.get("Authorization"))
        )
        if "/NOPE/" in request.url.path:
            return httpx.Response(404, json={"detail": "Not found"})
        return httpx.Response(200, json=SPY_BARS)

    return handler


def test_tiingo_prices_ingest_and_refetch(ctx):
    calls = []
    http = _http("tiingo-prices", _tiingo_handler(calls), ctx.clock)
    src = TiingoPrices(["SPY", "NOPE"], FAKE_KEY, http, D(2026, 3, 10))
    assert ingest(src, ctx).status == "success"
    assert src.skipped == ["NOPE"]
    assert calls[0][2] == f"Token {FAKE_KEY}"
    rows = ctx.conn.execute(
        "SELECT date, close, div_cash, available_at FROM core.prices_daily ORDER BY date"
    ).fetchall()
    assert [float(r[1]) for r in rows] == [600.0, 601.0, 603.0]
    assert float(rows[1][2]) == 1.8
    assert rows[0][3] == at_et(D(2026, 3, 10), 18)

    # Second run starts a few days before the last stored bar and adds nothing new.
    src2 = TiingoPrices(
        ["SPY"], FAKE_KEY, _http("tiingo-prices", _tiingo_handler(calls), ctx.clock), D(2026, 1, 1)
    )
    ingest(src2, ctx)
    assert calls[-1][1]["startDate"] == "2026-03-07"
    assert ctx.conn.execute("SELECT count(*) FROM core.prices_daily").fetchone()[0] == 3


def test_tiingo_bad_bar_fails_run(ctx):
    def handler(request):
        return httpx.Response(200, json=[{"date": "2026-03-10T00:00:00.000Z", "close": 1}])

    src = TiingoPrices(
        ["SPY"], FAKE_KEY, _http("tiingo-prices", handler, ctx.clock), D(2026, 3, 10)
    )
    assert ingest(src, ctx).status == "failed"
    assert ctx.conn.execute("SELECT count(*) FROM core.prices_daily").fetchone()[0] == 0
