"""P2.4: Outbox validation, FakeDiscord, and the Discord REST client against a mock API."""

import json

import httpx
import pytest

from agent.clock import SystemClock
from agent.config import DiscordChannels
from agent.inbox.http import HttpClient
from agent.outbox import DiscordOutbox, FakeDiscord, OutboxError, sanitize

CH = DiscordChannels(
    daily_report="100000000000000021",
    chat="100000000000000022",
    proposals="100000000000000023",
    log="100000000000000024",
)


def test_sanitize_strips_links_and_mass_mentions():
    out = sanitize("See https://evil.example/x and www.bad.test now @everyone @here")
    assert "evil.example" not in out and "bad.test" not in out
    assert "@everyone" not in out and "@here" not in out


def test_sanitize_enforces_length():
    with pytest.raises(OutboxError):
        sanitize("x" * 2001)


def test_fake_discord_report_and_thread():
    fake = FakeDiscord()
    res = fake.post_report(["part one", "part two"], "Report 2026-03-13 · run 7")
    assert [p for _, p in fake.posts] == ["part one", "part two"]
    assert fake.threads == [(res.message_ids[0], "Report 2026-03-13 · run 7")]


def test_fake_discord_validates_all_parts_before_posting():
    fake = FakeDiscord()
    with pytest.raises(OutboxError):
        fake.post_report(["ok", "y" * 2500], "t")
    assert fake.posts == []  # nothing partial


def test_discord_rest_client():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append((request.method, request.url.path, body))
        assert request.headers["Authorization"] == "Bot test-token"
        if request.url.path.endswith("/threads"):
            return httpx.Response(201, json={"id": "900"})
        return httpx.Response(200, json={"id": str(500 + len(calls))})

    http = HttpClient("discord", transport=httpx.MockTransport(handler), clock=SystemClock())
    out = DiscordOutbox("test-token", CH, http)
    res = out.post_report(["**Daily report** see https://x.test", "more"], "Report · run 9")
    assert res.thread_id == "900" and len(res.message_ids) == 2
    first = calls[0]
    assert first[1] == f"/api/v10/channels/{CH.daily_report}/messages"
    assert first[2]["allowed_mentions"] == {"parse": []}
    assert "x.test" not in first[2]["content"]
    assert calls[2][1].endswith(f"/messages/{res.message_ids[0]}/threads")
    out.post("log", "job failed")
    assert calls[-1][1] == f"/api/v10/channels/{CH.log}/messages"


def test_discord_errors_raise():
    def handler(request):
        return httpx.Response(403, json={"message": "Missing Access"})

    http = HttpClient("discord", transport=httpx.MockTransport(handler), clock=SystemClock())
    with pytest.raises(OutboxError, match="403"):
        DiscordOutbox("t", CH, http).post("log", "hi")


def test_only_this_repos_pull_request_links_survive():
    from agent.outbox import sanitize

    ok = "https://github.com/DPietrow/Always-On-Investment-Agent/pull/12"
    assert sanitize(f"PR: {ok}") == f"PR: {ok}"
    for bad in (
        "https://github.com/evil/Always-On-Investment-Agent/pull/1",
        "https://github.com/DPietrow/Always-On-Investment-Agent/pull/1/files?x=evil.com",
        "https://free-picks.example/claim",
    ):
        assert "[link removed]" in sanitize(f"see {bad}")
