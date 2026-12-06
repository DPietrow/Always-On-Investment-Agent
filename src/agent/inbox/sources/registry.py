"""Build configured sources (config.yaml + Credential Manager) and run live contract checks."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from agent.clock import Clock
from agent.config import AppConfig
from agent.inbox.http import HttpClient
from agent.secrets import get_secret

SourceFactory = Callable[[AppConfig, Clock, dt.date | None, dt.date | None], object]
FACTORIES: dict[str, SourceFactory] = {}


def factory(name: str) -> Callable[[SourceFactory], SourceFactory]:
    def deco(fn: SourceFactory) -> SourceFactory:
        FACTORIES[name] = fn
        return fn

    return deco


@factory("fred")
def _fred(cfg, clock, start, end):
    from agent.inbox.sources.fred import FredSource

    http = HttpClient("fred", rate=(100, 60.0), clock=clock)
    return FredSource(
        cfg.universe.fred_series, get_secret("fred"), http, start or cfg.universe.history_start, end
    )


@factory("tiingo-prices")
def _tiingo(cfg, clock, start, end):
    from agent.inbox.sources.tiingo import RATE, TiingoPrices

    http = HttpClient("tiingo-prices", rate=RATE, clock=clock)
    return TiingoPrices(
        cfg.universe.tickers, get_secret("tiingo"), http, start or cfg.universe.history_start, end
    )


def build(
    name: str,
    cfg: AppConfig,
    clock: Clock,
    start: dt.date | None = None,
    end: dt.date | None = None,
):
    _load_all()
    if name not in FACTORIES:
        raise KeyError(f"unknown source {name!r}; known: {', '.join(sorted(FACTORIES))}")
    return FACTORIES[name](cfg, clock, start, end)


def names() -> list[str]:
    _load_all()
    return sorted(FACTORIES)


def _load_all() -> None:
    # Sources registered in other modules import lazily to keep CLI start-up fast.
    from agent.inbox.sources import extra_factories  # noqa: F401
