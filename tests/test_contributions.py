"""P6.5: two months of contribution dates (on time, skipped, late, funded) through the real
period logic, plus the buy-candidates schedule and the cash-arrived re-check."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.portfolio import CASH_TICKER, contributions
from agent.schedule import calendar as cal
from agent.schedule.jobs import due_between

pytestmark = pytest.mark.db
D = dt.date
# cash in the account after each day's evening sync (deposits on the days listed)
DEPOSITS = {
    D(2026, 3, 13): 2500,  # on time
    # 2026-03-31 period: no deposit at all -> skipped
    D(2026, 4, 20): 2400,  # late (expected 04-15) but inside the 7-trading-day window
    D(2026, 4, 30): 2600,  # on time
    D(2026, 5, 12): 900,  # after the 04-30 window ended: no period to fund
}


@pytest.fixture
def conn(role_dsn, migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.contribution_periods, core.broker_positions, core.broker_txns,"
            " agent.recommendations, agent.runs CASCADE"
        )
        c.commit()
    with psycopg.connect(role_dsn("broker_sync")) as c:
        yield c


def _snapshot(conn, day, cash):
    at = at_et(day, 19)
    conn.execute(
        "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
        " market_value, available_at) VALUES (%s, 'taxable', %s, %s, %s, %s)",
        (at, CASH_TICKER, cash, cash, at),
    )


def test_two_months_on_time_skipped_late_funded(conn):
    cash, funded = 100.0, []
    for day in cal.trading_days(D(2026, 3, 2), D(2026, 5, 15)):
        cash += DEPOSITS.get(day, 0)
        _snapshot(conn, day, cash)
        got = contributions.cash_check(conn, "taxable", at_et(day, 19, 5))
        if got:
            funded.append((got["expected_date"], day))
        cash = min(cash, 150.0)  # the owner invests the cash soon after it arrives
    status = dict(
        conn.execute(
            "SELECT expected_date, status FROM agent.contribution_periods"
            " WHERE expected_date BETWEEN '2026-03-01' AND '2026-04-30'"
        ).fetchall()
    )
    assert status == {
        D(2026, 3, 13): "closed",
        D(2026, 3, 31): "skipped",
        D(2026, 4, 15): "closed",
        D(2026, 4, 30): "closed",
    }
    assert funded == [  # exactly one "cash arrived" per funded period; none for the skip
        (D(2026, 3, 13), D(2026, 3, 13)),
        (D(2026, 4, 15), D(2026, 4, 20)),
        (D(2026, 4, 30), D(2026, 4, 30)),
    ]


def test_small_increase_does_not_fund(conn):
    _snapshot(conn, D(2026, 3, 12), 100)
    _snapshot(conn, D(2026, 3, 13), 599)  # +499
    assert contributions.cash_check(conn, "taxable", at_et(D(2026, 3, 13), 19, 5)) is None


def test_contribution_transaction_funds_even_if_cash_was_invested(conn):
    _snapshot(conn, D(2026, 3, 12), 100)
    _snapshot(conn, D(2026, 3, 16), 120)  # deposit already invested by the sync
    conn.execute(
        "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, amount,"
        " available_at) VALUES ('d1', 'taxable', '2026-03-13', 'CONTRIBUTION', 2500, %s)",
        (at_et(D(2026, 3, 16), 19),),
    )
    got = contributions.cash_check(conn, "taxable", at_et(D(2026, 3, 16), 19, 5))
    assert got and got["amount"] == 2500


def test_buy_candidates_run_the_evening_before_each_expected_date():
    days = {
        d.at.date()
        for d in due_between(D(2026, 3, 1), D(2026, 4, 30))
        if d.name == "buy-candidates"
    }
    assert days == {
        cal.buy_candidates_day(e)
        for e in cal.contribution_dates_between(D(2026, 3, 1), D(2026, 5, 1))
    }


def test_recheck_moved_or_new_news(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs, core.prices_daily, text.documents CASCADE")
        posted = at_et(D(2026, 3, 12), 19, 40)
        rid = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
            " ('buy-candidates', '2026-03-12', 'live', %s) RETURNING run_id",
            (posted,),
        ).fetchone()[0]
        for t, p0, p1 in (("MOVE", 100, 106), ("FLAT", 100, 101), ("NEWS", 100, 100)):
            c.execute(
                "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at,"
                " price_at_post) VALUES (%s, %s, 'pick', %s, %s)",
                (rid, t, posted, p0),
            )
            c.execute(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES (%s, '2026-03-16', %s, 'x', %s)",
                (t, p1, at_et(D(2026, 3, 16), 18)),
            )
        doc = c.execute(
            "INSERT INTO text.documents (source, doc_type, available_at, known_at, trust_tier)"
            " VALUES ('edgar', '8-K', %s, %s, 1) RETURNING doc_id",
            (at_et(D(2026, 3, 13), 9), at_et(D(2026, 3, 13), 9)),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO text.doc_tickers (doc_id, ticker, relevance) VALUES (%s, 'NEWS', 1.0)",
            (doc,),
        )
        lines = contributions.recheck(c, D(2026, 3, 13), at_et(D(2026, 3, 16), 19, 5))
        c.rollback()
    assert lines == ["- MOVE: moved +6.0% since it was posted", "- NEWS: 1 new filing/news item(s)"]
    msg = contributions.cash_arrived_message({"expected_date": D(2026, 3, 13)}, lines, 2)
    assert "Cash arrived" in msg and "MOVE" in msg
