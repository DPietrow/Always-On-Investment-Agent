"""Watchlist sync and chat changes (owner request 2026-12-07): config seed + current holdings +
owner adds - owner removals; changes take effect only on the owner's ✅."""

import datetime as dt
from pathlib import Path
from types import SimpleNamespace as NS

import psycopg
import pytest

from agent import watchlist as wl
from agent.chat.bot import BotCore, Incoming, Reaction
from agent.clock import SimClock, at_et
from agent.config import load_config
from agent.llm import LLMClient

pytestmark = pytest.mark.db
OWNER = "100000000000000002"
CHAT = "100000000000000022"
T = at_et(dt.date(2026, 3, 13), 10)
USAGE = NS(input_tokens=500, output_tokens=50)
SEED = ["AAPL", "VOO"]


@pytest.fixture
def db(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.watchlist_changes, agent.messages, core.broker_positions,"
            " core.securities CASCADE"
        )
        for t, name in [("AAPL", "Apple"), ("MSFT", "Microsoft"), ("NVDA", "Nvidia")]:
            c.execute("INSERT INTO core.securities VALUES (%s, 1, %s, %s)", (t, name, T))
        old, new = T - dt.timedelta(days=1), T
        rows = [
            (old, "AAPL", 5),
            (old, "TSLA", 2),  # sold since: only the latest snapshot counts
            (new, "AAPL", 5),
            (new, "NVDA", 3),
            (new, "$CASH", 100),
            (new, "SPAXX", 100),
            (new, "GONE", 0),  # zero quantity: not held
        ]
        for as_of, t, q in rows:
            c.execute(
                "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
                " cost_basis, market_value, available_at) VALUES (%s, 'taxable', %s, %s, 1, 1, %s)",
                (as_of, t, q, as_of),
            )
        c.commit()
    return migrated_dsn


def _decide(owner_dsn, cid, confirm=True):
    with psycopg.connect(owner_dsn) as c:
        (wl.confirm if confirm else wl.decline)(c, cid, T)
        c.commit()


def test_effective_is_seed_plus_holdings_without_cash(db):
    with psycopg.connect(db) as c:
        assert wl.held(c) == ["AAPL", "NVDA"]
        assert wl.entries(c, SEED) == [
            {"ticker": "AAPL", "why": "config"},
            {"ticker": "VOO", "why": "config"},
            {"ticker": "NVDA", "why": "holding"},
        ]


def test_changes_apply_only_after_confirmation(db, reader_dsn):
    with psycopg.connect(reader_dsn) as c:
        cid, text = wl.propose(c, "msft", "add", SEED, None, T)
        c.commit()
        assert "Add MSFT (Microsoft)" in text and f"[watch #{cid}]" in text
        assert "MSFT" not in wl.effective(c, SEED)  # proposed only
        assert wl.confirm(c, cid, T) and not wl.confirm(c, cid, T)  # once
        c.commit()
        assert wl.effective(c, SEED)[-1] == "MSFT"
        assert wl.entries(c, SEED)[-1] == {"ticker": "MSFT", "why": "added by you"}
        # a removal beats the seed and holdings; the latest decision per ticker wins
        r1, text = wl.propose(c, "NVDA", "remove", SEED, None, T)
        assert "you still hold it" in text
        r2, _ = wl.propose(c, "AAPL", "remove", SEED, None, T)
        assert wl.confirm(c, r1, T) and wl.decline(c, r2, T)
        c.commit()
        assert wl.effective(c, SEED) == ["AAPL", "VOO", "MSFT"]
        assert wl.removed(c) == ["NVDA"]
        back, _ = wl.propose(c, "NVDA", "add", SEED, None, T)
        assert wl.confirm(c, back, T)
        c.commit()
        assert "NVDA" in wl.effective(c, SEED) and wl.removed(c) == []


@pytest.mark.parametrize(
    ("ticker", "action", "error"),
    [
        ("AAPL", "add", "already on the watchlist"),
        ("ZZZZ", "add", "not a listed US security"),
        ("MSFT", "remove", "not on the watchlist"),
        ("not a ticker", "add", "not a ticker"),
        ("MSFT", "buy", "action must be"),
    ],
)
def test_bad_changes_are_refused(db, reader_dsn, ticker, action, error):
    with psycopg.connect(reader_dsn) as c, pytest.raises(wl.WatchlistError, match=error):
        wl.propose(c, ticker, action, SEED, None, T)


def test_reader_cannot_write_the_table_directly(db, reader_dsn):
    with psycopg.connect(reader_dsn) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute(
            "INSERT INTO agent.watchlist_changes (ticker, action, status, proposed_at,"
            " decided_at) VALUES ('MSFT', 'add', 'active', now(), now())"
        )


def test_ingest_role_follows_holdings_without_broker_access(db, role_dsn):
    with psycopg.connect(role_dsn("ingest_writer")) as c:
        assert wl.held(c) == ["AAPL", "NVDA"]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT market_value FROM core.broker_positions")


def test_with_watchlist_keeps_pending_work_and_fails_safe(db, role_dsn):
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    seed = list(cfg.universe.watchlist)
    with psycopg.connect(db) as c:
        c.execute("INSERT INTO core.securities VALUES ('PEND', 1, 'Pending', %s)", (T,))
        out = wl.with_watchlist(cfg, c)
        assert "NVDA" in out.universe.watchlist and "NVDA" in out.universe.tickers
        assert cfg.universe.watchlist == seed  # the original config is untouched
        c.rollback()  # the caller's own pending work was neither committed nor lost early
        assert (
            c.execute("SELECT count(*) FROM core.securities WHERE ticker='PEND'").fetchone()[0] == 0
        )
    with psycopg.connect(role_dsn("scheduler")) as c:  # no access: the config list stays
        assert wl.with_watchlist(cfg, c).universe.watchlist == seed
        assert c.execute("SELECT 1").fetchone() == (1,)  # the connection still works


def _tool(name, **args):
    return NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[NS(type="tool_use", id="w1", name=name, input=args)],
    )


def _text(t):
    return NS(stop_reason="end_turn", content=[NS(type="text", text=t)], usage=USAGE, model="x")


class Model:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.results = []

    def converse(self, prompt, messages, tools, max_tokens=4000):
        if messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
            self.results.append(messages[-1]["content"][0]["content"])
        return self.turns.pop(0)


class Sent:
    def __init__(self):
        self.items, self.n = [], 9000

    def __call__(self, where, text):
        self.n += 1
        self.items.append((where, text))
        return str(self.n)


def test_chat_watch_then_check_and_cross(db, reader_dsn):
    model = Model(
        _tool("propose_watchlist_change", ticker="MSFT", action="add"),
        _text("Sure."),
        _tool("list_watchlist"),
        _text("Here it is."),
        _tool("propose_watchlist_change", ticker="VOO", action="remove"),
        _text("OK."),
    )
    sent = Sent()
    bot = BotCore(
        OWNER,
        reader_dsn,
        LLMClient(model, "chat", True, 45.0),
        SimClock(T),
        sent,
        watchlist_seed=SEED,
    )
    bot.on_message(Incoming("1", CHAT, None, OWNER, "watch MSFT", T))
    assert len(sent.items) == 1 and "Sure." in sent.items[0][1]
    assert "Add MSFT (Microsoft) to your watchlist" in sent.items[0][1]
    assert bot.on_reaction(Reaction(str(sent.n), "✅", OWNER)) == "watch confirmed"
    assert sent.items[-1][1] == "✅ Done: MSFT is on your watchlist."
    assert bot.on_reaction(Reaction("9001", "✅", OWNER), replay=True) is None  # said once

    bot.on_message(Incoming("2", CHAT, None, OWNER, "what's on my watchlist?", T))
    assert '"MSFT", "why": "added by you"' in model.results[-1]

    bot.on_message(Incoming("3", CHAT, None, OWNER, "stop watching VOO", T))
    assert "Stop watching VOO?" in sent.items[-1][1]
    assert bot.on_reaction(Reaction(str(sent.n), "❌", OWNER)) == "watch cancelled"
    assert sent.items[-1][1].startswith("❌ Cancelled")
    with psycopg.connect(db) as c:
        assert wl.effective(c, SEED) == ["AAPL", "VOO", "NVDA", "MSFT"]
        from agent.schedule.digest import _needs_owner

        assert _needs_owner(c) == []
        # the chat model's history shows each proposal's state (owner report 2026-12-07)
        from agent.chat.memory import status_note

        add_text = next(t for _, t in sent.items if "Add MSFT" in t)
        drop_text = next(t for _, t in sent.items if "Stop watching VOO" in t)
        assert status_note(c, add_text).endswith(": done)")
        assert status_note(c, drop_text).endswith(": cancelled by the owner; never applied)")
        assert status_note(c, "no tags here") is None


def test_pending_changes_are_counted_as_waiting(db, reader_dsn):
    with psycopg.connect(reader_dsn) as c:
        wl.propose(c, "MSFT", "add", SEED, None, T)
        c.commit()
    from agent.schedule.digest import _needs_owner

    with psycopg.connect(db) as c:
        assert _needs_owner(c) == ["- 1 watchlist change(s) waiting for ✅ or ❌"]


def test_scheduled_jobs_see_the_effective_watchlist(db, role_dsn, monkeypatch):
    from agent import runner

    seen = {}
    monkeypatch.setitem(
        runner.HANDLERS, "report", lambda rt, ctx: seen.setdefault("wl", rt.cfg.universe.watchlist)
    )
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    cfg = cfg.model_copy(
        update={"universe": cfg.universe.model_copy(update={"watchlist": ["VOO"]})}
    )
    rt = runner.Runtime(cfg, "test", SimClock(T), role_dsn)
    assert runner.dispatch("report", rt, force=True, mark=False) == "success"
    assert seen["wl"] == ["VOO", "AAPL", "NVDA"]  # the seed plus current holdings
