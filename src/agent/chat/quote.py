"""Live quotes for chat only (owner request 2026-12-07).

"Where is NVDA trading right now?" gets Finnhub's real-time quote (free tier, US listings).
Chat only, by design: the quote is handed to the chat model and never stored, so reports,
screening, packets and simulations keep using end-of-day closes and stay reproducible. Only
the bot builds a :class:`LiveQuotes`; nothing under ``agent.generate``, ``agent.inbox`` or
``agent.sim`` imports this module (tests/test_live_quote.py checks).
"""

from __future__ import annotations

import datetime as dt

from agent.clock import ET, Clock, SystemClock
from agent.inbox.http import HttpClient, SourceError
from agent.inbox.sources.finnhub import BASE, finnhub_symbol
from agent.schedule import calendar as cal

RATE = (30, 60.0)  # well under the free tier's 60/minute, shared with the evening ingest


class QuoteError(RuntimeError):
    """No quote for this symbol, or the quote service failed."""


def market_state(now: dt.datetime) -> str:
    day = now.astimezone(ET).date()
    if cal.is_trading_day(day) and cal.market_open(day) <= now < cal.market_close(day):
        return "open"
    return "closed"


class LiveQuotes:
    def __init__(self, token: str, http: HttpClient | None = None, clock: Clock | None = None):
        self.clock = clock or SystemClock()
        self.token = token
        self.http = http or HttpClient(
            "finnhub-quote", rate=RATE, clock=self.clock, max_attempts=2, timeout=10.0
        )

    def __call__(self, ticker: str) -> dict:
        try:
            q = self.http.get_json(
                f"{BASE}/quote",
                params={"symbol": finnhub_symbol(ticker)},
                headers={"X-Finnhub-Token": self.token},
            )
        except SourceError as e:
            raise QuoteError(f"the quote service failed ({e.status or 'no response'})") from None
        if not isinstance(q, dict) or not q.get("t") or not q.get("c"):
            raise QuoteError(f"no live quote for {ticker}")  # unknown symbols come back as zeros
        now = self.clock.now()
        at = dt.datetime.fromtimestamp(q["t"], ET)
        return {
            "ticker": ticker,
            "price": q["c"],
            "change": q.get("d"),
            "change_pct": round(q["dp"], 2) if q.get("dp") is not None else None,
            "previous_close": q.get("pc"),
            "open": q.get("o"),
            "high": q.get("h"),
            "low": q.get("l"),
            "quote_time_et": at.strftime("%Y-%m-%d %H:%M"),
            "minutes_old": max(0, round((now - at).total_seconds() / 60)),
            "market": market_state(now),
            "source": "Finnhub real-time quote (not stored; reports use closing prices)",
        }
