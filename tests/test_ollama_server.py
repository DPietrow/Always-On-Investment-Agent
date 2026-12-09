"""Job-scoped Ollama: started only when nothing answers, stopped after the job (Dec 9 2026)."""

import datetime as dt
from types import SimpleNamespace as NS

import pytest

from agent import runner
from agent.clock import SimClock, at_et
from agent.inbox.ollama_server import ensure_ollama

NOW = at_et(dt.date(2026, 3, 13), 6)


class FakeServer:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_running_ollama_is_left_alone():
    spawned = []
    with ensure_ollama(SimClock(NOW), probe=lambda: True, spawn=spawned.append) as started:
        assert started is False
    assert spawned == []


def test_down_ollama_is_started_for_the_job_and_stopped_after():
    answers = iter([False, False, False, True])  # up on the third poll
    server = FakeServer()
    clock = SimClock(NOW)
    with ensure_ollama(clock, probe=lambda: next(answers), spawn=lambda: server) as started:
        assert started is True and not server.stopped
    assert server.stopped
    assert clock.now() == NOW + dt.timedelta(seconds=2)


def test_server_is_stopped_when_the_job_raises():
    server = FakeServer()
    probes = iter([False, True])
    with (
        pytest.raises(RuntimeError),
        ensure_ollama(SimClock(NOW), probe=lambda: next(probes), spawn=lambda: server),
    ):
        raise RuntimeError("job failed")
    assert server.stopped


def test_missing_or_broken_ollama_never_blocks_the_job():
    with ensure_ollama(SimClock(NOW), probe=lambda: False, spawn=lambda: None) as started:
        assert started is False

    def boom():
        raise FileNotFoundError("ollama.exe")

    with ensure_ollama(SimClock(NOW), probe=lambda: False, spawn=boom) as started:
        assert started is False


def test_gives_up_waiting_but_still_stops_it():
    server = FakeServer()
    clock = SimClock(NOW)
    with ensure_ollama(clock, probe=lambda: False, spawn=lambda: server, wait_seconds=5):
        pass
    assert server.stopped and clock.now() == NOW + dt.timedelta(seconds=5)


def test_only_live_embedding_jobs_use_the_guard():
    used = []
    rt = NS(target="live", clock=SimClock(NOW), extra={"ensure_ollama": used.append})
    for job in sorted(runner.OLLAMA_JOBS):
        runner._ollama_for(job, rt)
    runner._ollama_for("missing-report-check", rt)  # must see Ollama as it really is
    runner._ollama_for("sync-portfolio", rt)
    runner._ollama_for("report", NS(target="test", clock=rt.clock, extra=rt.extra))
    assert len(used) == len(runner.OLLAMA_JOBS) == 5
    assert {"ingest-morning", "newsletter-poll", "report"} <= runner.OLLAMA_JOBS
