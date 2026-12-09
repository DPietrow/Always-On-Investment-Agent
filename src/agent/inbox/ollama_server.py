"""Keep Ollama available for the jobs that embed, without a permanent second server.

The Ollama app starts the server at logon, so after an unattended restart (Windows Update at
night, Dec 9 2026) the morning jobs had no embeddings. A boot-time ``ollama serve`` task was
tried and rejected: the app, finding the port taken at logon, retries its own server every
second for as long as the other one runs. Instead each embedding job checks Ollama first and,
only if nothing answers, runs ``ollama serve`` for the job's duration and stops it after. If
the app starts meanwhile it retries until the job ends, then takes over.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import structlog

from agent.clock import Clock

log = structlog.get_logger()

WAIT_SECONDS = 60


def ollama_up() -> bool:
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
    if not host.startswith("http"):
        host = "http://" + host
    try:
        with urllib.request.urlopen(host.rstrip("/") + "/api/version", timeout=3) as r:  # noqa: S310 - local
            return r.status == 200
    except OSError:
        return False


def find_ollama() -> str | None:
    """ollama.exe on PATH, else the per-user install location, else None."""
    found = shutil.which("ollama")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    exe = Path(local) / "Programs" / "Ollama" / "ollama.exe" if local else None
    return str(exe) if exe and exe.exists() else None


class Server:
    """A job-scoped ``ollama serve`` (the process tree is stopped on Windows)."""

    def __init__(self, exe: str) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(  # noqa: S603 - our own binary, fixed argument
            [exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )

    def stop(self) -> None:
        if self.proc.poll() is not None:
            return
        if sys.platform == "win32":  # serve starts model runners as children
            taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32")
            subprocess.run(  # noqa: S603 - fixed arguments, full path
                [os.path.join(taskkill, "taskkill.exe"), "/PID", str(self.proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def _spawn() -> Server | None:
    exe = find_ollama()
    return Server(exe) if exe else None


@contextmanager
def ensure_ollama(
    clock: Clock,
    probe: Callable[[], bool] = ollama_up,
    spawn: Callable[[], object | None] = _spawn,
    wait_seconds: int = WAIT_SECONDS,
) -> Iterator[bool]:
    """Yields True if this job started the server. Never raises for Ollama itself: if it
    can't be started, the job runs and fails with its own (named) error."""
    if probe():
        yield False
        return
    try:
        server = spawn()
    except OSError as e:
        log.warning("ollama.start_failed", error=type(e).__name__)
        server = None
    if server is None:
        log.warning("ollama.down_not_started")
        yield False
        return
    waited = 0
    while not probe() and waited < wait_seconds:
        clock.sleep(1)
        waited += 1
    log.info("ollama.started_for_job", ready=waited < wait_seconds, waited_s=waited)
    try:
        yield True
    finally:
        server.stop()
        log.info("ollama.stopped_after_job")
