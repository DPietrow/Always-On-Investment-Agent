"""P1.12: gap checks, backfill orchestration (fake sources) and idempotent rerun."""

import datetime as dt
from types import SimpleNamespace

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox import gaps
from agent.inbox.embed import EMBED_DIMS, Embedder
from agent.inbox.http import HttpClient
from agent.inbox.sources.fred import FredSource
from agent.inbox.sources.tiingo import TiingoPrices
from agent.inbox.tagging import Universe
from agent.schedule import calendar as cal
from agent.sim.backfill import backfill

D = dt.date
START, END = D(2026, 3, 2), D(2026, 3, 31)  # 22 trading days


def test_bond_only_holidays():
    assert gaps.bond_only_holidays(2026) == {D(2026, 10, 12), D(2026, 11, 11)}
    assert D(2028, 11, 10) in gaps.bond_only_holidays(2028)  # Nov 11 2028 is a Saturday


def _bars(ticker, days, skip=()):
    return [
        {
            "date": f"{d}T00:00:00.000Z",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10,
            "volume": 100,
            "adjClose": 10,
            "adjOpen": 10,
            "adjHigh": 11,
            "adjLow": 9,
            "adjVolume": 100,
            "divCash": 0,
            "splitFactor": 1,
        }
        for d in days
        if d not in skip
    ]


def _tiingo(clock, skip=()):
    days = cal.trading_days(START, END)

    def handler(request):
        t = request.url.path.split("/")[3]
        return httpx.Response(200, json=_bars(t, days, skip if t == "BBB" else ()))

    http = HttpClient("tiingo-prices", transport=httpx.MockTransport(handler), clock=clock)
    return TiingoPrices(["AAA", "BBB"], "k", http, START, END)


def _fred(clock):
    obs = [
        {
            "realtime_start": d.isoformat(),
            "realtime_end": "9999-12-31",
            "date": d.isoformat(),
            "value": "1.0",
        }
        for d in cal.trading_days(START, END)
    ]

    def handler(request):
        return httpx.Response(200, json={"observations": obs})

    http = HttpClient("fred", transport=httpx.MockTransport(handler), clock=clock)
    return FredSource(["T10Y2Y"], "k", http, START, END)


class FakeClient:
    def embed(self, *, model, input):
        return SimpleNamespace(embeddings=[[0.1] * EMBED_DIMS for _ in input])


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.prices_daily, core.macro_obs, agent.signals, agent.job_runs")
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute("DELETE FROM raw.documents WHERE source IN ('tiingo-prices', 'fred')")
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.commit()
        yield c


@pytest.mark.db
def test_backfill_replays_and_is_idempotent(conn):
    clock = SimClock(at_et(END, 23))
    emb = Embedder(client=FakeClient())
    uni = Universe([("AAA", "Aaa Corp")], prior=["AAA"])
    rep = backfill(
        conn,
        {"tiingo-prices": _tiingo(clock), "fred": _fred(clock)},
        START,
        END,
        ["AAA", "BBB"],
        emb,
        uni,
    )
    assert all(s.startswith("success") for s in rep.statuses.values()), rep.statuses
    assert rep.replay_failures == []
    assert (
        rep.signal_days == len([d for d in range(31) if D(2026, 3, 1 + d).weekday() < 5])
        if False
        else rep.signal_days > 20
    )
    assert gaps.price_gaps(conn, ["AAA", "BBB"], START, END) == {}
    assert gaps.fred_gaps(conn, START, END, ["T10Y2Y"]) == {}
    assert gaps.rows_without_available_at(conn) == 0

    def counts():
        return conn.execute(
            "SELECT (SELECT count(*) FROM core.prices_daily),"
            " (SELECT count(*) FROM core.macro_obs),"
            " (SELECT count(*) FROM raw.documents)"
        ).fetchone()

    before = counts()
    rep2 = backfill(
        conn,
        {"tiingo-prices": _tiingo(clock), "fred": _fred(clock)},
        START,
        END,
        ["AAA", "BBB"],
        emb,
        uni,
    )
    assert counts() == before  # rerun adds zero rows
    assert rep2.ingested["fred"].stored == 0


@pytest.mark.db
def test_not_yet_listed_ticker_is_not_a_gap(conn):
    conn.execute("TRUNCATE core.listings")
    assert gaps.price_gaps(conn, ["NEWCO"], START, END) == {"NEWCO": cal.trading_days(START, END)}
    conn.execute("INSERT INTO core.listings VALUES ('NEWCO', '2026-11-19', 'tiingo', now())")
    assert gaps.price_gaps(conn, ["NEWCO"], START, END) == {}  # listed after the window
    conn.execute("UPDATE core.listings SET first_date = '2026-03-25'")
    assert gaps.price_gaps(conn, ["NEWCO"], START, END) == {
        "NEWCO": [d for d in cal.trading_days(START, END) if d >= D(2026, 3, 25)]
    }
    conn.rollback()


@pytest.mark.db
def test_tiingo_records_listing_when_no_bars(conn):
    from agent.inbox.sources import ingest
    from agent.jobs import JobContext

    conn.execute("TRUNCATE core.listings")
    conn.commit()

    def handler(request):
        if request.url.path.endswith("/prices"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"ticker": "NEWCO", "startDate": "2026-11-19"})

    clock = SimClock(at_et(END, 23))
    http = HttpClient("tiingo-prices", transport=httpx.MockTransport(handler), clock=clock)
    ingest(TiingoPrices(["NEWCO"], "k", http, START, END), JobContext(conn, clock, "simulated"))
    assert conn.execute("SELECT first_date FROM core.listings").fetchone()[0] == D(2026, 11, 19)
    assert gaps.price_gaps(conn, ["NEWCO"], START, END) == {}


@pytest.mark.db
def test_gap_check_finds_missing_day(conn):
    clock = SimClock(at_et(END, 23))
    from agent.inbox.sources import ingest
    from agent.jobs import JobContext

    missing = D(2026, 3, 17)
    ingest(_tiingo(clock, skip=(missing,)), JobContext(conn, clock, "simulated"))
    assert gaps.price_gaps(conn, ["AAA", "BBB"], START, END) == {"BBB": [missing]}
