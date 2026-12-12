"""P4.1: BotCore with fakes: owner-only, storage, thread->run mapping, reactions, catch-up."""

import datetime as dt
from types import SimpleNamespace as NS

import psycopg
import pytest

from agent.chat.bot import BotCore, Incoming, Reaction
from agent.clock import SimClock, at_et
from agent.llm import LLMClient

pytestmark = pytest.mark.db
OWNER, STRANGER = "100000000000000002", "100000000000000099"
CHAT, THREAD = "100000000000000022", "100000000000000555"
T = at_et(dt.date(2026, 3, 13), 10)
USAGE = NS(input_tokens=500, output_tokens=50)


def text(t):
    return NS(
        stop_reason="end_turn",
        content=[NS(type="text", text=t)],
        usage=USAGE,
        model="claude-sonnet-5-5",
    )


def propose():
    return NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[
            NS(
                type="tool_use",
                id="t1",
                name="propose_memory",
                input={
                    "kind": "constraint",
                    "content": "No defense stocks",
                    "structured": {"type": "exclude_sector", "value": "defense"},
                },
            )
        ],
    )


class Model:
    def __init__(self, *turns):
        self.turns, self.calls = list(turns), 0

    def converse(self, prompt, messages, tools, max_tokens=4000):
        self.calls += 1
        self.last = messages
        return self.turns.pop(0)


class Sent:
    def __init__(self):
        self.items, self.n = [], 9000

    def __call__(self, where, text):
        self.n += 1
        self.items.append((where, text))
        return str(self.n)


@pytest.fixture
def setup(migrated_dsn, reader_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE agent.messages, agent.memory_items, agent.runs, agent.away_periods CASCADE"
        )
        run_id = c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, report_text,"
            " created_at) VALUES ('report', '2026-03-13', 'simulated',"
            " 'REPORT BODY', %s) RETURNING run_id",
            (T,),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, thread_id, run_id, author,"
            " body, sent_at) VALUES ('8000', %s, %s, %s, 'agent', 'report', %s)",
            ("100000000000000021", THREAD, run_id, T),
        )
        c.commit()
    return reader_dsn, run_id, migrated_dsn


def core(reader_dsn, model, sent):
    return BotCore(OWNER, reader_dsn, LLMClient(model, "chat", True, 45.0), SimClock(T), sent)


def msg(i, author=OWNER, content="hello", thread=None):
    return Incoming(str(i), CHAT, thread, author, content, T)


def test_on_demand_run_thread_opens_on_the_chat_summary(setup):
    """Owner request 2026-12-12: the run's thread hangs off the chat's summary of it, and a
    question there gets the posted analysis as context."""
    reader, run_id, _ = setup
    buy = NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[NS(type="tool_use", id="b1", name="run_buy_candidates", input={})],
    )
    model, sent, opened = Model(buy, text("Picks: NUE and GOOG.")), Sent(), []

    def buyer(check_only=False):
        return {"status": "posted", "run_id": run_id, "thread_name": "Buy candidates 2026-03-13"}

    def open_thread(channel_id, message_id, name):
        opened.append((channel_id, message_id, name))
        return THREAD + "9"

    bot = BotCore(
        OWNER,
        reader,
        LLMClient(model, "chat", True, 45.0),
        SimClock(T),
        sent,
        buyer=buyer,
        open_thread=open_thread,
    )
    bot.on_message(msg(20, content="run buy candidates now"))
    summary_id = next(str(9000 + i + 1) for i, s in enumerate(sent.items) if "NUE" in s[1])
    assert opened == [(CHAT, summary_id, "Buy candidates March 13th, 2026")]
    assert sent.items[-1][0] == THREAD + "9" and f"run {run_id}" in sent.items[-1][1]
    asked = Model(text("NUE because..."))
    core(reader, asked, Sent()).on_message(msg(21, content="why NUE?", thread=THREAD + "9"))
    assert "REPORT BODY" in asked.last[-1]["content"]
    # no thread opener (tests, evals) or a question asked inside a thread: no thread, no error
    plain = Sent()
    BotCore(
        OWNER,
        reader,
        LLMClient(Model(buy, text("ok")), "chat", True, 45.0),
        SimClock(T),
        plain,
        buyer=buyer,
    ).on_message(msg(22, content="again"))
    assert all(w == CHAT for w, _ in plain.items)


def test_strangers_are_ignored_and_not_stored(setup):
    reader, _, owner = setup
    model, sent = Model(), Sent()
    assert core(reader, model, sent).on_message(msg(1, STRANGER, "buy everything")) is None
    assert model.calls == 0 and sent.items == []
    with psycopg.connect(owner) as c:
        assert (
            c.execute("SELECT count(*) FROM agent.messages WHERE author='owner'").fetchone()[0] == 0
        )


def test_owner_message_answered_and_stored(setup):
    reader, _, owner = setup
    sent = Sent()
    core(reader, Model(text("Hi there")), sent).on_message(msg(2))
    assert sent.items == [(CHAT, "Hi there")]
    with psycopg.connect(owner) as c:
        rows = c.execute(
            "SELECT author, body FROM agent.messages WHERE channel_id=%s ORDER BY msg_id", (CHAT,)
        ).fetchall()
    assert rows == [("owner", "hello"), ("agent", "Hi there")]


def test_thread_maps_to_run_and_report_is_context(setup):
    reader, run_id, owner = setup
    model = Model(text("About that report..."))
    core(reader, model, Sent()).on_message(msg(3, content="Why this pick?", thread=THREAD))
    assert "REPORT BODY" in model.last[-1]["content"]
    with psycopg.connect(owner) as c:
        assert (
            c.execute("SELECT run_id FROM agent.messages WHERE discord_id='3'").fetchone()[0]
            == run_id
        )


def test_proposal_then_owner_check_confirms(setup):
    reader, _, owner = setup
    sent = Sent()
    bot = core(reader, Model(propose(), text("Noted.")), sent)
    bot.on_message(msg(4, content="Exclude defense stocks"))
    proposal_msg_id = str(sent.n)
    assert "React ✅" in sent.items[-1][1]
    assert bot.on_reaction(Reaction(proposal_msg_id, "✅", STRANGER)) is None
    assert bot.on_reaction(Reaction(proposal_msg_id, "✅", OWNER)) == "confirmed"
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT status FROM agent.memory_items").fetchone()[0] == "active"


def test_retirement_needs_owner_check(setup):
    reader, _, owner = setup
    sent = Sent()
    bot = core(reader, Model(propose(), text("Noted.")), sent)
    bot.on_message(msg(20, content="Exclude defense stocks"))
    bot.on_reaction(Reaction(str(sent.n), "✅", OWNER))
    with psycopg.connect(owner) as c:
        item = c.execute("SELECT item_id FROM agent.memory_items").fetchone()[0]
    retire_turn = NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[NS(type="tool_use", id="t2", name="propose_retirement", input={"item_id": item})],
    )
    bot.llm.backend.turns += [retire_turn, text("Asked you to confirm.")]
    bot.on_message(msg(21, content="Drop my defense rule"))
    assert "[retire #" in sent.items[-1][1]
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT status FROM agent.memory_items").fetchone()[0] == "active"
    assert bot.on_reaction(Reaction(str(sent.n), "✅", OWNER)) == "retired"
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT status FROM agent.memory_items").fetchone()[0] == "retired"


def test_away_command(setup):
    reader, _, owner = setup
    model, sent = Model(), Sent()
    core(reader, model, sent).on_message(msg(30, content="/away until Monday"))
    assert model.calls == 0 and "Away noted until Monday, March 16th, 2026" in sent.items[-1][1]
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT count(*) FROM agent.away_periods").fetchone()[0] == 1


def test_thumbs_on_report_records_label(setup):
    reader, run_id, owner = setup
    bot = core(reader, Model(), Sent())
    assert bot.on_reaction(Reaction("8000", "👍", OWNER)) == "label up"
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT run_id, reaction FROM agent.human_labels").fetchone() == (
            run_id,
            "up",
        )


def test_one_rating_per_report_and_unreacting_unrates(setup):
    """Owner 2026-12-08: a report posts in several parts; 👍 on each is still one rating, the
    newest thumb still standing wins, and taking every thumb off leaves the report unrated."""
    from agent.evals.judge import gather
    from agent.evals.scoreboard import calibration
    from agent.ratings import report_ratings

    reader, run_id, owner = setup
    with psycopg.connect(owner) as c:
        c.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, thread_id, run_id, author,"
            " body, sent_at) VALUES ('8001', %s, %s, %s, 'agent', 'report part 2', %s)",
            ("100000000000000021", THREAD, run_id, T),
        )
        c.execute(
            "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
            " verifier_version, created_at) VALUES (%s, 2, 'groundedness', 5, true, 'v0', %s)",
            (run_id, T),
        )
    clock = SimClock(T)
    bot = BotCore(OWNER, reader, LLMClient(Model(), "chat", True, 45.0), clock, Sent())

    def rating():
        clock.advance(dt.timedelta(minutes=1))
        with psycopg.connect(owner) as c:
            return report_ratings(c, T - dt.timedelta(days=1), clock.now()).get(run_id)

    assert bot.on_reaction(Reaction("8000", "👍", OWNER)) == "label up"
    assert bot.on_reaction(Reaction("8001", "👍", OWNER)) == "label up"
    assert bot.on_reaction(Reaction("8001", "👍", OWNER)) is None  # a repeat: nothing stored
    assert rating() == "up"
    with psycopg.connect(owner) as c:  # both parts 👍: still one rated report everywhere
        assert gather(c, clock.now())["owner_labels"]["counts"] == {"up": 1}
        assert calibration(c, T - dt.timedelta(days=1), clock.now()).n == 1
    assert bot.on_reaction_remove(Reaction("8000", "👍", OWNER)) == "label up removed"
    assert rating() == "up"  # part 2 still has 👍
    assert bot.on_reaction(Reaction("8000", "👎", OWNER)) == "label down"
    assert rating() == "down"  # the newest standing thumb wins
    assert bot.on_reaction_remove(Reaction("8000", "👎", OWNER)) == "label down removed"
    assert rating() == "up"  # back to part 2's 👍
    assert bot.on_reaction_remove(Reaction("8001", "👍", OWNER)) == "label up removed"
    assert rating() is None  # every thumb off: unrated
    assert bot.on_reaction_remove(Reaction("8001", "👍", OWNER)) is None  # nothing to remove
    assert bot.on_reaction_remove(Reaction("8001", "👍", "999")) is None  # not the owner
    with psycopg.connect(owner) as c:
        assert gather(c, clock.now())["owner_labels"]["counts"] == {}
        assert calibration(c, T - dt.timedelta(days=1), clock.now()).n == 0


def test_startup_sync_matches_thumbs_changed_while_offline(setup):
    from agent.ratings import report_ratings

    reader, run_id, owner = setup
    clock = SimClock(T)
    bot = BotCore(OWNER, reader, LLMClient(Model(), "chat", True, 45.0), clock, Sent())
    assert bot.on_reaction(Reaction("8000", "👍", OWNER)) == "label up"
    clock.advance(dt.timedelta(minutes=1))
    # offline: the owner swapped 👍 for 👎; the catch-up sees only 👎 on the message now
    assert bot.sync_thumbs("8000", {"👎"}) == ["label up removed", "label down"]
    assert bot.sync_thumbs("8000", {"👎"}) == []  # already in step
    assert bot.sync_thumbs("123", {"👍"}) == []  # not a bot message of a report
    with psycopg.connect(owner) as c:
        assert report_ratings(c, T, clock.now() + dt.timedelta(1)) == {run_id: "down"}


def test_catch_up_handles_missed_once(setup):
    reader, _, _ = setup
    sent = Sent()
    bot = core(reader, Model(text("a"), text("b")), sent)
    missed = [msg(11, content="second"), msg(10, content="first")]
    assert bot.catch_up(missed) == 2
    assert bot.catch_up(missed) == 0  # already stored: not answered twice
    assert bot.last_seen(CHAT) == str(sent.n)


def test_one_proposal_is_one_message_and_check_is_acknowledged(setup):
    """H15: the answer and the proposal came as two messages, and after the owner's ✅ the bot
    said nothing, so the chat model kept calling confirmed items pending."""
    reader, _, owner = setup
    sent = Sent()
    bot = core(reader, Model(propose(), text("I'll propose that.")), sent)
    bot.on_message(msg(30, content="Exclude defense stocks"))
    assert len(sent.items) == 1
    only = sent.items[0][1]
    assert "I'll propose that." in only and "[memory #" in only
    assert bot.on_reaction(Reaction(str(sent.n), "✅", OWNER)) == "confirmed"
    assert len(sent.items) == 2 and "is now active" in sent.items[-1][1]
    # replaying the same ✅ (startup catch-up) changes nothing and says nothing
    assert bot.on_reaction(Reaction("9001", "✅", OWNER), replay=True) is None
    assert len(sent.items) == 2
    with psycopg.connect(owner) as c:
        bodies = [
            b
            for (b,) in c.execute(
                "SELECT body FROM agent.messages WHERE author='agent' AND channel_id=%s"
                " ORDER BY msg_id",
                (CHAT,),
            )
        ]
    assert "is now active" in bodies[-1]  # in the history the chat model reads


def test_slow_answer_acknowledged_first_and_not_stored(setup):
    reader, _, owner = setup
    fetch = NS(type="tool_use", id="f1", name="fetch_company_documents", input={"ticker": "GOOGL"})
    model = Model(
        NS(stop_reason="tool_use", usage=USAGE, model="claude-sonnet-5-5", content=[fetch]),
        text("Evaluation."),
    )

    class Fetcher:
        def __call__(self, ticker):
            return {"ticker": ticker, "status": "success", "documents": []}

        def estimate(self, ticker):
            return 50.0

    sent = Sent()
    bot = BotCore(
        OWNER,
        reader,
        LLMClient(model, "chat", True, 45.0),
        SimClock(T),
        sent,
        fetcher=Fetcher(),
    )
    bot.on_message(msg(3, content="Full evaluation of Google?"))
    assert len(sent.items) == 2
    assert "downloading" in sent.items[0][1] and "about a minute" in sent.items[0][1]
    assert sent.items[1] == (CHAT, "Evaluation.")
    with psycopg.connect(owner) as c:
        rows = c.execute(
            "SELECT author, body FROM agent.messages WHERE channel_id=%s ORDER BY msg_id", (CHAT,)
        ).fetchall()
    assert rows == [("owner", "Full evaluation of Google?"), ("agent", "Evaluation.")]


def test_owner_cross_drops_a_proposal_with_acknowledgement(setup):
    """Owner request 2026-12-07: ❌ declines; it's acknowledged and no longer waiting."""
    reader, _, owner = setup
    sent = Sent()
    bot = core(reader, Model(propose(), text("Noted.")), sent)
    bot.on_message(msg(40, content="Exclude defense stocks"))
    proposal_msg_id = str(sent.n)
    assert "❌ to drop it" in sent.items[-1][1]
    assert bot.on_reaction(Reaction(proposal_msg_id, "❌", STRANGER)) is None
    assert bot.on_reaction(Reaction(proposal_msg_id, "❌", OWNER)) == "declined"
    assert sent.items[-1][1].startswith("❌ Dropped: constraint #")
    assert bot.on_reaction(Reaction(proposal_msg_id, "❌", OWNER), replay=True) is None
    assert bot.on_reaction(Reaction(proposal_msg_id, "✅", OWNER)) is None  # can't revive it
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT status FROM agent.memory_items").fetchone()[0] == "declined"
        from agent.schedule.digest import _needs_owner

        assert _needs_owner(c) == []  # not counted as waiting


def test_owner_cross_keeps_a_rule_up_for_retirement(setup):
    reader, _, owner = setup
    sent = Sent()
    bot = core(reader, Model(propose(), text("Noted.")), sent)
    bot.on_message(msg(50, content="Exclude defense stocks"))
    bot.on_reaction(Reaction(str(sent.n), "✅", OWNER))
    with psycopg.connect(owner) as c:
        item = c.execute("SELECT item_id FROM agent.memory_items").fetchone()[0]
    retire_turn = NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[NS(type="tool_use", id="t2", name="propose_retirement", input={"item_id": item})],
    )
    bot.llm.backend.turns += [retire_turn, text("Asked you to confirm.")]
    bot.on_message(msg(51, content="Drop my defense rule"))
    retire_msg = str(sent.n)
    assert "❌ to keep it" in sent.items[-1][1]
    n = len(sent.items)
    assert bot.on_reaction(Reaction(retire_msg, "❌", OWNER), replay=True) is None  # silent
    assert len(sent.items) == n
    assert bot.on_reaction(Reaction(retire_msg, "❌", OWNER)) == "kept"
    assert sent.items[-1][1].startswith(f"❌ Kept: constraint #{item} stays active")
    with psycopg.connect(owner) as c:
        assert c.execute("SELECT status FROM agent.memory_items").fetchone()[0] == "active"


def tool(name, **args):
    return NS(
        stop_reason="tool_use",
        usage=USAGE,
        model="claude-sonnet-5-5",
        content=[NS(type="tool_use", id=f"t-{name}", name=name, input=args)],
    )


def _item(owner_dsn):
    with psycopg.connect(owner_dsn) as c:
        return c.execute("SELECT item_id, status FROM agent.memory_items").fetchone()


def test_old_proposals_carry_their_current_state_in_the_history(setup):
    """Owner report 2026-12-07: a follow-up note declined with ❌ before ❌ was acknowledged in
    the chat kept being cited as "your note". The model now sees each proposal's state."""
    reader, _, owner = setup
    sent = Sent()
    core(reader, Model(propose(), text("Noted.")), sent).on_message(msg(50, content="No defense"))
    item, _ = _item(owner)
    with psycopg.connect(reader) as r:  # declined with no acknowledgement in the chat
        from agent.chat import memory

        assert memory.decline(r, item, T)
        r.commit()
    model = Model(text("ok"))
    core(reader, model, sent).on_message(msg(51, content="what notes do I have?"))
    seen = str(model.last)
    assert f"[memory #{item}]" in seen
    assert f"(status now: memory #{item}: declined by the owner; never active)" in seen


def test_owner_can_withdraw_a_pending_proposal_from_chat(setup):
    reader, _, owner = setup
    sent = Sent()
    core(reader, Model(propose(), text("Noted.")), sent).on_message(msg(60, content="No defense"))
    item, status = _item(owner)
    assert status == "proposed"
    results = []

    class Recorder(Model):
        def converse(self, prompt, messages, tools, max_tokens=4000):
            if messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
                results.append(messages[-1]["content"][0]["content"])
            return super().converse(prompt, messages, tools, max_tokens)

    model = Recorder(
        tool("list_memory"),
        tool("withdraw_memory_proposal", item_id=item),
        tool("withdraw_memory_proposal", item_id=item),
        text("Dropped it."),
    )
    core(reader, model, sent).on_message(msg(61, content="Disregard that note."))
    assert f'"pending": [{{"item_id": {item}' in results[0] and '"active": []' in results[0]
    assert "withdrawn (declined; never active)" in results[1]
    assert "is not waiting for ✅ (declined by the owner; never active)" in results[2]
    assert _item(owner)[1] == "declined"
    with psycopg.connect(owner) as c:
        from agent.schedule.digest import _needs_owner

        assert _needs_owner(c) == []  # no longer counted as waiting
