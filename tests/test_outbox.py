"""P2.4: Outbox validation, FakeDiscord, and the Discord REST client against a mock API."""

import datetime as dt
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
    # the thread hangs off the last part, where the footer says to reply
    assert fake.threads == [(res.message_ids[-1], "Report March 13th, 2026 · run 7")]
    fake.post_in_thread(res.thread_id, "question")
    assert fake.posts[-1] == (f"thread:{res.thread_id}", "question")


def test_dates_read_as_words():
    from agent.outbox import humanize_dates, long_date

    assert [long_date(dt.date(2026, 12, d)) for d in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23, 31)] == [
        f"December {d}, 2026"
        for d in (
            "1st",
            "2nd",
            "3rd",
            "4th",
            "11th",
            "12th",
            "13th",
            "21st",
            "22nd",
            "23rd",
            "31st",
        )
    ]
    assert humanize_dates("closed at $285.39 on 2026-12-04.") == (
        "closed at $285.39 on December 4th, 2026."
    )
    assert sanitize("[GOOG | Finnhub | 2026-12-04]") == "[GOOG | Finnhub | December 4th, 2026]"
    assert humanize_dates("Follow up around 2026-12-20: check GOOGL") == (
        "Follow up around December 20th, 2026: check GOOGL"
    )
    for keep in (
        "2026-10-30T16:31:12",
        "2026-10-30:16",
        "v2026-12-07x",
        "2026-02-30",
        "id 12026-12-07",
    ):
        assert humanize_dates(keep) == keep


def test_short_month_dates_spelled_out():
    """Owner request 2026-12-12: "Dec 11" reads "December 11th" anywhere the bot writes it."""
    from agent.outbox import humanize_dates

    cases = {
        "The Dec 10 and Dec 11 reports both say": (
            "The December 10th and December 11th reports both say"
        ),
        "Dec 14 is a Monday": "December 14th is a Monday",
        "a council vote on Dec. 17.": "a council vote on December 17th.",
        "sold 2,398 shares on Dec. 8, at 350.37": "sold 2,398 shares on December 8th, at 350.37",
        "Sources: Q3 call (Oct 27), the 10-Q": "Sources: Q3 call (October 27th), the 10-Q",
        "next expected December 15, not the 14th": "next expected December 15th, not the 14th",
        "valid Dec 15\u201323": "valid December 15th\u201323rd",  # en dash
        "valid Dec 15-23": "valid December 15th-23rd",
        "on Sept 1 and Jan 2nd, 2027": "on September 1st and January 2nd, 2027",
        "December 15th, 2026": "December 15th, 2026",
        # combined with ISO dates (expanded first, never twice)
        "2026-12-04 and Nov 3": "December 4th, 2026 and November 3rd",
    }
    for raw, want in cases.items():
        assert humanize_dates(raw) == want, raw
    for keep in (
        "Dec 2026",  # a month and year
        "Mar 2026 notes",
        "may 5 analysts",  # lower case: a word, not a month
        "Dec 11:30 ET",  # a time
        "Dec 45",  # not a day
        "Jun 3.5% rise",
        "Mayor 5",
    ):
        assert humanize_dates(keep) == keep, keep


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
    assert calls[2][1].endswith(f"/messages/{res.message_ids[-1]}/threads")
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
