"""Discord bot (P4.1). ``BotCore`` holds all logic and is tested with fakes; ``run_bot`` is a
thin discord.py gateway adapter.

* Owner-only: every message or reaction from another user id is ignored (and not stored).
* Every owner and bot message is stored in ``agent.messages``; a report thread maps to its run.
* ✅ from the owner on a memory proposal confirms it; 👍/👎 on a report records a label.
* ✅ / ❌ on a [watch #N] message confirms or cancels a watchlist change.
* Reconnect catch-up: owner messages after the last stored id are fetched and answered once.
"""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psycopg

from agent import ratings, watchlist
from agent.chat import memory
from agent.chat.agent import Reply, respond
from agent.chat.progress import Progress
from agent.chat.tools import ToolContext
from agent.clock import Clock
from agent.evals import gate
from agent.llm import LLMClient
from agent.outbox import humanize_dates, sanitize
from agent.schedule import checks

CONFIRM = "✅"
DECLINE = "❌"
THUMBS = {"👍": "up", "👎": "down"}
REACTION_CATCHUP = 50  # recent bot messages per channel checked for missed ✅ on startup


@dataclass(frozen=True)
class Incoming:
    discord_id: str
    channel_id: str
    thread_id: str | None
    author_id: str
    content: str
    created_at: dt.datetime


@dataclass(frozen=True)
class Reaction:
    message_id: str
    emoji: str
    user_id: str


Sender = Callable[[str, str], str]  # (channel_or_thread_id, text) -> sent message id


class BotCore:
    def __init__(
        self,
        owner_id: str,
        reader_dsn: str,
        llm: LLMClient,
        clock: Clock,
        send: Sender,
        embedder=None,
        gate_repo: Path | None = None,
        gate_worktree: Path | None = None,
        publish: bool = False,
        notify=None,
        reranker=None,
        tools_dsn: str | None = None,
        fetcher=None,
        buyer=None,
        watchlist_seed: list[str] | None = None,
        quote=None,
        policy=None,
        open_thread: Callable[[str, str, str], str] | None = None,
    ) -> None:
        self.owner_id, self.reader_dsn, self.llm, self.clock = owner_id, reader_dsn, llm, clock
        self.send, self.embedder = send, embedder
        # P7.4: where an approved prompt is committed (a separate worktree; never pushed)
        self.gate_repo = gate_repo or Path(__file__).resolve().parents[3]
        self.gate_worktree = gate_worktree or (
            Path.home() / ".investment-agent" / "prompts-worktree"
        )
        # after an approved commit: push + open the PR, then e-mail the owner (notify)
        self.publish, self.notify = publish, notify
        self.reranker = reranker  # Haiku re-ranking for the search tool (None: hybrid order)
        # the chat tools' login (chat_reader: no broker tables). Without one, tool calls are
        # refused by the role check rather than run with the bot's broader agent_reader login
        self.tools_dsn = tools_dsn or reader_dsn
        # on-demand transcripts/filings for chat (agent.inbox.ondemand; its own ingest login)
        self.fetcher = fetcher
        # on-demand buy candidates from chat (runner.OnDemandBuyCandidates; 2 a day)
        self.buyer = buyer
        # the config watchlist; holdings and confirmed owner changes are added from the DB
        self.watchlist_seed = list(watchlist_seed or [])
        # live quotes for chat answers only (agent.chat.quote; never stored, never in reports)
        self.quote = quote
        self.policy = policy  # the screen's limits, for explaining scores
        # (channel_id, message_id, name) -> thread_id; set by run_bot (None in tests: no thread)
        self.open_thread = open_thread

    # -- storage ---------------------------------------------------------------------------

    def _store(
        self, conn, discord_id, channel_id, thread_id, run_id, author, body, at
    ) -> int | None:
        row = conn.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, thread_id, run_id, author, body,"
            " sent_at) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (discord_id) DO NOTHING"
            " RETURNING msg_id",
            (discord_id, channel_id, thread_id, run_id, author, body, at),
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _thread_run(conn, thread_id: str | None) -> int | None:
        if not thread_id:
            return None
        row = conn.execute(
            "SELECT run_id FROM agent.messages WHERE thread_id = %s AND run_id"
            " IS NOT NULL ORDER BY msg_id LIMIT 1",
            (thread_id,),
        ).fetchone()
        return row[0] if row else None

    # -- events ----------------------------------------------------------------------------

    def on_message(self, m: Incoming) -> Reply | None:
        if m.author_id != self.owner_id:
            return None  # owner-only: ignore everyone else entirely
        with psycopg.connect(self.reader_dsn) as conn:
            run_id = self._thread_run(conn, m.thread_id)
            msg_id = self._store(
                conn,
                m.discord_id,
                m.channel_id,
                m.thread_id,
                run_id,
                "owner",
                m.content,
                m.created_at,
            )
            conn.commit()
            if msg_id is None:
                return None  # already handled (e.g. seen again during catch-up)
            where = m.thread_id or m.channel_id
            back = checks.parse_away(m.content, self.clock.now())
            if back is not None:  # P5.3: no model call needed
                checks.record_away(conn, self.clock.now(), back, m.content)
                self._say(
                    conn,
                    where,
                    m.channel_id,
                    m.thread_id,
                    run_id,
                    f"Away noted until {back:%A, %Y-%m-%d}. I'll hold missing-report alerts "
                    "and greet you with a catch-up digest when you're back.",
                )
                conn.commit()
                return Reply("away noted")
            # the bot's own messages carry each proposal's current state, so an old proposal
            # (declined, done, waiting) is never read as live (owner report 2026-12-07)
            history = [
                (a, _with_status(conn, a, b))
                for a, b in conn.execute(
                    "SELECT author, body FROM agent.messages"
                    " WHERE coalesce(thread_id, channel_id) = %s"
                    " AND msg_id < %s ORDER BY msg_id DESC LIMIT 20",
                    (where, msg_id),
                ).fetchall()
            ][::-1]
            report = None
            if run_id:
                row = conn.execute(
                    "SELECT report_text FROM agent.runs WHERE run_id = %s", (run_id,)
                ).fetchone()
                report = row[0] if row else None
            try:  # best effort: a schedule glitch must not cost the answer
                from agent.chat.schedule_info import schedule_context

                schedule = schedule_context(conn, self.clock.now())
            except Exception as e:
                conn.rollback()
                _log_error("schedule_context", e)
                schedule = None
            ctx = ToolContext(
                self.tools_dsn,
                self.clock.now(),
                self.embedder,
                self.reranker,
                self.quote,
                self.policy,
            )
            progress = Progress(
                lambda text: self.send(where, sanitize(text)),
                getattr(self.fetcher, "estimate", None),
                getattr(self.buyer, "estimate", None),
            ).start()
            try:
                reply = respond(
                    self.llm,
                    ctx,
                    conn,
                    history,
                    m.content,
                    source_msg_id=msg_id,
                    thread_report=report,
                    fetcher=self.fetcher,
                    progress=progress,
                    buyer=self.buyer,
                    watchlist_seed=self.watchlist_seed,
                    schedule=schedule,
                )
            except Exception as e:
                progress.finish()
                conn.rollback()
                _log_error("on_message", e)
                self._say(
                    conn,
                    where,
                    m.channel_id,
                    m.thread_id,
                    run_id,
                    f"Sorry, I hit an error answering that ({type(e).__name__}). It's logged; "
                    "please try again or rephrase.",
                )
                conn.commit()
                return Reply(f"error: {type(e).__name__}")
            progress.finish()  # no "working on it" after the answer
            extras = (
                [memory.retire_message(i, c) for i, c in reply.retirements]
                + [memory.proposal_message(i, p) for i, p in reply.proposals]
                + [text for _, text in reply.watch]
            )
            if len(extras) == 1:  # one proposal: part of the answer (one message to ✅)
                merged = reply.text.rstrip() + "\n\n" + extras[0]
                answer = self._say(
                    conn, where, m.channel_id, m.thread_id, run_id, merged, tag=_tag(extras[0])
                )
            else:  # several: each needs its own message so each can get its own ✅
                answer = self._say(conn, where, m.channel_id, m.thread_id, run_id, reply.text)
                for e in extras:
                    self._say(conn, where, m.channel_id, m.thread_id, run_id, e)
            conn.commit()
            if reply.buy_run and not m.thread_id and answer:
                self._open_run_thread(conn, m.channel_id, answer[-1], *reply.buy_run)
                conn.commit()
        return reply

    def _open_run_thread(self, conn, channel_id, message_id, run_id: int, name: str) -> None:
        """The on-demand run's thread hangs off the chat's summary of it (owner request
        2026-12-12: the summary is where the owner reads on). Its first message links the
        thread to the run, so questions there get the full analysis as context. Best effort:
        without a thread the owner can still ask in #chat."""
        if self.open_thread is None:
            return
        try:
            tid = self.open_thread(channel_id, message_id, humanize_dates(name))
            text = f"Questions about this analysis go here (run {run_id}); I have the full text."
            sent = self.send(tid, sanitize(text))
            self._store(conn, sent, channel_id, tid, run_id, "agent", text, self.clock.now())
        except Exception as e:
            conn.rollback()
            _log_error("open_run_thread", e)

    def _say(self, conn, where, channel_id, thread_id, run_id, text, tag: str = "") -> list[str]:
        """``tag`` ([memory #N] / [retire #N]): recorded on every chunk of a long message, so
        the owner's ✅ counts on whichever part it lands. Returns the sent message ids."""
        ids = []
        for chunk in _chunks(text or "(no answer)"):
            sent = self.send(where, sanitize(chunk))
            body = chunk if (not tag or tag in chunk) else chunk + "\n" + tag
            self._store(conn, sent, channel_id, thread_id, run_id, "agent", body, self.clock.now())
            ids.append(sent)
        return ids

    def _ack(self, conn, message_id: str, item_id: int, what: str) -> None:
        """Say in the same channel/thread that the owner's ✅ or ❌ took effect (the chat model
        reads the history, and without this it kept calling confirmed items pending)."""
        where = conn.execute(
            "SELECT channel_id, thread_id FROM agent.messages WHERE discord_id = %s", (message_id,)
        ).fetchone()
        row = conn.execute(
            "SELECT kind, content FROM agent.memory_items WHERE item_id = %s", (item_id,)
        ).fetchone()
        if not where or not row:
            return
        kind, content = row
        label = kind.replace("_", " ")
        text = {
            "confirmed": f'✅ Done: {label} #{item_id} is now active: "{content}"',
            "retired": f'✅ Retired {label} #{item_id}: "{content}" (kept in history)',
            "declined": f'❌ Dropped: {label} #{item_id} won\'t be kept: "{content}"',
            "kept": f'❌ Kept: {label} #{item_id} stays active: "{content}"',
        }[what]
        self._say(conn, where[1] or where[0], where[0], where[1], None, text)

    def _reply_to(self, conn, message_id: str, text: str) -> None:
        """Post in the channel/thread of the reacted message."""
        row = conn.execute(
            "SELECT channel_id, thread_id FROM agent.messages WHERE discord_id = %s",
            (message_id,),
        ).fetchone()
        if row:
            self._say(conn, row[1] or row[0], row[0], row[1], None, text)

    def _proposal_text(self, pid: int) -> str:
        """The proposal's #proposals post (diagnosis and replay), for the PR description."""
        with psycopg.connect(self.reader_dsn) as conn:
            row = conn.execute(
                "SELECT body FROM agent.messages WHERE author = 'agent' AND body LIKE %s"
                " ORDER BY msg_id LIMIT 1",
                (f"%[proposal #{pid}]%",),
            ).fetchone()
        return row[0] if row else f"Proposal #{pid}"

    def on_reaction(self, r: Reaction, replay: bool = False) -> str | None:
        """``replay``: a ✅ seen again during startup catch-up; outcomes that change nothing
        (already decided) are not announced again."""
        if r.user_id != self.owner_id:
            return None
        with psycopg.connect(self.reader_dsn) as conn:
            row = conn.execute(
                "SELECT author, body, run_id FROM agent.messages WHERE discord_id = %s",
                (r.message_id,),
            ).fetchone()
            if not row or row[0] != "agent":
                return None
            _, body, run_id = row
            result = None
            item = memory.item_from_message(body)
            retire_id = memory.retire_from_message(body)
            proposal = gate.proposal_from_message(body)
            change = watchlist.change_from_message(body)
            if r.emoji in (CONFIRM, DECLINE) and change is not None:
                ok = (watchlist.confirm if r.emoji == CONFIRM else watchlist.decline)(
                    conn, change, self.clock.now()
                )
                if ok:  # already decided (a replay, a second reaction): nothing to say
                    text = watchlist.ack(conn, change, r.emoji == CONFIRM)
                    if text:
                        self._reply_to(conn, r.message_id, text)
                    result = "watch confirmed" if r.emoji == CONFIRM else "watch cancelled"
            elif r.emoji == CONFIRM and proposal is not None:
                pub = (
                    gate.publisher(self.gate_repo, self._proposal_text, self.notify)
                    if self.publish
                    else None
                )
                reply = gate.approve(
                    conn,
                    proposal,
                    self.clock.now(),
                    self.gate_repo,
                    self.gate_worktree,
                    publish=pub,
                )
                row = conn.execute(
                    "SELECT channel_id, thread_id FROM agent.messages WHERE discord_id = %s",
                    (r.message_id,),
                ).fetchone()
                unchanged = reply.endswith("(already decided, or it didn't pass the replay).")
                if not (replay and unchanged):
                    self._say(conn, row[1] or row[0], row[0], row[1], None, reply)
                result = "approved" if reply.startswith("✅") else "not approved"
            elif r.emoji == DECLINE and proposal is not None:
                reply = gate.reject(conn, proposal, self.clock.now())
                if reply:
                    self._reply_to(conn, r.message_id, reply)
                    result = "rejected"
            elif r.emoji == DECLINE and retire_id is not None:
                if not replay:  # nothing is stored for a kept rule: a replay would repeat it
                    self._ack(conn, r.message_id, retire_id, "kept")
                    result = "kept"
            elif r.emoji == DECLINE and item is not None:
                if memory.decline(conn, item, self.clock.now()):
                    self._ack(conn, r.message_id, item, "declined")
                    result = "declined"
            elif r.emoji == CONFIRM and retire_id is not None:
                result = "retired" if memory.retire(conn, retire_id, self.clock.now()) else None
                if result:
                    self._ack(conn, r.message_id, retire_id, "retired")
            elif r.emoji == CONFIRM and item is not None:
                result = "confirmed" if memory.confirm(conn, item, self.clock.now()) else None
                if result:
                    self._ack(conn, r.message_id, item, "confirmed")
            elif r.emoji in THUMBS and run_id is not None:
                # each thumb on each part is tracked; a report counts once (agent/ratings.py)
                kind = THUMBS[r.emoji]
                ok = ratings.record(conn, run_id, r.message_id, kind, True, self.clock.now())
                result = f"label {kind}" if ok else None
            conn.commit()
            return result

    def _rated_part(self, conn: psycopg.Connection, message_id: str) -> int | None:
        """The run of a bot message that belongs to a report (its parts and its thread)."""
        row = conn.execute(
            "SELECT run_id FROM agent.messages WHERE discord_id = %s AND author = 'agent'",
            (message_id,),
        ).fetchone()
        return row[0] if row else None

    def on_reaction_remove(self, r: Reaction) -> str | None:
        """The owner took a 👍/👎 off a report part: it no longer counts (owner 2026-12-08).
        The report stays rated while another of its parts still has a thumb."""
        if r.user_id != self.owner_id or r.emoji not in THUMBS:
            return None
        with psycopg.connect(self.reader_dsn) as conn:
            run_id = self._rated_part(conn, r.message_id)
            kind = THUMBS[r.emoji]
            if run_id is None or not ratings.record(
                conn, run_id, r.message_id, kind, False, self.clock.now()
            ):
                return None
            conn.commit()
            return f"label {kind} removed"

    def sync_thumbs(self, message_id: str, present: set[str]) -> list[str]:
        """Startup catch-up: make the recorded thumbs on one bot message match the owner's
        reactions on it now (added or taken off while the bot was offline)."""
        out = []
        with psycopg.connect(self.reader_dsn) as conn:
            run_id = self._rated_part(conn, message_id)
            if run_id is None:
                return out
            for emoji, kind in THUMBS.items():
                on = emoji in present
                if ratings.record(conn, run_id, message_id, kind, on, self.clock.now()):
                    out.append(f"label {kind}{'' if on else ' removed'}")
            conn.commit()
        return out

    def last_seen(self, channel_or_thread: str) -> str | None:
        with psycopg.connect(self.reader_dsn) as conn:
            row = conn.execute(
                "SELECT max(discord_id::numeric)::text FROM agent.messages"
                " WHERE coalesce(thread_id, channel_id) = %s",
                (channel_or_thread,),
            ).fetchone()
            return row[0]

    def catch_up(self, missed: list[Incoming]) -> int:
        """Handle owner messages missed while offline, oldest first; stored ones are skipped."""
        handled = 0
        for m in sorted(missed, key=lambda x: int(x.discord_id)):
            if self.on_message(m) is not None:
                handled += 1
        return handled


def _tag(text: str) -> str:
    m = (
        memory.MEMORY_TAG.search(text)
        or memory.RETIRE_TAG.search(text)
        or watchlist.WATCH_TAG.search(text)
    )
    return m[0] if m else ""


def _with_status(conn, author: str, body: str) -> str:
    if author != "agent":
        return body
    note = memory.status_note(conn, body)
    return f"{body}\n{note}" if note else body


def _log_error(where: str, e: BaseException) -> None:
    """Full traceback to the data folder's logs/bot.log (the bot runs without a console under
    Task Scheduler, so nothing else would show it)."""
    import contextlib as _cl
    import traceback

    from agent.clock import SystemClock

    with _cl.suppress(OSError):
        log_dir = Path.home() / ".investment-agent" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{SystemClock().now():%Y-%m-%d %H:%M:%S}"
        with (log_dir / "bot.log").open("a", encoding="utf-8") as fh:
            fh.write("--- " + stamp + " " + where + "\n")
            fh.write("".join(traceback.format_exception(e)))


def _chunks(text: str, limit: int = 1900) -> list[str]:
    from agent.generate.report import split_messages

    return split_messages(text, limit)


# ------------------------------------------------------------------- discord.py adapter


@contextlib.asynccontextmanager
async def _typing(channel):
    """Discord's typing indicator while the bot works; a failure to show it is ignored."""
    cm = None
    try:
        cm = channel.typing()
        await cm.__aenter__()
    except Exception:
        cm = None
    try:
        yield
    finally:
        if cm is not None:
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)


def run_bot(cfg, core_factory: Callable[[Sender], BotCore], once: bool = False) -> None:
    """Gateway connection. ``once``: connect, report the guild, catch up, and exit."""
    import asyncio

    import discord

    from agent.secrets import get_secret

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
    channels = cfg.active_channels
    watched = {channels.daily_report, channels.chat, channels.proposals}
    loop_ref: dict = {}

    def send(where: str, text: str) -> str:
        fut = asyncio.run_coroutine_threadsafe(_send(where, text), loop_ref["loop"])
        return fut.result(timeout=60)

    async def _send(where: str, text: str) -> str:
        ch = client.get_channel(int(where)) or await client.fetch_channel(int(where))
        msg = await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
        return str(msg.id)

    def open_thread(channel_id: str, message_id: str, name: str) -> str:
        fut = asyncio.run_coroutine_threadsafe(
            _open_thread(channel_id, message_id, name), loop_ref["loop"]
        )
        return fut.result(timeout=60)

    async def _open_thread(channel_id: str, message_id: str, name: str) -> str:
        ch = client.get_channel(int(channel_id)) or await client.fetch_channel(int(channel_id))
        msg = await ch.fetch_message(int(message_id))
        thread = await msg.create_thread(name=name[:100], auto_archive_duration=1440)
        return str(thread.id)

    core = core_factory(send)
    core.open_thread = open_thread

    def incoming(msg) -> Incoming | None:
        parent = getattr(msg.channel, "parent_id", None)
        channel_id = str(parent or msg.channel.id)
        if channel_id not in watched:
            return None
        return Incoming(
            str(msg.id),
            channel_id,
            str(msg.channel.id) if parent else None,
            str(msg.author.id),
            msg.content,
            msg.created_at,
        )

    @client.event
    async def on_ready():
        loop_ref["loop"] = asyncio.get_running_loop()
        guild = client.get_guild(int(cfg.discord.guild_id))
        print(f"bot connected as {client.user} to {guild.name if guild else '?'}")
        missed = []
        for cid in watched:
            ch = client.get_channel(int(cid))
            after = core.last_seen(cid)
            if ch is None:
                continue
            kwargs = {"after": discord.Object(int(after))} if after else {"limit": 20}
            async for msg in ch.history(**kwargs):
                inc = incoming(msg)
                if inc and inc.author_id == core.owner_id:
                    missed.append(inc)
        n = await asyncio.to_thread(core.catch_up, missed)
        print(f"catch-up: handled {n} missed owner message(s)")
        # ✅/❌ given while the bot was offline: replay them (confirm / retire / approve /
        # decline / reject are one-time and refuse a second time). 👍/👎 are synced instead:
        # the recorded thumbs on each message are made to match the owner's reactions now.
        done = []
        for cid in watched:
            ch = client.get_channel(int(cid))
            if ch is None:
                continue
            async for msg in ch.history(limit=REACTION_CATCHUP):
                if msg.author.id != client.user.id:
                    continue
                thumbs = set()
                for react in msg.reactions:
                    if str(react.emoji) in THUMBS:
                        async for user in react.users():
                            if str(user.id) == core.owner_id:
                                thumbs.add(str(react.emoji))
                done += await asyncio.to_thread(core.sync_thumbs, str(msg.id), thumbs)
                for react in msg.reactions:
                    emoji = str(react.emoji)
                    if emoji not in (CONFIRM, DECLINE):
                        continue
                    async for user in react.users():
                        if str(user.id) == core.owner_id:
                            res = await asyncio.to_thread(
                                core.on_reaction,
                                Reaction(str(msg.id), emoji, str(user.id)),
                                True,
                            )
                            if res:
                                done.append(res)
        print(f"catch-up: handled {len(done)} missed reaction change(s) {done}")
        if once:
            await client.close()

    @client.event
    async def on_message(msg):
        if msg.author.id == client.user.id:
            return
        inc = incoming(msg)
        if inc:
            try:
                async with _typing(msg.channel):  # "investment agent is typing..." meanwhile
                    await asyncio.to_thread(core.on_message, inc)
            except Exception as e:
                _log_error("on_message(outer)", e)
                with contextlib.suppress(Exception):
                    await msg.channel.send(
                        f"Sorry, something went wrong ({type(e).__name__}); it's logged.",
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

    @client.event
    async def on_raw_reaction_add(payload):
        await asyncio.to_thread(
            core.on_reaction,
            Reaction(str(payload.message_id), str(payload.emoji), str(payload.user_id)),
        )

    @client.event
    async def on_raw_reaction_remove(payload):
        await asyncio.to_thread(
            core.on_reaction_remove,
            Reaction(str(payload.message_id), str(payload.emoji), str(payload.user_id)),
        )

    client.run(get_secret("discord"), log_handler=None)
