"""P6.3: chat claims vs broker syncs; unclaimed trades asked about in the next report."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.portfolio import reconcile

pytestmark = pytest.mark.db
MON = dt.date(2026, 3, 9)


@pytest.fixture
def conn(migrated_dsn, role_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.trade_claims, core.broker_txns CASCADE")
        c.commit()
    with psycopg.connect(role_dsn("broker_sync")) as c:
        yield c


def _txn(conn, key, day, action, ticker):
    conn.execute(
        "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
        " quantity, available_at) VALUES (%s, 'taxable', %s, %s, %s, 1, %s)",
        (key, day, action, ticker, at_et(day, 19)),
    )


def _status(conn):
    return conn.execute(
        "SELECT source, ticker, status FROM agent.trade_claims ORDER BY claim_id"
    ).fetchall()


def test_claim_confirmed_by_next_sync(conn, role_dsn):
    with psycopg.connect(role_dsn("agent_reader")) as chat:
        reconcile.record_claim(chat, "exm", "buy", None, at_et(MON, 10))
        chat.commit()
    _txn(conn, "snaptrade:1", MON, "BUY", "EXM")
    assert reconcile.after_sync(conn, at_et(MON, 19)) == []
    assert _status(conn) == [("chat", "EXM", "confirmed")]


def test_claim_unseen_after_two_syncs_is_asked_once(conn):
    reconcile.record_claim(conn, "EXM", "sell", None, at_et(MON, 10))
    assert reconcile.after_sync(conn, at_et(MON, 19)) == []
    qs = reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=1), 19))
    assert len(qs) == 1 and "sold EXM" in qs[0] and "last 2 broker syncs" in qs[0]
    assert reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=2), 19)) == []
    assert _status(conn) == [("chat", "EXM", "asked")]


def test_buy_does_not_confirm_a_sell_claim(conn):
    reconcile.record_claim(conn, "EXM", "sell", None, at_et(MON, 10))
    _txn(conn, "snaptrade:2", MON, "BUY", "EXM")
    reconcile.after_sync(conn, at_et(MON, 19))
    assert ("chat", "EXM", "open") in _status(conn)
    assert ("broker", "EXM", "unclaimed") in _status(conn)


def test_unclaimed_recent_trades_only_then_report_question(conn, role_dsn):
    _txn(conn, "snaptrade:old", MON - dt.timedelta(days=60), "BUY", "OLD")
    _txn(conn, "snaptrade:new", MON, "BUY", "NEW")
    _txn(conn, "snaptrade:div", MON, "DIVIDEND", "NEW")
    reconcile.after_sync(conn, at_et(MON, 19))
    assert _status(conn) == [("broker", "NEW", "unclaimed")]
    with psycopg.connect(role_dsn("agent_reader")) as report:
        ids, text = reconcile.report_questions(report)
        assert "bought NEW (2026-03-09)" in text
        reconcile.mark_mentioned(report, ids, at_et(MON + dt.timedelta(days=1), 8, 31))
        report.commit()
        assert reconcile.report_questions(report) == ([], None)
    reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=1), 19))  # not re-flagged
    assert _status(conn) == [("broker", "NEW", "mentioned")]


def test_bad_claims_rejected(conn):
    with pytest.raises(ValueError):
        reconcile.record_claim(conn, "not a ticker!", "buy", None, at_et(MON, 10))
    with pytest.raises(ValueError):
        reconcile.record_claim(conn, "EXM", "short", None, at_et(MON, 10))


def test_chat_tool_records_claim(conn, role_dsn):
    from agent.chat.agent import Reply, ToolError, _write_tool

    with psycopg.connect(role_dsn("agent_reader")) as chat:
        out = _write_tool(
            chat,
            "record_trade_claim",
            {"ticker": "EXM", "side": "buy"},
            None,
            at_et(MON, 10),
            Reply(""),
        )
        assert "claim_id" in out
        with pytest.raises(ToolError):
            _write_tool(
                chat,
                "record_trade_claim",
                {"ticker": "??", "side": "buy"},
                None,
                at_et(MON, 10),
                Reply(""),
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):  # status only
            chat.execute("UPDATE agent.trade_claims SET ticker = 'X'")
    assert _status(conn) == [("chat", "EXM", "open")]
