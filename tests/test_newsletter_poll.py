"""newsletter-poll: checks Gmail every 2 minutes from 8:10 until the anchor newsletter is in
(Dec 10: a single 8:10:03 pass missed 24/7 Wall St landing at 8:10, so the report said it
hadn't arrived)."""

import datetime as dt
from types import SimpleNamespace as NS

import pytest

from agent import runner
from agent.clock import SimClock, at_et
from agent.generate import report_job

THU = dt.date(2026, 12, 10)


@pytest.fixture
def poll(monkeypatch):
    """Runs the handler with fake fetch/index; ``arrives`` is when the newsletter lands in
    Gmail, ``fail_at`` the passes (1-based) whose Gmail fetch fails."""

    def run(start=(8, 10), arrives=None, fail_at=()):
        clock = SimClock(at_et(THU, *start))
        rt = runner.Runtime(NS(), "test", clock, lambda role: "")
        log = NS(passes=[], indexed=[], fetched=False, in_index=False)

        def ingest(rt_, ctx, sources, stats):
            log.passes.append(clock.now())
            if len(log.passes) in fail_at:
                return ["gmail: HttpError"]
            if arrives and clock.now() >= at_et(THU, *arrives) and not log.fetched:
                log.fetched = True
                stats.stored += 1
            return []

        def index(rt_, ctx):
            log.indexed.append(clock.now())
            log.in_index = log.fetched

        monkeypatch.setattr(runner, "_ingest_sources", ingest)
        monkeypatch.setattr(runner, "_index", index)
        monkeypatch.setattr(report_job, "anchor_arrived", lambda conn, day, now: log.in_index)
        log.error = None
        try:
            runner._newsletter_poll(rt, NS(conn=None, mode="live"))
        except RuntimeError as e:
            log.error = str(e)
        return log

    return run


def _times(ts):
    return [f"{t:%H:%M}" for t in ts]


def test_newsletter_landing_after_first_pass_is_picked_up(poll):
    log = poll(arrives=(8, 11))
    assert _times(log.passes) == ["08:10", "08:12"]
    assert _times(log.indexed) == ["08:12"]  # indexed when it came in, then stops
    assert log.error is None


def test_already_there_at_810_is_a_single_pass(poll):
    log = poll(arrives=(8, 0))
    assert _times(log.passes) == ["08:10"] and _times(log.indexed) == ["08:10"]


def test_never_arrives_polls_until_839_and_indexes_once(poll):
    log = poll()
    assert _times(log.passes) == [f"08:{m}" for m in range(10, 39, 2)] + ["08:39"]
    assert _times(log.indexed) == ["08:39"]  # nothing new: one pass of indexing at the end
    assert log.error is None


def test_earlier_gmail_failure_does_not_fail_the_job(poll):
    log = poll(arrives=(8, 13), fail_at=(2,))
    assert _times(log.passes) == ["08:10", "08:12", "08:14"]
    assert log.error is None


def test_failure_on_the_last_pass_fails_the_job(poll):
    log = poll(fail_at=(16,))
    assert len(log.passes) == 16
    assert log.error == "sources failed: gmail: HttpError"


def test_late_run_from_recovery_is_a_single_pass(poll):
    log = poll(start=(10, 0))
    assert _times(log.passes) == ["10:00"] and _times(log.indexed) == ["10:00"]
