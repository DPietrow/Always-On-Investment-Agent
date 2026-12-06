"""Daily end-of-day prices from Tiingo (P1.3; replaces Finnhub candles, owner revision
2026-12-06).

Each ticker is fetched from a few days before its last stored bar (to pick up late
corrections) or from ``history_start``. Bars are visible from 18:00 ET on their date. Raw
close, dividends and split factors are stored so returns never depend on a restated
adjusted close. A ticker Tiingo doesn't know (404) is skipped, not fatal.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator, Sequence

import psycopg
import structlog

from agent.clock import Clock, at_et
from agent.inbox.http import HttpClient, SourceError
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import end_of_day, parse_date

URL = "https://api.tiingo.com/tiingo/daily/{ticker}/prices"
META_URL = "https://api.tiingo.com/tiingo/daily/{ticker}"
REQUIRED_KEYS = {
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "adjClose",
    "divCash",
    "splitFactor",
}
REFETCH_DAYS = 5
# Beta needs 2 years of weekly returns: a full (non-incremental) fetch also loads this much
# history before the start date. Point-in-time is unaffected (each bar is visible from its date).
PRICE_LOOKBACK = dt.timedelta(days=2 * 365 + 45)
RATE = (48, 3600.0)  # free tier: 50 requests/hour
log = structlog.get_logger()


class TiingoPrices:
    name = "tiingo-prices"

    def __init__(
        self,
        tickers: Sequence[str],
        token: str,
        http: HttpClient,
        start: dt.date,
        end: dt.date | None = None,
    ) -> None:
        self.tickers, self.token, self.http = list(tickers), token, http
        self.start, self.end = start, end
        self.discovery = end is None  # live runs add the discovery universe; backfills are exact
        self._last: dict[str, dt.date] = {}
        self.skipped: list[str] = []

    def bind(self, conn: psycopg.Connection) -> None:
        if self.discovery:
            from agent.inbox.discovery import expand

            self.tickers = expand(conn, self.tickers)
        rows = conn.execute(
            "SELECT ticker, max(date) FROM core.prices_daily WHERE ticker = ANY(%s) GROUP BY 1",
            (self.tickers,),
        ).fetchall()
        self._last = dict(rows)

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        end = self.end or clock.today()
        for ticker in self.tickers:
            last = self._last.get(ticker)
            incremental = last and self.end is None  # an explicit window (backfill) is exact
            begin = (
                max(self.start, last - dt.timedelta(days=REFETCH_DAYS))
                if incremental
                else self.start - PRICE_LOOKBACK
            )
            if begin > end:
                continue
            try:
                rows = self.http.get_json(
                    URL.format(ticker=ticker.replace(".", "-")),
                    params={"startDate": begin.isoformat(), "endDate": end.isoformat()},
                    headers={"Authorization": f"Token {self.token}"},
                )
            except SourceError as e:
                if e.status == 404:
                    self.skipped.append(ticker)
                    log.warning("tiingo.unknown_ticker", ticker=ticker)
                    continue
                raise
            rows = validate(rows, ticker)
            if not rows:
                # No bars: record when the ticker started trading, so a gap check can tell
                # "not listed yet" from "data missing".
                meta = self.http.get_json(
                    META_URL.format(ticker=ticker.replace(".", "-")),
                    headers={"Authorization": f"Token {self.token}"},
                )
                first = (meta or {}).get("startDate") if isinstance(meta, dict) else None
                if first:
                    first_date = parse_date(first)
                    yield Payload(
                        self.name,
                        f"{ticker}:listing",
                        at_et(first_date, 0),
                        {"ticker": ticker, "listing": {"first_date": first[:10]}},
                        watermark=end.isoformat(),
                    )
                continue
            newest = max(parse_date(r["date"]) for r in rows)
            yield Payload(
                source=self.name,
                external_id=f"{ticker}:{begin}:{end}",
                available_at=end_of_day(newest),
                body={"ticker": ticker, "rows": rows},
                watermark=end.isoformat(),
            )

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        ticker = payload.body["ticker"]
        if "listing" in payload.body:
            conn.execute(
                "INSERT INTO core.listings (ticker, first_date, source, available_at)"
                " VALUES (%s, %s, 'tiingo', %s) ON CONFLICT (ticker) DO UPDATE"
                " SET first_date = EXCLUDED.first_date",
                (ticker, parse_date(payload.body["listing"]["first_date"]), payload.available_at),
            )
            return
        rows = []
        for r in payload.body["rows"]:
            day = parse_date(r["date"])
            rows.append(
                (
                    ticker,
                    day,
                    r["open"],
                    r["high"],
                    r["low"],
                    r["close"],
                    r["adjClose"],
                    int(r["volume"] or 0),
                    r["divCash"] or 0,
                    r["splitFactor"] or 1,
                    "tiingo",
                    end_of_day(day),
                )
            )
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.prices_daily (ticker, date, open, high, low, close, adj_close,"
                " volume, div_cash, split_factor, source, available_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (ticker, date) DO NOTHING",
                rows,
            )


def validate(rows: object, ticker: str) -> list[dict]:
    if not isinstance(rows, list):
        raise SourceError(f"tiingo-prices: unexpected response shape for {ticker}")
    for r in rows:
        if not isinstance(r, dict) or not r.keys() >= REQUIRED_KEYS:
            raise SourceError(f"tiingo-prices: bar missing keys for {ticker}")
    return rows
