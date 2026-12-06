"""Contracts for sources added after P1.3."""

import datetime as dt

from agent.clock import SystemClock
from agent.inbox.contracts import _require, contract
from agent.inbox.http import SourceError


@contract("roic")
def _roic(cfg) -> str:
    from agent.inbox.sources import roic
    from agent.inbox.sources.registry import build

    src = build("roic", cfg, SystemClock())
    calls = src.http.get_json(f"{roic.BASE}/list/AAPL", params={"apikey": src.api_key, "limit": 1})
    if not calls or not {"symbol", "year", "quarter", "date"} <= calls[0].keys():
        raise SourceError("roic: call list schema changed")
    t = src.http.get_json(
        f"{roic.BASE}/transcript/AAPL",
        params={"apikey": src.api_key, "year": calls[0]["year"], "quarter": calls[0]["quarter"]},
    )
    if not {"symbol", "year", "quarter", "date", "content"} <= t.keys():
        raise SourceError("roic: transcript schema changed")
    turns = roic.parse_turns(t["content"])
    sections = {x.section for x in turns}
    _require(
        turns and "qa" in sections and "prepared" in sections,
        "roic: transcript did not split into prepared remarks + Q&A",
    )
    return f"AAPL latest call: {len(turns)} turns, prepared+qa split ok"


@contract("finnhub")
def _finnhub(cfg) -> str:
    from agent.inbox.sources.registry import build

    clock = SystemClock()
    today = clock.today()
    src = build("finnhub", cfg, clock, today - dt.timedelta(days=7), today)
    news = src._get(
        "/company-news",
        symbol="AAPL",
        **{"from": (today - dt.timedelta(days=7)).isoformat(), "to": today.isoformat()},
    )
    _require(isinstance(news, list) and news, "finnhub: no AAPL news")
    if not {"id", "datetime", "headline", "related", "url"} <= news[0].keys():
        raise SourceError("finnhub: news item schema changed")
    rec = src._get("/stock/recommendation", symbol="AAPL")
    if not rec or not {"period", "strongBuy", "buy", "hold", "sell", "strongSell"} <= rec[0].keys():
        raise SourceError("finnhub: recommendation schema changed")
    earn = src._get("/stock/earnings", symbol="AAPL")
    if not earn or not {"period", "actual", "estimate", "surprisePercent"} <= earn[0].keys():
        raise SourceError("finnhub: earnings schema changed")
    cal = src._get(
        "/calendar/earnings",
        symbol="AAPL",
        **{"from": today.isoformat(), "to": (today + dt.timedelta(days=90)).isoformat()},
    )
    if "earningsCalendar" not in cal:
        raise SourceError("finnhub: calendar schema changed")
    return f"news {len(news)}, rec {len(rec)}, earnings {len(earn)}, calendar ok"
