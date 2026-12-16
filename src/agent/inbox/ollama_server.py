"""Keep Ollama available for the jobs that embed, without a permanent second server.

The Ollama app starts the server at logon, so after an unattended restart (Windows Update at
night, Dec 9 2026) the morning jobs had no embeddings. A boot-time ``ollama serve`` task was
tried and rejected: the app, finding the port taken at logon, retries its own server every
second for as long as the other one runs. Instead each embedding job checks Ollama first and,
only if nothing answers, runs ``ollama serve`` for the job's duration and stops it after. If
the app starts meanwhile it retries until the job ends, then takes over.

Dec 15 2026: a recovery run was killed at its task time limit and its job-scoped server
outlived it (Task Scheduler stops the job's process, not its children). That server held
ollama.exe open, the app's auto-update couldn't replace it and rolled back without the model
runners, and the orphan kept answering /api/version while every embedding failed. So the
server now lives in a Windows Job Object that kills it when the job's process goes, and the
health check embeds a word (:func:`embed_check`) as well as asking for the version.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import structlog

from agent.clock import Clock

log = structlog.get_logger()

WAIT_SECONDS = 60
EMBED_CHECK_TIMEOUT = 180  # a cold model load takes seconds; a broken install fails at once


def _host() -> str:
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
    if not host.startswith("http"):
        host = "http://" + host
    return host.rstrip("/")


def ollama_up() -> bool:
    try:
        with urllib.request.urlopen(_host() + "/api/version", timeout=3) as r:  # noqa: S310 - local
            return r.status == 200
    except OSError:
        return False


def embed_check(model: str | None = None, timeout: float = EMBED_CHECK_TIMEOUT) -> str | None:
    """Embed one word with the agent's model. None if it works, else a short reason. A server
    can answer /api/version and still be unable to load a model (Dec 16 2026)."""
    if model is None:
        from agent.inbox.embed import EMBED_MODEL

        model = EMBED_MODEL
    body = json.dumps({"model": model, "input": "ok"}).encode()
    req = urllib.request.Request(  # noqa: S310 - local server, fixed path
        _host() + "/api/embed", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - local
            vectors = json.loads(r.read() or b"{}").get("embeddings") or []
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("error") or ""
        except ValueError:
            detail = ""
        return f"HTTP {e.code}: {detail}"[:300] if detail else f"HTTP {e.code}"
    except (OSError, ValueError) as e:
        return f"{type(e).__name__}: {e}"[:300]
    return None if vectors and vectors[0] else "no embedding returned"


def find_ollama() -> str | None:
    """ollama.exe on PATH, else the per-user install location, else None."""
    found = shutil.which("ollama")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    exe = Path(local) / "Programs" / "Ollama" / "ollama.exe" if local else None
    return str(exe) if exe and exe.exists() else None


# ------------------------------------------------------------ Windows: die with the job process

_JOB_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
_KILL_ON_JOB_CLOSE = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
_PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001


def kill_with_this_process(pid: int) -> int | None:
    """Put process ``pid`` (and the children it starts later) in a new Job Object that Windows
    kills when its last handle closes. This process holds the only handle, so the child dies
    when this process ends, however it ends (task time limit, taskkill, crash). Returns the
    job handle (close it to kill the tree now), or None off Windows or if Windows refused."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", Basic),
            ("IoInfo", Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)

    job = k32.CreateJobObjectW(None, None)
    if not job:
        log.warning("ollama.job_object_failed", step="create", code=ctypes.get_last_error())
        return None
    info = Extended()
    info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
    proc = None
    try:
        if not k32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMITS, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
        proc = k32.OpenProcess(_PROCESS_SET_QUOTA_AND_TERMINATE, False, pid)
        if not proc:
            raise OSError(ctypes.get_last_error(), "OpenProcess")
        if not k32.AssignProcessToJobObject(job, proc):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
    except OSError as e:
        log.warning("ollama.job_object_failed", step=e.strerror, code=e.errno)
        k32.CloseHandle(job)
        return None
    finally:
        if proc:
            k32.CloseHandle(proc)
    return job


def close_job(job: int | None) -> None:
    """Close a handle from :func:`kill_with_this_process`: Windows kills the processes in it."""
    if job and sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        k32.CloseHandle(job)


class Server:
    """A job-scoped ``ollama serve``. On Windows it is tied to this process by a Job Object, so
    it (and the model runners it starts) can't outlive the job."""

    def __init__(self, exe: str) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(  # noqa: S603 - our own binary, fixed argument
            [exe, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        self.job = kill_with_this_process(self.proc.pid)

    def stop(self) -> None:
        job, self.job = self.job, None
        close_job(job)  # kills the server and its runners
        if self.proc.poll() is not None:
            return
        if sys.platform == "win32":  # no job object: stop the tree by hand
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
    check: Callable[[], str | None] = embed_check,
) -> Iterator[bool]:
    """Yields True if this job started the server. Never raises for Ollama itself: if it
    can't be started, or answers but can't embed, the job runs (its fetching still works)
    and fails with its own (named) error where it embeds."""
    if probe():
        _warn_if_cannot_embed(check)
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
    ready = waited < wait_seconds
    log.info("ollama.started_for_job", ready=ready, waited_s=waited)
    if ready:
        _warn_if_cannot_embed(check)
    try:
        yield True
    finally:
        server.stop()
        log.info("ollama.stopped_after_job")


def _warn_if_cannot_embed(check: Callable[[], str | None]) -> None:
    try:
        error = check()
    except Exception as e:  # the check must never be what breaks a job
        error = f"{type(e).__name__}: {e}"
    if error:
        log.warning("ollama.cannot_embed", error=error)
