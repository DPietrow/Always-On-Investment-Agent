"""HTTP for data sources: retries with backoff (tenacity), rate limiting via the clock, and
secret redaction (some APIs take keys in the URL; logs and errors must never contain them).
"""

from __future__ import annotations

import datetime as dt
import random
import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

import httpx
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
)

from agent.clock import Clock, SystemClock

RETRY_STATUS = {429, 500, 502, 503, 504}
SECRET_PARAMS = re.compile(r"(?i)(api_?key|apikey|token|key|secret|password)=([^&\s]+)")


class SourceError(RuntimeError):
    """A source request failed. The message never contains secrets or query strings."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RetryableHTTPError(SourceError):
    pass


def redact_url(url: str) -> str:
    """Drop the query string entirely; keep scheme, host and path."""
    parts = urlsplit(str(url))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def redact_text(text: str) -> str:
    return SECRET_PARAMS.sub(lambda m: f"{m[1]}=[redacted]", text)


class RateLimiter:
    """At most ``calls`` requests per ``per`` seconds, using the injected clock."""

    def __init__(self, calls: int, per: float, clock: Clock) -> None:
        self.calls, self.per, self.clock = calls, per, clock
        self._stamps: list[dt.datetime] = []

    def wait(self) -> None:
        window = dt.timedelta(seconds=self.per)
        now = self.clock.now()
        self._stamps = [t for t in self._stamps if now - t < window]
        if len(self._stamps) >= self.calls:
            delay = (self._stamps[0] + window - now).total_seconds()
            self.clock.sleep(delay)
            now = self.clock.now()
            self._stamps = [t for t in self._stamps if now - t < window]
        self._stamps.append(now)


class HttpClient:
    def __init__(
        self,
        source: str,
        *,
        headers: Mapping[str, str] | None = None,
        rate: tuple[int, float] | None = None,
        clock: Clock | None = None,
        transport: httpx.BaseTransport | None = None,
        max_attempts: int = 4,
        timeout: float = 30.0,
        base_backoff: float = 1.0,
    ) -> None:
        self.source = source
        self.clock = clock or SystemClock()
        self.limiter = RateLimiter(rate[0], rate[1], self.clock) if rate else None
        self.max_attempts = max_attempts
        self.base_backoff = base_backoff
        self._client = httpx.Client(
            headers=dict(headers or {}),
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def _wait(self, state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            return min(float(retry_after), 120.0)
        return self.base_backoff * (2 ** (state.attempt_number - 1)) + random.uniform(0, 0.5)  # noqa: S311

    def get(
        self, url: str, params: Mapping | None = None, headers: Mapping[str, str] | None = None
    ) -> httpx.Response:
        retrying = Retrying(
            stop=stop_after_attempt(self.max_attempts),
            retry=retry_if_exception(lambda e: isinstance(e, RetryableHTTPError)),
            wait=self._wait,
            sleep=self.clock.sleep,
            reraise=True,
        )
        return retrying(self._get_once, url, params, headers)

    def get_json(
        self, url: str, params: Mapping | None = None, headers: Mapping[str, str] | None = None
    ):
        resp = self.get(url, params, headers)
        try:
            return resp.json()
        except ValueError:
            raise SourceError(
                f"{self.source}: malformed JSON from {redact_url(resp.request.url)}"
            ) from None

    def _get_once(self, url, params, headers) -> httpx.Response:
        if self.limiter:
            self.limiter.wait()
        try:
            resp = self._client.get(url, params=params, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise RetryableHTTPError(
                f"{self.source}: {type(e).__name__} calling {redact_url(url)}"
            ) from None
        if resp.status_code in RETRY_STATUS:
            err = RetryableHTTPError(
                f"{self.source}: HTTP {resp.status_code} from {redact_url(resp.request.url)}",
                resp.status_code,
            )
            ra = resp.headers.get("Retry-After")
            err.retry_after = float(ra) if ra and ra.replace(".", "", 1).isdigit() else None
            raise err
        if resp.status_code >= 400:
            raise SourceError(
                f"{self.source}: HTTP {resp.status_code} from {redact_url(resp.request.url)}",
                resp.status_code,
            )
        return resp
