"""Discovery universe: sector-ETF top holdings (N-PORT) join the universe, point-in-time."""

import datetime as dt

import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.discovery import discovery_tickers, expand
from agent.inbox.sources import ingest
from agent.inbox.sources.etf_holdings import EtfHoldings, Holdings
from agent.jobs import JobContext

D = dt.date
Q2 = {
    "XLK": [("NVDA", 15.0), ("AAPL", 13.0), ("MSFT", 10.0), ("AMD", 5.0)],
    "XLE": [("XOM", 22.0), ("CVX", 17.0), ("COP", 7.0)],
}
Q3 = {
    "XLK": [("NVDA", 16.0), ("MSFT", 11.0), ("AVGO", 6.0), ("AAPL", 5.0)],
    "XLE": [("XOM", 23.0), ("CVX", 16.0), ("EOG", 6.0)],
}


def loader(table, period, filed, fail=()):
    def load(etf):
        if etf in fail:
            raise RuntimeError("no N-PORT")
        return Holdings(period, filed, table[etf])

    return load


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.universe_members, raw.documents CASCADE")
        c.commit()
        yield c


@pytest.mark.db
def test_point_in_time_top_n_and_expand(conn):
    clock = SimClock(at_et(D(2026, 9, 1), 20))
    src = EtfHoldings(["XLK", "XLE"], 3, loader(Q2, D(2026, 6, 30), D(2026, 8, 25)))
    assert ingest(src, JobContext(conn, clock, "simulated")).status == "success"
    src = EtfHoldings(["XLK", "XLE"], 3, loader(Q3, D(2026, 9, 30), D(2026, 11, 24)))
    ingest(src, JobContext(conn, SimClock(at_et(D(2026, 11, 25), 20)), "simulated"))
    # before the Q3 filing (18:00 ET on 2026-11-24) only Q2 holdings count
    assert discovery_tickers(
        conn,
        at_et(
            D(
                2026,
                11,
                24,
            ),
            17,
        ),
    ) == ["AAPL", "COP", "CVX", "MSFT", "NVDA", "XOM"]
    assert discovery_tickers(conn, at_et(D(2026, 11, 25), 9)) == [
        "AVGO",
        "CVX",
        "EOG",
        "MSFT",
        "NVDA",
        "XOM",
    ]
    assert discovery_tickers(conn, None, top_n=1) == ["NVDA", "XOM"]
    assert expand(conn, ["SPY", "AAPL", "MSFT"], at_et(D(2026, 11, 25), 9)) == [
        "SPY",
        "AAPL",
        "MSFT",
        "AVGO",
        "CVX",
        "EOG",
        "NVDA",
        "XOM",
    ]


@pytest.mark.db
def test_one_fund_failing_does_not_stop_the_rest(conn):
    src = EtfHoldings(["XLK", "XLE"], 3, loader(Q2, D(2026, 6, 30), D(2026, 8, 25), {"XLK"}))
    assert (
        ingest(src, JobContext(conn, SimClock(at_et(D(2026, 9, 1), 20)), "simulated")).status
        == "success"
    )
    assert discovery_tickers(conn) == ["COP", "CVX", "XOM"]


@pytest.mark.db
def test_backfill_sources_stay_exact_live_sources_expand(conn):
    from agent.inbox.sources.tiingo import TiingoPrices

    conn.execute(
        "INSERT INTO core.universe_members VALUES ('XLK', 'NVDA', 15, 1, '2026-06-30',"
        " now() - interval '1 day')"
    )
    live = TiingoPrices(["SPY"], "t", None, D(2026, 1, 1))
    live.bind(conn)
    backfill = TiingoPrices(["SPY"], "t", None, D(2026, 1, 1), D(2026, 3, 1))
    backfill.bind(conn)
    assert live.tickers == ["SPY", "NVDA"] and backfill.tickers == ["SPY"]
    conn.rollback()


def test_share_class_tickers_use_the_sec_spelling():
    from agent.inbox.sources.etf_holdings import canonical_ticker

    known = {"BRK-B", "BF-B", "META", "AAPL"}
    assert canonical_ticker("BRKB", known) == "BRK-B"  # N-PORT spelling
    assert canonical_ticker("BRK.B", known) == "BRK-B"
    assert canonical_ticker("BFB", known) == "BF-B"
    assert canonical_ticker("META", known) == "META"  # known tickers never change
    assert canonical_ticker("ZZZB", known) == "ZZZB"  # no SEC match: kept as filed
