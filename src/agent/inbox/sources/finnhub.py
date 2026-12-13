"""Finnhub free tier (P1.5, owner revision 2026-12-06): company news, recommendation trends,
earnings surprises, basic metrics and the earnings calendar. Price targets and estimates are
premium and not used.

Point-in-time rules (conservative; documented in PROGRESS.md):
* news: visible from its publish time.
* market news (owner request 2026-12-07, the report's market synopsis): the general feed
  (``/news?category=general``, the latest ~100 headlines, no history), live runs only. Stored
  as doc_type ``market_news`` with no ticker label; the text pipeline tags what it names.
* crypto news (owner request 2026-12-12, off unless ``universe.crypto_news``): the same feed's
  crypto category, live runs only, stored as doc_type ``crypto_news`` (no ticker label). Context
  for the market and for crypto-linked stocks; crypto itself is outside the investment policy.
* recommendation trends: monthly periods before the current month are treated as historical
  snapshots (as_of = period); the current period is snapshotted daily (as_of = today).
* earnings surprises: visible from min(fetch time, quarter end + 60 days).
* basic metrics: live snapshot (as_of = today, visible from the fetch time).
* earnings calendar: visible from min(fetch time, event date - 7 days).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator, Sequence

import psycopg
import structlog
from psycopg.types.json import Jsonb

from agent.clock import Clock, at_et
from agent.inbox.http import HttpClient, SourceError
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import end_of_day, from_unix, parse_date

BASE = "https://finnhub.io/api/v1"
RATE = (55, 60.0)  # free tier: 60 calls/minute
NEWS_LOOKBACK = dt.timedelta(days=365)  # free tier keeps ~1 year of company news
REFETCH = dt.timedelta(days=2)
SURPRISE_DELAY = dt.timedelta(days=60)
CALENDAR_LEAD = dt.timedelta(days=7)
CALENDAR_AHEAD = dt.timedelta(days=45)
METRIC_KEYS = (
    "beta",
    "52WeekHigh",
    "52WeekLow",
    "10DayAverageTradingVolume",
    "marketCapitalization",
    "peBasicExclExtraTTM",
    "epsGrowthTTMYoy",
    "revenueGrowthTTMYoy",
    "dividendYieldIndicatedAnnual",
)
REC_KEYS = ("strongBuy", "buy", "hold", "sell", "strongSell")
log = structlog.get_logger()


def finnhub_symbol(ticker: str) -> str:
    """Finnhub spells share classes with a dot (BRK.B); the rest of the system uses the SEC
    hyphen (BRK-B), which Finnhub accepts but answers with no news. Stored rows keep BRK-B."""
    base, sep, cls = ticker.partition("-")
    return f"{base}.{cls}" if sep and len(cls) == 1 and base.isalpha() else ticker


class FinnhubSource:
    name = "finnhub"

    def __init__(
        self,
        tickers: Sequence[str],
        token: str,
        http: HttpClient,
        start: dt.date,
        end: dt.date | None = None,
        crypto: bool = False,
    ) -> None:
        self.tickers, self.token, self.http = list(tickers), token, http
        self.start, self.end, self.crypto = start, end, crypto
        self.skipped: list[str] = []

    def bind(self, conn: psycopg.Connection) -> None:
        if self.end is None:  # live runs add the discovery universe; backfills are exact
            from agent.inbox.discovery import expand

            self.tickers = expand(conn, self.tickers)

    def _get(self, path: str, **params):
        return self.http.get_json(
            f"{BASE}{path}", params=params, headers={"X-Finnhub-Token": self.token}
        )

    def _try_get(self, path: str, ticker: str, **params):
        """Like _get, but a per-symbol 403/404 (free tier has no access, e.g. mutual funds or
        some ETFs) is recorded as skipped instead of failing the whole run."""
        try:
            return self._get(path, symbol=finnhub_symbol(ticker), **params)
        except SourceError as e:
            if e.status in (403, 404):
                self.skipped.append(f"{ticker}{path}")
                log.warning("finnhub.no_access", ticker=ticker, path=path, status=e.status)
                return None
            raise

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        today = self.end or clock.today()
        fetched_at = clock.now()
        news_from = max(self.start, today - NEWS_LOOKBACK)
        if since and self.end is None:  # an explicit window (backfill) is exact
            news_from = max(news_from, parse_date(since) - REFETCH)
        meta = {"fetched_at": fetched_at.isoformat()}
        for t in self.tickers:
            yield from self._news(t, news_from, today, meta)
            yield from self._snapshot(
                "recommendation", t, "/stock/recommendation", today, fetched_at, meta
            )
            yield from self._snapshot("earnings", t, "/stock/earnings", today, fetched_at, meta)
            if self.end is None or self.end >= clock.today():  # metrics are live-only
                yield from self._snapshot(
                    "metric", t, "/stock/metric", today, fetched_at, meta, metric="all"
                )
            yield from self._calendar(t, today, fetched_at, meta)
        if self.end is None or self.end >= clock.today():  # the feed has no history
            yield from self._market_news(today, meta)
            if self.crypto:
                yield from self._market_news(today, meta, "crypto")

    # --- helpers -------------------------------------------------------------------------

    def _news(self, t: str, start: dt.date, end: dt.date, meta: dict) -> Iterator[Payload]:
        items = self._try_get(
            "/company-news", t, **{"from": start.isoformat(), "to": end.isoformat()}
        )
        if items is None:
            return
        if not isinstance(items, list):
            raise SourceError(f"finnhub: company-news for {t} is not a list")
        for item in items:
            if not {"id", "datetime", "headline"} <= item.keys():
                raise SourceError(f"finnhub: news item missing keys for {t}")
            published = from_unix(item["datetime"])
            # `related` echoes the queried symbol; keep it out of the body so the same article
            # fetched under two tickers dedupes (the ticker link travels in meta).
            article = {k: v for k, v in item.items() if k != "related"}
            yield Payload(
                self.name,
                f"news:{item['id']}",
                published,
                {"kind": "news", "item": article},
                url=item.get("url"),
                watermark=end.isoformat(),
                meta={**meta, "ticker": t},
            )

    def _market_news(
        self, today: dt.date, meta: dict, category: str = "general"
    ) -> Iterator[Payload]:
        items = self._get("/news", category=category)
        if not isinstance(items, list):
            raise SourceError(f"finnhub: {category} news is not a list")
        prefix, kind = (
            ("crypto", "crypto_news") if category == "crypto" else ("market", "market_news")
        )
        for item in items:
            if not {"id", "datetime", "headline"} <= item.keys():
                raise SourceError(f"finnhub: {category} news item missing keys")
            yield Payload(
                self.name,
                f"{prefix}:{item['id']}",
                from_unix(item["datetime"]),
                {"kind": kind, "item": {k: v for k, v in item.items() if k != "related"}},
                url=item.get("url"),
                watermark=today.isoformat(),
                meta=meta,
            )

    def _snapshot(self, kind, t, path, today, fetched_at, meta, **params) -> Iterator[Payload]:
        data = self._try_get(path, t, **params)
        if data is None:
            return
        if kind == "metric":
            if not isinstance(data, dict):
                raise SourceError(f"finnhub: metric for {t} is not an object")
            data = {"metric": {k: (data.get("metric") or {}).get(k) for k in METRIC_KEYS}}
        elif not isinstance(data, list):
            raise SourceError(f"finnhub: {kind} for {t} is not a list")
        if not data or (kind == "metric" and not any(data["metric"].values())):
            return
        yield Payload(
            self.name,
            f"{kind}:{t}",
            fetched_at,
            {"kind": kind, "ticker": t, "as_of": today.isoformat(), "data": data},
            watermark=today.isoformat(),
            meta=meta,
        )

    def _calendar(self, t, today, fetched_at, meta) -> Iterator[Payload]:
        data = self._try_get(
            "/calendar/earnings",
            t,
            **{
                "from": (today - CALENDAR_AHEAD).isoformat(),
                "to": (today + CALENDAR_AHEAD).isoformat(),
            },
        )
        if data is None:
            return
        rows = (data or {}).get("earningsCalendar") if isinstance(data, dict) else None
        if rows is None:
            raise SourceError(f"finnhub: earnings calendar for {t} has unexpected shape")
        for r in rows:
            event_date = parse_date(r["date"])
            visible = min(fetched_at, at_et(event_date - CALENDAR_LEAD, 0))
            yield Payload(
                self.name,
                f"calendar:{t}:{r['date']}",
                visible,
                {"kind": "calendar", "ticker": t, "row": r},
                watermark=today.isoformat(),
                meta=meta,
            )

    # --- normalize -------------------------------------------------------------------------

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        kind = payload.body["kind"]
        fetched_at = dt.datetime.fromisoformat(payload.meta["fetched_at"])
        if kind == "news":
            self._norm_news(conn, raw_id, payload, fetched_at)
        elif kind in ("market_news", "crypto_news"):
            self._norm_news(conn, raw_id, payload, fetched_at, doc_type=kind)
        elif kind == "calendar":
            r, t = payload.body["row"], payload.body["ticker"]
            conn.execute(
                "INSERT INTO core.events (ticker, event_type, event_date, known_at, payload,"
                " dedupe_key, available_at) VALUES (%s, 'earnings', %s, %s, %s, %s, %s)"
                " ON CONFLICT (dedupe_key) DO NOTHING",
                (
                    t,
                    parse_date(r["date"]),
                    payload.available_at,
                    Jsonb(r),
                    f"earnings:{t}:{r['date']}",
                    payload.available_at,
                ),
            )
        else:
            rows = list(self._snapshot_rows(payload, fetched_at))
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO core.estimates_snap (ticker, as_of, metric, period, consensus,"
                    " n_analysts, available_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    rows,
                )

    def relink(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        if payload.body.get("kind") == "news":
            t = payload.meta["ticker"]
            conn.execute(
                "INSERT INTO text.doc_tickers (doc_id, ticker, relevance)"
                " SELECT doc_id, %s, %s FROM text.documents WHERE raw_id = %s"
                " ON CONFLICT DO NOTHING",
                (t, _feed_relevance(conn, t, payload.body["item"]), raw_id),
            )

    def _norm_news(self, conn, raw_id, payload, fetched_at, doc_type: str = "news") -> None:
        item = payload.body["item"]
        doc_id = conn.execute(
            "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
            " known_at, title, trust_tier) VALUES (%s, %s, %s, %s, %s, %s, %s, 2)"
            " RETURNING doc_id",
            (
                raw_id,
                f"finnhub:{item.get('source') or 'news'}",
                doc_type,
                payload.available_at,
                payload.available_at,
                max(fetched_at, payload.available_at),
                item["headline"],
            ),
        ).fetchone()[0]
        t = payload.meta.get("ticker")
        if t is None:  # market and crypto news: no feed label
            return
        conn.execute(
            "INSERT INTO text.doc_tickers (doc_id, ticker, relevance) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            (doc_id, t, _feed_relevance(conn, t, item)),
        )

    def _snapshot_rows(self, payload: Payload, fetched_at: dt.datetime):
        kind, t = payload.body["kind"], payload.body["ticker"]
        today = dt.date.fromisoformat(payload.body["as_of"])
        data = payload.body["data"]
        if kind == "recommendation":
            month_start = today.replace(day=1)
            for r in data:
                period = parse_date(r["period"])
                historical = period < month_start
                as_of = period if historical else today
                visible = end_of_day(period) if historical else fetched_at
                n = sum(int(r.get(k) or 0) for k in REC_KEYS)
                for k in REC_KEYS:
                    yield (t, as_of, f"rec_{k}", period.isoformat(), r.get(k), n, visible)
        elif kind == "earnings":
            for r in data:
                period = parse_date(r["period"])
                visible = min(fetched_at, end_of_day(period + SURPRISE_DELAY))
                for key, metric in (
                    ("actual", "eps_actual"),
                    ("estimate", "eps_estimate"),
                    ("surprisePercent", "eps_surprise_pct"),
                ):
                    if r.get(key) is not None:
                        yield (t, period, metric, period.isoformat(), r[key], None, visible)
        elif kind == "metric":
            for key, value in data["metric"].items():
                if value is not None:
                    yield (t, today, f"metric_{key}", "snapshot", value, None, fetched_at)


def _feed_relevance(conn: psycopg.Connection, ticker: str, item: dict) -> float:
    """Finnhub files loosely related stories under a ticker (a UPS story under AMZN): the label
    counts as a tag only if the headline or summary names the ticker or the company."""
    from agent.inbox.tagging import feed_tag_relevance

    row = conn.execute("SELECT name FROM core.securities WHERE ticker = %s", (ticker,)).fetchone()
    headline = item.get("headline") or ""
    text = headline + "\n" + (item.get("summary") or "")
    # headline names it: a tag; summary only: a passing mention; neither: a feed-only link
    return feed_tag_relevance(ticker, row[0] if row else None, text, headline)
