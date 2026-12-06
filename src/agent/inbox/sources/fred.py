"""FRED / ALFRED macro series (P1.2).

Observations are requested with a real-time window, so each row carries the vintage it
belongs to (``realtime_start``). Rows are stored per (series, obs_date, realtime_start) and
become visible at 18:00 ET on their vintage date, so a replay "as of" a past day sees only the
values published by then (ALFRED semantics). Missing values (".") are skipped.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator, Sequence

import psycopg

from agent.clock import Clock
from agent.inbox.http import HttpClient, SourceError, redact_url
from agent.inbox.sources import Payload
from agent.inbox.sources.timing import end_of_day, parse_date

URL = "https://api.stlouisfed.org/fred/series/observations"
REQUIRED_KEYS = {"realtime_start", "realtime_end", "date", "value"}
LOOKBACK = dt.timedelta(days=3 * 365)  # observation history behind the real-time window


class FredSource:
    name = "fred"

    def __init__(
        self,
        series: Sequence[str],
        api_key: str,
        http: HttpClient,
        start: dt.date,
        end: dt.date | None = None,
    ) -> None:
        self.series, self.api_key, self.http = list(series), api_key, http
        self.start, self.end = start, end

    def fetch(self, since: str | None, clock: Clock) -> Iterator[Payload]:
        # an explicit window (backfill) is exact; live runs continue from the watermark
        rt_start = parse_date(since) if since and self.end is None else self.start
        rt_end = self.end or clock.today()
        if rt_start > rt_end:
            return
        for sid in self.series:
            data = self.http.get_json(
                URL,
                params={
                    "series_id": sid,
                    "api_key": self.api_key,
                    "file_type": "json",
                    "realtime_start": rt_start.isoformat(),
                    "realtime_end": rt_end.isoformat(),
                    "observation_start": (self.start - LOOKBACK).isoformat(),
                },
            )
            obs = validate(data, sid)
            if not obs:
                continue
            newest_vintage = max(parse_date(o["realtime_start"]) for o in obs)
            yield Payload(
                source=self.name,
                external_id=sid,  # identical responses across runs dedupe in the raw store
                available_at=end_of_day(newest_vintage),
                body={"series_id": sid, "observations": obs},
                url=redact_url(URL),
                watermark=rt_end.isoformat(),
            )

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        sid = payload.body["series_id"]
        rows = [
            (
                sid,
                parse_date(o["date"]),
                float(o["value"]),
                parse_date(o["realtime_start"]),
                end_of_day(parse_date(o["realtime_start"])),
            )
            for o in payload.body["observations"]
            if o["value"] not in (".", "")
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO core.macro_obs (series_id, obs_date, value, realtime_start,"
                " available_at) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                rows,
            )


def validate(data: object, sid: str) -> list[dict]:
    if not isinstance(data, dict) or "observations" not in data:
        raise SourceError(f"fred: unexpected response shape for {sid}")
    obs = data["observations"]
    if not isinstance(obs, list):
        raise SourceError(f"fred: observations is not a list for {sid}")
    for o in obs:
        if not isinstance(o, dict) or not o.keys() >= REQUIRED_KEYS:
            raise SourceError(f"fred: observation missing keys for {sid}")
    return obs
