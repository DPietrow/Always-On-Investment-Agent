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


def test_cash_sweep_never_asked_and_repeat_fills_grouped(conn, role_dsn):
    """Owner feedback 2026-12-07: SPAXX moves aren't decisions; two fills of one order read as
    one line."""
    _txn(conn, "snaptrade:mm1", MON, "BUY", "SPAXX")
    _txn(conn, "snaptrade:a1", MON, "BUY", "NEW")
    _txn(conn, "snaptrade:a2", MON, "BUY", "NEW")
    reconcile.after_sync(conn, at_et(MON, 19))
    assert ("broker", "SPAXX", "unclaimed") not in _status(conn)
    with psycopg.connect(role_dsn("agent_reader")) as report:
        _, text = reconcile.report_questions(report)
    assert "bought NEW (2026-03-09, 2 orders)" in text and "SPAXX" not in text
    assert "Reply here" in text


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


def test_sync_question_is_tagged_and_recorded_in_chat_history(conn, role_dsn, migrated_dsn):
    """Owner bug 2026-12-06: the question was posted but not stored, so the chat model didn't
    know what 'it did not, disregard that' referred to."""
    from types import SimpleNamespace as NS

    from agent import runner
    from agent.clock import SimClock
    from agent.outbox import FakeDiscord, humanize_dates

    cid = reconcile.record_claim(conn, "EXM", "buy", None, at_et(MON, 10))
    reconcile.after_sync(conn, at_et(MON, 19))
    (question,) = reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=1), 19))
    assert f"[claim #{cid}]" in question
    fake = FakeDiscord()
    cfg = NS(active_channels=NS(chat="100000000000000022"))
    rt = runner.Runtime(
        cfg, "test", SimClock(at_et(MON, 19)), role_dsn, outbox_factory=lambda: fake
    )
    with psycopg.connect(migrated_dsn) as c:
        c.execute("DELETE FROM agent.messages WHERE channel_id = '100000000000000022'")
        c.commit()
    runner._post_chat(rt, NS(conn=conn), question)  # broker_sync, as in the sync job
    assert fake.posts == [("chat", humanize_dates(question))]  # Discord shows "March 9th, 2026"
    with psycopg.connect(migrated_dsn) as c:
        assert c.execute(
            "SELECT author, body FROM agent.messages WHERE channel_id = '100000000000000022'"
        ).fetchall() == [("agent", question)]


def test_owner_can_retract_an_open_or_asked_claim_but_not_a_confirmed_one(conn, role_dsn):
    asked = reconcile.record_claim(conn, "EXM", "buy", None, at_et(MON, 10))
    reconcile.after_sync(conn, at_et(MON, 19))
    reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=1), 19))
    _txn(conn, "snaptrade:9", MON, "BUY", "ABC")
    done = reconcile.record_claim(conn, "ABC", "buy", None, at_et(MON, 10))
    reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=2), 19))
    conn.commit()
    with psycopg.connect(role_dsn("agent_reader")) as chat:  # the bot's writer login
        now = at_et(MON + dt.timedelta(days=3), 9)
        listed = {c["claim_id"]: c["status"] for c in reconcile.chat_claims(chat, now)}
        assert listed == {asked: "asked", done: "confirmed"}
        assert reconcile.retract_claim(chat, asked, now)
        assert not reconcile.retract_claim(chat, done, now)  # the broker confirmed it
        chat.commit()
    assert ("chat", "EXM", "retracted") in _status(conn)
    assert reconcile.after_sync(conn, at_et(MON + dt.timedelta(days=4), 19)) == []
