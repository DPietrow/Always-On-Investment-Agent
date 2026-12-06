"""Live contract tests (``agent contract <source>``): one real call per source, validated
against the expected schema. Run on demand, never in CI. A changed API fails here first."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from agent.clock import SystemClock
from agent.config import AppConfig

Contract = Callable[[AppConfig], str]
CONTRACTS: dict[str, Contract] = {}


def contract(name: str) -> Callable[[Contract], Contract]:
    def deco(fn: Contract) -> Contract:
        CONTRACTS[name] = fn
        return fn

    return deco


def _recent_window(days: int = 14) -> tuple[dt.date, dt.date]:
    today = SystemClock().today()
    return today - dt.timedelta(days=days), today


@contract("fred")
def _fred(cfg: AppConfig) -> str:
    from agent.inbox.sources import fred
    from agent.inbox.sources.registry import build

    start, end = _recent_window(30)
    src = build("fred", cfg, SystemClock(), start, end)
    data = src.http.get_json(
        fred.URL,
        params={
            "series_id": "T10Y2Y",
            "api_key": src.api_key,
            "file_type": "json",
            "realtime_start": start.isoformat(),
            "realtime_end": end.isoformat(),
            "observation_start": start.isoformat(),
        },
    )
    obs = fred.validate(data, "T10Y2Y")
    _require(obs, "fred: no observations returned")
    return f"T10Y2Y: {len(obs)} observations, keys ok"


@contract("tiingo-prices")
def _tiingo(cfg: AppConfig) -> str:
    from agent.inbox.sources import tiingo
    from agent.inbox.sources.registry import build

    start, end = _recent_window()
    src = build("tiingo-prices", cfg, SystemClock(), start, end)
    rows = src.http.get_json(
        tiingo.URL.format(ticker="SPY"),
        params={"startDate": start.isoformat(), "endDate": end.isoformat()},
        headers={"Authorization": f"Token {src.token}"},
    )
    rows = tiingo.validate(rows, "SPY")
    _require(rows, "tiingo-prices: no bars returned")
    return f"SPY: {len(rows)} bars, keys ok"


def _require(value: object, message: str) -> None:
    if not value:
        from agent.inbox.http import SourceError

        raise SourceError(message)


def run(name: str, cfg: AppConfig) -> str:
    _load_all()
    if name not in CONTRACTS:
        raise KeyError(f"no contract for {name!r}; known: {', '.join(sorted(CONTRACTS))}")
    return CONTRACTS[name](cfg)


def _load_all() -> None:
    from agent.inbox import extra_contracts  # noqa: F401
