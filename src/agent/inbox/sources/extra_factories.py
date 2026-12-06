"""Factories for sources added after P1.3 (kept separate so registry.py stays small)."""

from agent.inbox.http import HttpClient
from agent.inbox.sources.registry import factory
from agent.secrets import get_secret


@factory("roic")
def _roic(cfg, clock, start, end):
    from agent.inbox.sources.roic import RATE, RoicTranscripts

    http = HttpClient("roic", rate=RATE, clock=clock)
    return RoicTranscripts(cfg.universe.watchlist, get_secret("roic"), http)


@factory("finnhub")
def _finnhub(cfg, clock, start, end):
    from agent.inbox.sources.finnhub import RATE, FinnhubSource

    http = HttpClient("finnhub", rate=RATE, clock=clock)
    return FinnhubSource(
        cfg.universe.watchlist,
        get_secret("finnhub"),
        http,
        start or cfg.universe.history_start,
        end,
    )
