""" "Working on it" messages for slow chat answers (owner request 2026-12-06).

Most answers take 3-20 s, but a full evaluation does several research steps and a first
download of a company's transcripts and filings takes about a minute. So:

- After the model's first step (its tool calls are known), the answer time is estimated:
  time so far + the tools' expected time + the model steps still to come (each about as long
  as the first). Over ``THRESHOLD_S`` -> one acknowledgement with the estimate, right away.
- If the estimate was too optimistic and ``THRESHOLD_S`` pass with no answer and no
  acknowledgement, a fallback message says it's still working.
- A download that starts after the acknowledgement gets one short update with its own wait.

The messages are posted but not stored in ``agent.messages``: they carry nothing the model
needs in its history. ``finish()`` (before the answer is posted) stops any later message.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import structlog

from agent.clock import stopwatch

log = structlog.get_logger()

THRESHOLD_S = 15.0
TOOL_S = {  # rough per-call times measured on the live bot (parallel calls overlap)
    "search_text": 4.0,  # query embedding + Haiku re-rank
    "get_packet": 1.0,
}
DEFAULT_TOOL_S = 0.5
MIN_STEP_S = 3.0
STEPS_AFTER_FIRST = 2  # usually one more research step, then the written answer
STEPS_AFTER_FETCH = 2  # a download is followed by searches of what it brought in


def describe(seconds: float) -> str:
    """Rounded, human wording: 'about 30 seconds', 'about a minute', 'about 2 minutes'."""
    if seconds < 50:
        return f"about {max(10, round(seconds / 10.0) * 10)} seconds"
    if seconds < 90:
        return "about a minute"
    return f"about {round(seconds / 60.0)} minutes"


class Progress:
    def __init__(
        self,
        say: Callable[[str], object],
        fetch_estimate: Callable[[str], float] | None = None,
        buy_estimate: Callable[[], float] | None = None,
        clock: Callable[[], float] = stopwatch,
        threshold: float = THRESHOLD_S,
    ) -> None:
        self.say, self.fetch_estimate, self.clock = say, fetch_estimate, clock
        self.buy_estimate = buy_estimate
        self.buy_noted = False
        self.threshold = threshold
        self.t0 = clock()
        self.acked = False
        self.fetch_noted = False
        self.done = False
        self.expected_total: float | None = None  # seconds from t0
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None

    # -- lifecycle ------------------------------------------------------------------------

    def start(self) -> Progress:
        self._timer = threading.Timer(self.threshold, self._fallback)
        self._timer.daemon = True
        self._timer.start()
        return self

    def finish(self) -> None:
        with self._lock:
            self.done = True
            if self._timer is not None:
                self._timer.cancel()

    # -- events ---------------------------------------------------------------------------

    def before_tools(self, calls: list[tuple[str, dict]], step_s: float) -> None:
        """Called by the agent loop with the tool calls of a step and how long the model took
        for that step."""
        now = self.clock() - self.t0
        step_s = max(step_s, MIN_STEP_S)
        fetch_s, fetch_ticker = 0.0, None
        tools_s = buy_s = 0.0
        for name, args in calls:
            if name == "run_buy_candidates" and not args.get("check_only"):
                buy_s = self._estimate(self.buy_estimate, (), 180.0)
            elif name == "fetch_company_documents":
                fetch_ticker = str(args.get("ticker", "")).upper()
                fetch_s = max(fetch_s, self._fetch_seconds(fetch_ticker))
            else:
                tools_s = max(tools_s, TOOL_S.get(name, DEFAULT_TOOL_S))
        steps = STEPS_AFTER_FIRST if fetch_s < self.threshold else STEPS_AFTER_FETCH
        if buy_s:
            steps = 1  # after the run: a short summary of what was posted
        total = now + max(tools_s, fetch_s, buy_s) + steps * step_s
        if self.expected_total is None or total > self.expected_total:
            self.expected_total = total
        remaining = total - now
        with self._lock:
            if self.done:
                return
            if buy_s and not self.buy_noted:
                self.buy_noted = self.acked = True
                self._post(
                    "Got it. Running a fresh buy-candidates analysis (the deeper model); it will "
                    f"post here with a thread for questions. Expect it in {describe(remaining)}."
                )
            elif not self.acked and total > self.threshold:
                self.acked = True
                self.fetch_noted = fetch_s >= self.threshold
                self._post(self._ack_text(fetch_ticker if self.fetch_noted else None, remaining))
            elif self.acked and not self.fetch_noted and fetch_s >= self.threshold:
                self.fetch_noted = True
                self._post(
                    f"Downloading {fetch_ticker}'s call transcripts and filings first; "
                    f"the answer will take {describe(remaining)} more."
                )

    # -- internals ------------------------------------------------------------------------

    def _fetch_seconds(self, ticker: str) -> float:
        return self._estimate(self.fetch_estimate, (ticker,), 60.0)

    @staticmethod
    def _estimate(fn, args: tuple, default: float) -> float:
        if fn is None:
            return 0.0 if args else default
        try:
            return float(fn(*args))
        except Exception:
            return default

    @staticmethod
    def _ack_text(fetch_ticker: str | None, remaining: float) -> str:
        if fetch_ticker:
            what = (
                f"I don't have {fetch_ticker}'s call transcripts and filings yet, so I'm "
                "downloading them before I answer"
            )
        else:
            what = "I'm pulling the filings, transcripts and data for this"
        return f"Got it. {what}. Expect an answer in {describe(remaining)}."

    def _fallback(self) -> None:
        with self._lock:
            if self.done or self.acked:
                return
            self.acked = True
            elapsed = self.clock() - self.t0
            left = (self.expected_total or 0.0) - elapsed
            self._post(
                "Still working on this (several research steps). "
                f"Expect an answer in {describe(max(left, 20.0))}."
            )

    def _post(self, text: str) -> None:
        try:
            self.say(text)
        except Exception as e:  # a failed courtesy message must never break the answer
            log.warning("progress_message_failed", error=type(e).__name__)
