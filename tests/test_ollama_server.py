"""Job-scoped Ollama: started only when nothing answers, stopped after the job (Dec 9 2026)."""

import datetime as dt
import sys
from types import SimpleNamespace as NS

import pytest

from agent import runner
from agent.clock import SimClock, at_et
from agent.inbox import ollama_server
from agent.inbox.ollama_server import embed_check


def ensure_ollama(clock, check=lambda: None, **kw):
    return ollama_server.ensure_ollama(clock, check=check, **kw)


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


# ------------------------------------------- Dec 16 2026: answers /api/version, can't embed


def test_up_but_cannot_embed_warns_and_lets_the_job_run(capsys):
    spawned = []
    broken = "HTTP 500: error starting llama-server: llama-server binary not found"
    with ensure_ollama(
        SimClock(NOW), check=lambda: broken, probe=lambda: True, spawn=spawned.append
    ) as started:
        assert started is False  # fetching in the job still works; embedding fails by name
    assert spawned == []
    assert "ollama.cannot_embed" in capsys.readouterr().out


def test_a_failing_check_never_breaks_the_job():
    def boom():
        raise ValueError("bad json")

    with ensure_ollama(SimClock(NOW), check=boom, probe=lambda: True) as started:
        assert started is False


def test_check_runs_only_once_a_started_server_answers():
    checked = []
    server = FakeServer()
    with ensure_ollama(
        SimClock(NOW),
        check=lambda: checked.append(1),
        probe=lambda: False,
        spawn=lambda: server,
        wait_seconds=2,
    ):
        pass
    assert checked == [] and server.stopped


@pytest.fixture
def fake_ollama(monkeypatch):
    """A local stand-in for Ollama's /api/embed: replies with ``state['reply']``."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"reply": (200, {"embeddings": [[0.1, 0.2]]}), "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["seen"].append((self.path, json.loads(body)))
            code, payload = state["reply"]
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_HOST", f"127.0.0.1:{httpd.server_port}")
    yield state
    httpd.shutdown()


def test_embed_check_embeds_a_word_with_the_agent_model(fake_ollama):
    from agent.inbox.embed import EMBED_MODEL

    assert embed_check(timeout=5) is None
    assert fake_ollama["seen"] == [("/api/embed", {"model": EMBED_MODEL, "input": "ok"})]


def test_embed_check_reports_the_servers_error(fake_ollama):
    fake_ollama["reply"] = (500, {"error": "error starting llama-server: binary not found"})
    got = embed_check(timeout=5)
    assert got == "HTTP 500: error starting llama-server: binary not found"
    fake_ollama["reply"] = (200, {"embeddings": []})
    assert embed_check(timeout=5) == "no embedding returned"


def test_embed_check_when_nothing_answers(monkeypatch):
    import socket

    with socket.socket() as s:  # a port nobody listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{port}")
    assert embed_check(timeout=5)


# --------------------------------- Dec 15 2026: the job's server outlived the killed job


def _alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(h, 10_000) != 0  # 0 = it exited (within 10 s)
    finally:
        k32.CloseHandle(h)


PARENT = """
import subprocess, sys, time
from agent.inbox.ollama_server import kill_with_this_process
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
job = kill_with_this_process(child.pid)
print(child.pid, bool(job), flush=True)
time.sleep(120)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_server_dies_when_the_job_process_is_killed():
    import subprocess

    parent = subprocess.Popen(  # noqa: S603 - this interpreter, fixed script
        [sys.executable, "-c", PARENT], stdout=subprocess.PIPE, text=True
    )
    try:
        pid, tied = parent.stdout.readline().split()
        assert tied == "True"
        parent.kill()  # what Task Scheduler does at the time limit: TerminateProcess
        parent.wait(timeout=10)
        assert not _alive(int(pid))
    finally:
        parent.kill()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_closing_the_job_stops_the_tree():
    import subprocess

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        job = ollama_server.kill_with_this_process(child.pid)
        assert job
        ollama_server.close_job(job)
        child.wait(timeout=10)  # ended (a job kill exits with code 0), not after 120 s
    finally:
        child.kill()


def test_off_windows_there_is_no_job(monkeypatch):
    monkeypatch.setattr(ollama_server.sys, "platform", "linux")
    assert ollama_server.kill_with_this_process(12345) is None
    ollama_server.close_job(None)
