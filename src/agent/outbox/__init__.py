"""Outbox (P2.4): every post goes through :class:`Outbox`. Tests use :class:`FakeDiscord`;
simulations and build-time posts go to the test channels; live channels only after go-live.

Output validation before posting (project plan 12.3): mentions are never parsed
(``allowed_mentions: none``), @everyone/@here are neutralised, links are stripped (reports
carry citations, not URLs) and every message is checked against Discord's length limit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal, Protocol

from agent.config import DiscordChannels
from agent.inbox.http import HttpClient, SourceError

Channel = Literal["daily_report", "chat", "proposals", "log"]
API = "https://discord.com/api/v10"
LIMIT = 2000
URL = re.compile(r"https?://\S+|www\.\S+", re.I)


class OutboxError(RuntimeError):
    pass


def sanitize(text: str) -> str:
    text = URL.sub("[link removed]", text)
    text = re.sub(r"@(everyone|here)", "@​\\1", text)
    if len(text) > LIMIT:
        raise OutboxError(f"message of {len(text)} chars exceeds Discord's {LIMIT} limit")
    return text


@dataclass(frozen=True)
class PostResult:
    message_ids: list[str]
    thread_id: str | None = None


class Outbox(Protocol):
    def post(self, channel: Channel, text: str) -> str: ...

    def post_report(self, parts: list[str], thread_name: str) -> PostResult: ...


class DiscordOutbox:
    """Discord REST API. (The gateway bot for conversation uses discord.py, Phase 4.)"""

    def __init__(self, token: str, channels: DiscordChannels, http: HttpClient | None = None):
        self.channels = channels
        self.http = http or HttpClient("discord", rate=(4, 1.0))
        self._headers = {
            "Authorization": f"Bot {token}",
            "User-Agent": "DiscordBot (https://github.com/local/agent, 0.1)",
        }

    def _post(self, path: str, body: dict) -> dict:
        resp = self.http._client.post(f"{API}{path}", json=body, headers=self._headers)
        if resp.status_code == 429:
            retry = float(resp.headers.get("Retry-After", "1"))
            self.http.clock.sleep(min(retry, 30))
            resp = self.http._client.post(f"{API}{path}", json=body, headers=self._headers)
        if resp.status_code >= 400:
            raise OutboxError(f"discord: HTTP {resp.status_code} on {path.split('/')[1]}")
        return resp.json()

    def post(self, channel: Channel, text: str) -> str:
        cid = getattr(self.channels, channel)
        msg = self._post(
            f"/channels/{cid}/messages",
            {"content": sanitize(text), "allowed_mentions": {"parse": []}},
        )
        return msg["id"]

    def post_report(self, parts: list[str], thread_name: str) -> PostResult:
        cid = self.channels.daily_report
        clean = [sanitize(p) for p in parts]  # validate everything before posting anything
        ids = []
        for p in clean:
            msg = self._post(
                f"/channels/{cid}/messages", {"content": p, "allowed_mentions": {"parse": []}}
            )
            ids.append(msg["id"])
        thread = self._post(
            f"/channels/{cid}/messages/{ids[0]}/threads",
            {"name": thread_name[:100], "auto_archive_duration": 1440},
        )
        return PostResult(ids, thread["id"])


@dataclass
class FakeDiscord:
    """In-memory Outbox for tests. ``fail_times`` makes the next N posts raise."""

    posts: list[tuple[str, str]] = field(default_factory=list)
    threads: list[tuple[str, str]] = field(default_factory=list)
    fail_times: int = 0
    _next: int = 1000

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    def _maybe_fail(self) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise OutboxError("discord: HTTP 503 (fake)")

    def post(self, channel: Channel, text: str) -> str:
        self._maybe_fail()
        self.posts.append((channel, sanitize(text)))
        return self._id()

    def post_report(self, parts: list[str], thread_name: str) -> PostResult:
        clean = [sanitize(p) for p in parts]
        self._maybe_fail()
        ids = []
        for p in clean:
            self.posts.append(("daily_report", p))
            ids.append(self._id())
        tid = self._id()
        self.threads.append((ids[0], thread_name))
        return PostResult(ids, tid)


def discord_outbox(cfg) -> DiscordOutbox:
    from agent.secrets import get_secret

    return DiscordOutbox(get_secret("discord"), cfg.active_channels)


__all__ = [
    "DiscordOutbox",
    "FakeDiscord",
    "Outbox",
    "OutboxError",
    "PostResult",
    "SourceError",
    "sanitize",
]
