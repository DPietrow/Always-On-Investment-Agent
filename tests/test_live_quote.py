"""Live quotes for chat only (owner request 2026-12-07): real-time prices answer "where is X
trading", are never stored, and never reach reports, screening or simulations."""

import datetime as dt
import re
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from agent.chat.quote import LiveQuotes, QuoteError, market_state
from agent.chat.tools import SCHEMAS, ToolContext, ToolError, live_quote
from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient

D = dt.date
NOW = at_et(D(2026, 3, 13), 15, 36)  # Friday afternoon, market open
QUOTE = {
    "c": 129.91,
    "d": -8.9,
    "dp": -6.4116,
    "h": 133.375,
    "l": 126.54,
    "o": 133.375,
    "pc": 138.81,
    "t": int(at_et(D(2026, 3, 13), 15, 35).timestamp()),
}
ZEROS = {"c": 0, "d": None, "dp": None, "h": 0, "l": 0, "o": 0, "pc": 0, "t": 0}
SRC = Path(__file__).resolve().parents[1] / "src" / "agent"


def _quotes(handler, clock=None):
    clock = clock or SimClock(NOW)
    http = HttpClient(
        "finnhub-quote", transport=httpx.MockTransport(handler), clock=clock, max_attempts=2
    )
    return LiveQuotes("test-token", http, clock)


def test_quote_is_normalised_with_time_age_and_market_state():
    seen = []

    def handler(request):
        assert request.headers["X-Finnhub-Token"] == "test-token"
        assert request.url.path == "/api/v1/quote"
        seen.append(request.url.params["symbol"])
        return httpx.Response(200, json=QUOTE)

    q = _quotes(handler)("NVDA")
    assert q["price"] == 129.91 and q["change"] == -8.9 and q["change_pct"] == -6.41
    assert q["previous_close"] == 138.81 and (q["low"], q["high"]) == (126.54, 133.375)
    assert q["quote_time_et"] == "2026-03-13 15:35" and q["minutes_old"] == 1
    assert q["market"] == "open" and "not stored" in q["source"]
    _quotes(handler)("BRK-B")
    assert seen == ["NVDA", "BRK.B"]  # Finnhub spells share classes with a dot


def test_unknown_symbol_and_service_failure_raise():
    with pytest.raises(QuoteError, match="no live quote for ZZZZQ"):
        _quotes(lambda r: httpx.Response(200, json=ZEROS))("ZZZZQ")
    with pytest.raises(QuoteError, match="quote service failed"):
        _quotes(lambda r: httpx.Response(503, json={}))("NVDA")
    with pytest.raises(QuoteError, match="quote service failed"):
        _quotes(lambda r: httpx.Response(403, json={"error": "no access"}))("NVDA")


@pytest.mark.parametrize(
    ("now", "state"),
    [
        (at_et(D(2026, 3, 13), 9, 29), "closed"),  # before the open
        (at_et(D(2026, 3, 13), 9, 30), "open"),
        (at_et(D(2026, 3, 13), 16, 0), "closed"),  # at the close
        (at_et(D(2026, 3, 14), 12), "closed"),  # Saturday
        (at_et(D(2026, 12, 25), 12), "closed"),  # holiday
    ],
)
def test_market_state(now, state):
    assert market_state(now) == state


def _ctx(quote):
    return ToolContext("unused", NOW, quote=quote)


def test_tool_validates_and_falls_back_to_latest_price():
    q = _ctx(lambda t: {"ticker": t, "price": 1.0})
    assert live_quote(q, "$nvda") == {"ticker": "NVDA", "price": 1.0}
    with pytest.raises(ToolError, match="not a ticker"):
        live_quote(q, "not a ticker")
    with pytest.raises(ToolError, match="not available here; use latest_price"):
        live_quote(_ctx(None), "NVDA")

    def failing(t):
        raise QuoteError(f"no live quote for {t}")

    with pytest.raises(ToolError, match="no live quote for NVDA; use latest_price"):
        live_quote(_ctx(failing), "NVDA")
    assert "live_quote" in {s["name"] for s in SCHEMAS}


def test_reports_screening_and_simulations_never_use_live_quotes():
    """Only the chat (and the bot's wiring in cli.py) may touch live quotes: everything that
    builds packets, screens, ingests, evaluates or simulates stays on closing prices."""
    pattern = re.compile(r"chat\.quote|LiveQuotes|live_quote|/quote\b")
    allowed = {SRC / "chat" / "quote.py", SRC / "chat" / "tools.py", SRC / "chat" / "bot.py"}
    allowed |= {SRC / "cli.py"}
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if p not in allowed and pattern.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    # the pattern does find the chat's own uses, so an empty list means something
    assert all(pattern.search(p.read_text(encoding="utf-8")) for p in allowed)


def test_chat_answers_with_a_live_quote(migrated_dsn, reader_dsn):
    from agent.chat.bot import BotCore, Incoming
    from agent.llm import LLMClient

    usage = NS(input_tokens=500, output_tokens=50)
    results = []

    class Model:
        def __init__(self):
            self.turns = list(TURNS)

        def converse(self, prompt, messages, tools, max_tokens=4000):
            if messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
                results.append(messages[-1]["content"][0]["content"])
            return self.turns.pop(0)

    TURNS = [
        NS(
            stop_reason="tool_use",
            usage=usage,
            model="claude-sonnet-5-5",
            content=[NS(type="tool_use", id="q1", name="live_quote", input={"ticker": "NVDA"})],
        ),
        NS(
            stop_reason="end_turn",
            usage=usage,
            model="x",
            content=[NS(type="text", text="NVDA is at $129.91, down 6.41% today.")],
        ),
    ]

    sent = []
    bot = BotCore(
        "100000000000000002",
        reader_dsn,
        LLMClient(Model(), "chat", True, 45.0),
        SimClock(NOW),
        lambda where, text: sent.append(text) or "9001",
        quote=_quotes(lambda r: httpx.Response(200, json=QUOTE)),
    )
    bot.on_message(
        Incoming("1", "100000000000000022", None, "100000000000000002", "where's nvda now?", NOW)
    )
    assert '"price": 129.91' in results[0] and '"market": "open"' in results[0]
    assert sent and "129.91" in sent[-1]
