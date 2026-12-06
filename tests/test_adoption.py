"""P6.6: synthetic adoption scenarios + the account-number scan."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.portfolio import CASH_TICKER
from agent.portfolio.adoption import label_all, scan_for_account_numbers

pytestmark = pytest.mark.db
D = dt.date
MON = D(2026, 3, 2)  # posts on Monday 2026-03-02; 10 trading days later is 2026-03-16


@pytest.fixture
def conn(migrated_dsn, role_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.adoption, agent.recommendations, agent.runs, core.broker_txns,"
            " core.broker_positions CASCADE"
        )
        run = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
            " ('report', %s, 'live', %s) RETURNING run_id",
            (MON, at_et(MON, 8, 30)),
        ).fetchone()[0]
        jan = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
            " ('report', '2026-01-05', 'live', %s) RETURNING run_id",
            (at_et(D(2026, 1, 5), 8, 30),),
        ).fetchone()[0]
        for t in ("ADOPT", "LATE", "PASS", "NOCASH", "SOLD"):
            day = MON if t != "SOLD" else D(2026, 1, 5)
            c.execute(
                "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
                " VALUES (%s, %s, 'pick', %s)",
                (run if t != "SOLD" else jan, t, at_et(day, 8, 31)),
            )
        c.commit()
    with psycopg.connect(role_dsn("evaluator")) as ev:
        yield ev, migrated_dsn


def _txn(dsn, key, day, action, ticker, amount=None):
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
            " quantity, amount, available_at) VALUES (%s, 'taxable', %s, %s, %s, 1, %s, %s)",
            (key, day, action, ticker, amount, at_et(day, 19)),
        )


def _labels(ev):
    rows = ev.execute(
        "SELECT coalesce(r.ticker, b.ticker), a.label FROM agent.adoption a"
        " LEFT JOIN agent.recommendations r USING (rec_id)"
        " LEFT JOIN core.broker_txns b ON b.txn_id = a.matched_txn_id"
    ).fetchall()
    return sorted(rows)


def test_scenarios(conn):
    ev, dsn = conn
    _txn(dsn, "t-adopt", D(2026, 3, 16), "BUY", "ADOPT")  # day 10: inside the window
    _txn(dsn, "t-late", D(2026, 3, 17), "BUY", "LATE")  # day 11: outside
    _txn(dsn, "t-off", D(2026, 3, 4), "BUY", "NEVER")  # never recommended
    _txn(dsn, "t-sold", D(2026, 3, 5), "SELL", "SOLD")  # recommended in January
    _txn(dsn, "t-dep", D(2026, 3, 13), "CONTRIBUTION", None, 2500)
    out = label_all(ev, "taxable", at_et(D(2026, 3, 20), 20), 500)
    labels = _labels(ev)
    assert ("ADOPT", "adopted") in labels
    assert ("LATE", "passed") in labels  # bought, but outside the 10-trading-day window
    assert ("PASS", "passed") in labels and ("NOCASH", "passed") in labels  # deposit arrived
    assert ("NEVER", "off_list") in labels and ("SOLD", "exited") in labels
    assert sum(out.values()) == len(labels)
    assert label_all(ev, "taxable", at_et(D(2026, 3, 21), 20), 500) == {}  # idempotent


def test_no_cash_when_no_deposit_and_little_cash(conn):
    ev, dsn = conn
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
            " market_value, available_at) VALUES (%s, 'taxable', %s, 120, 120, %s)",
            (at_et(D(2026, 3, 6), 19), CASH_TICKER, at_et(D(2026, 3, 6), 19)),
        )
    label_all(ev, "taxable", at_et(D(2026, 3, 20), 20), 500)
    assert ("NOCASH", "no_cash") in _labels(ev)


def test_open_window_is_not_labelled_yet(conn):
    ev, _ = conn
    assert label_all(ev, "taxable", at_et(D(2026, 3, 10), 20), 500).get("passed") is None


def test_scan_finds_planted_account_number(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        assert "agent.messages.body" not in scan_for_account_numbers(c, [])
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
            " VALUES ('scan-test', '1', 'owner', 'my account is Z12345678', now())"
        )
        hits = scan_for_account_numbers(c, ["555-123456-7"])
        assert hits.get("agent.messages.body") == 1
        c.rollback()
