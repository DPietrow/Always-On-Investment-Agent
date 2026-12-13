"""Factories for sources added after P1.3 (kept separate so registry.py stays small)."""

from agent.inbox.http import HttpClient
from agent.inbox.sources.registry import factory
from agent.secrets import get_secret


def _net_clock():
    """Network pacing (rate limits, retry backoff) always uses real time, even when the job
    runs on a simulated clock: a simulated sleep would let a backfill hammer a real API."""
    from agent.clock import SystemClock

    return SystemClock()


def _sec_http(cfg, clock):
    from agent.inbox.sources.edgar import RATE

    return HttpClient(
        "edgar", headers={"User-Agent": cfg.sec.user_agent}, rate=RATE, clock=_net_clock()
    )


@factory("sec-tickers")
def _sec_tickers(cfg, clock, start, end):
    from agent.inbox.sources.edgar import SecTickers

    return SecTickers(_sec_http(cfg, clock))


@factory("edgar")
def _edgar(cfg, clock, start, end):
    from agent.inbox.sources.edgar import EdgarFilings, edgartools_sections

    return EdgarFilings(
        cfg.universe.watchlist,
        _sec_http(cfg, clock),
        start or cfg.universe.history_start,
        end,
        sections=edgartools_sections(cfg.sec.user_agent),
    )


@factory("gmail")
def _gmail(cfg, clock, start, end):
    from agent.inbox.sources.gmail import ApiGmailClient, GmailNewsletters

    return GmailNewsletters(ApiGmailClient(), start or cfg.universe.history_start)


@factory("roic")
def _roic(cfg, clock, start, end):
    from agent.inbox.sources.roic import RATE, RoicTranscripts

    http = HttpClient("roic", rate=RATE, clock=_net_clock())
    # live runs (no explicit window) cover the discovery universe; backfills stay exact
    return RoicTranscripts(cfg.universe.watchlist, get_secret("roic"), http, expand=end is None)


@factory("finnhub")
def _finnhub(cfg, clock, start, end):
    from agent.inbox.sources.finnhub import RATE, FinnhubSource

    http = HttpClient("finnhub", rate=RATE, clock=_net_clock())
    return FinnhubSource(
        cfg.universe.watchlist,
        get_secret("finnhub"),
        http,
        start or cfg.universe.history_start,
        end,
        crypto=cfg.universe.crypto_news,
    )
