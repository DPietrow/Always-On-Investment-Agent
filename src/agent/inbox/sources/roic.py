"""Earnings-call transcripts from roic.ai (P1.6). The free key reads the latest 2 calls per
company. A transcript is one text block with one ``Name: text`` line per speaker turn; there is
no Q&A marker, so the parser splits at the first Operator turn after someone else has spoken
(operators usually open calls, then hand over to Q&A after the prepared remarks).

Live runs cover the whole discovery universe (watchlist + sector-ETF top holdings), but only
ask roic.ai about a ticker when it is *due*: no transcript stored yet, or the newest one is
older than ``DUE_AFTER`` (a quarter is ~91 days, so the next call is close). That keeps the
nightly run to a handful of requests after the first catch-up. The chat's on-demand fetch
(``agent.inbox.ondemand``) uses this class for a single ticker.

Transcripts are copyrighted content for the owner's private research: stored locally in the
raw store, never committed (tests use synthetic transcripts).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

import psycopg
import structlog

from agent.clock import Clock
from agent.inbox.http import HttpClient, SourceError
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import end_of_day, parse_date

BASE = "https://api.roic.ai/v2/company/earnings-calls"
RATE = (30, 60.0)
DUE_AFTER = dt.timedelta(days=75)
TURN_RE = re.compile(r"^(?P<speaker>[^:\n]{1,80}):\s+(?P<text>.+)$")
log = structlog.get_logger()


@dataclass(frozen=True)
class Turn:
    speaker: str
    role: str  # operator | company | analyst
    section: str  # prepared | qa
    text: str


def parse_turns(content: str) -> list[Turn]:
    raw: list[tuple[str, str]] = []
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        m = TURN_RE.match(line)
        if m:
            raw.append((m["speaker"].strip(), m["text"].strip()))
        elif raw:  # continuation of the previous turn
            raw[-1] = (raw[-1][0], raw[-1][1] + "\n" + line)
    qa_start = len(raw)
    seen_other = False
    for i, (speaker, _) in enumerate(raw):
        if _is_operator(speaker):
            if seen_other:
                qa_start = i
                break
        else:
            seen_other = True
    company = {s for s, _ in raw[:qa_start] if not _is_operator(s)}
    turns = []
    for i, (speaker, text) in enumerate(raw):
        role = (
            "operator" if _is_operator(speaker) else "company" if speaker in company else "analyst"
        )
        turns.append(Turn(speaker, role, "prepared" if i < qa_start else "qa", text))
    return turns


def _is_operator(speaker: str) -> bool:
    return speaker.lower() == "operator"


class RoicTranscripts:
    name = "roic"

    def __init__(
        self,
        tickers: Sequence[str],
        api_key: str,
        http: HttpClient,
        expand: bool = False,
    ) -> None:
        """``expand``: add the discovery universe at bind time and skip tickers not yet due
        (live nightly runs). Without it every given ticker is asked (tests, on demand)."""
        self.tickers, self.api_key, self.http = list(tickers), api_key, http
        self.expand = expand
        self._have: set[str] = set()
        self._latest: dict[str, dt.date] = {}
        self.skipped: list[str] = []

    def bind(self, conn: psycopg.Connection) -> None:
        if self.expand:
            from agent.inbox.discovery import expand

            self.tickers = expand(conn, self.tickers)
        rows = conn.execute(
            "SELECT external_id, payload->>'symbol', payload->>'date' FROM raw.documents"
            " WHERE source = %s",
            (self.name,),
        ).fetchall()
        self._have = {r[0] for r in rows}
        self._latest = {}
        for _, symbol, date in rows:
            if symbol and date:
                d = parse_date(date)
                if symbol not in self._latest or d > self._latest[symbol]:
                    self._latest[symbol] = d

    def due(self, ticker: str, today: dt.date) -> bool:
        latest = self._latest.get(ticker)
        return latest is None or today - latest > DUE_AFTER

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        fetched_at = clock.now()
        today = clock.today()
        for t in self.tickers:
            if self.expand and not self.due(t, today):
                continue
            try:
                calls = self.http.get_json(
                    f"{BASE}/list/{t}", params={"apikey": self.api_key, "limit": 2}
                )
            except SourceError as e:
                if e.status in (400, 404):
                    self.skipped.append(t)
                    continue
                raise
            if not isinstance(calls, list):
                raise SourceError(f"roic: call list for {t} is not a list")
            for call in calls:
                ext = f"{t}:{call['year']}Q{call['quarter']}"
                if ext in self._have:
                    continue
                data = self.http.get_json(
                    f"{BASE}/transcript/{t}",
                    params={
                        "apikey": self.api_key,
                        "year": call["year"],
                        "quarter": call["quarter"],
                    },
                )
                if not isinstance(data, dict) or not {"date", "content"} <= data.keys():
                    raise SourceError(f"roic: transcript for {ext} has unexpected shape")
                if not data["content"].strip():
                    continue
                call_date = parse_date(data["date"])
                yield Payload(
                    self.name,
                    ext,
                    end_of_day(call_date),
                    {
                        "symbol": t,
                        "year": call["year"],
                        "quarter": call["quarter"],
                        "date": data["date"],
                        "content": data["content"],
                    },
                    watermark=call_date.isoformat(),
                    meta={"fetched_at": fetched_at.isoformat()},
                )

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        b = payload.body
        fetched_at = dt.datetime.fromisoformat(payload.meta["fetched_at"])
        doc_id = conn.execute(
            "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
            " known_at, title, trust_tier) VALUES (%s, 'roic', 'transcript', %s, %s, %s, %s, 1)"
            " RETURNING doc_id",
            (
                raw_id,
                payload.available_at,
                payload.available_at,
                max(fetched_at, payload.available_at),
                f"{b['symbol']} Q{b['quarter']} FY{b['year']} earnings call",
            ),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO text.doc_tickers (doc_id, ticker, relevance) VALUES (%s, %s, 1.0)",
            (doc_id, b["symbol"]),
        )
