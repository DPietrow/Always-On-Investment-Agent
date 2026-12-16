"""Why today's report is missing: the cause lines for the 9:15 missing-report alert.

Reads today's job_runs (the report and the jobs it depends on), names known failure causes
(Ollama down or broken, LLM budget, Anthropic API, database), and adds two system facts when they
matter: whether Ollama answers and can embed now, and a PC restart since yesterday evening (with
Windows' reason). System probes are injectable so tests stay deterministic; each one is
best-effort and returns None when it can't tell.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

import psycopg

from agent.clock import ET, SystemClock, at_et

UPSTREAM = ("ingest-morning", "newsletter-poll")  # what the report reads that morning
KNOWN = (  # (pattern in the error, plain cause); first match wins
    (  # Dec 16 2026: an interrupted auto-update left Ollama without its model runners
        re.compile(r"llama-server|llama runner|cannot embed", re.I),
        "Ollama was running but couldn't load the embedding model (a broken Ollama install)",
    ),
    (re.compile(r"ollama", re.I), "Ollama (local embeddings) wasn't running"),
    (re.compile(r"budget", re.I), "the monthly LLM budget cap was reached"),
    (
        re.compile(r"anthropic|APIConnectionError|APIStatusError|overloaded|rate.?limit", re.I),
        "the Anthropic API failed",
    ),
    (
        re.compile(r"psycopg|OperationalError|connection to server|password authentication", re.I),
        "the database wasn't reachable",
    ),
)
UPDATE_PROCESSES = re.compile(r"TrustedInstaller|MoUsoCoreWorker|UsoClient|wuauclt", re.I)


@dataclass(frozen=True)
class Probes:
    ollama_up: Callable[[], bool | None] = lambda: None
    ollama_embed_error: Callable[[], str | None] = lambda: None  # asked only when Ollama is up
    last_boot: Callable[[], tuple[dt.datetime, str | None] | None] = lambda: None


def cause_of(error: str | None) -> str | None:
    for pattern, cause in KNOWN:
        if error and pattern.search(error):
            return cause
    return None


def _short(error: str | None, limit: int = 160) -> str:
    line = (error or "no error recorded").strip().splitlines()[0]
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _runs(conn: psycopg.Connection, day: dt.date) -> list[tuple[str, dt.datetime, str, str | None]]:
    return conn.execute(
        "SELECT job_name, started_at, status, error FROM agent.job_runs"
        " WHERE job_name = ANY(%s) AND started_at >= %s AND started_at < %s"
        " ORDER BY started_at",
        (["report", *UPSTREAM], at_et(day, 0), at_et(day + dt.timedelta(days=1), 0)),
    ).fetchall()


def diagnose(conn: psycopg.Connection, day: dt.date, now: dt.datetime, probes: Probes) -> list[str]:
    """Plain-language cause lines for a missing report (empty if nothing can be said)."""
    runs = _runs(conn, day)
    reports = [r for r in runs if r[0] == "report"]
    failed_upstream = [r for r in runs if r[0] in UPSTREAM and r[2] == "failed"]
    lines: list[str] = []
    causes: list[str] = []
    if reports:
        _, started, status, error = reports[-1]
        when = started.astimezone(ET)
        if status == "failed":
            lines.append(f"The report job failed at {when:%H:%M}: {_short(error)}")
            causes.append(cause_of(error) or "")
        elif status == "running":
            lines.append(f"The report job started at {when:%H:%M} and hasn't finished.")
        else:
            lines.append(f"The report job was {status} at {when:%H:%M}: {_short(error)}")
    else:
        lines.append("The report job never started (the PC was off, asleep or not scheduled).")
    if failed_upstream:
        parts = [f"{n} at {s.astimezone(ET):%H:%M}" for n, s, _, _ in failed_upstream]
        lines.append("Also failed this morning: " + ", ".join(parts) + ".")
        causes += [cause_of(e) or "" for *_, e in failed_upstream]
    named = list(dict.fromkeys(c for c in causes if c))
    if named:
        lines.append("Likely cause: " + "; ".join(named) + ".")
    if any("Ollama" in c for c in named):
        up = probes.ollama_up()
        if up is False:
            lines.append("Ollama is still down now.")
        elif up:
            error = probes.ollama_embed_error()
            if error:
                lines.append(
                    f"Ollama answers now but still can't embed ({_short(error, 120)}). Its "
                    "install is probably broken (an interrupted auto-update does this): "
                    "reinstall Ollama."
                )
            else:
                lines.append("Ollama is up and embedding now.")
    boot = probes.last_boot()
    if boot is not None:
        booted, reason = boot
        if now - booted <= dt.timedelta(hours=24) and booted <= now:
            why = f" ({reason})" if reason else ""
            lines.append(
                f"The PC restarted at {booted.astimezone(ET):%a %H:%M}{why}; apps that start "
                "at logon (like the Ollama app) weren't running until someone logged on."
            )
    if reports and reports[-1][2] == "failed":
        # a failed run marks its slot missed; recovery only replays slots that never ran
        lines.append(
            "It won't be retried automatically: fix the cause, then run `agent run report` "
            "(posts until noon)."
        )
    elif not reports:
        lines.append("The recovery job posts it late (until noon) when the PC is back.")
    return lines


# ------------------------------------------------------------------------------ system probes


def _windows_boot() -> tuple[dt.datetime, str | None] | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        up_ms = ctypes.windll.kernel32.GetTickCount64  # type: ignore[attr-defined]
        up_ms.restype = ctypes.c_ulonglong
        booted = SystemClock().now().astimezone(ET) - dt.timedelta(milliseconds=up_ms())
    except Exception:
        return None
    return booted, _restart_reason(booted)


def _restart_reason(booted: dt.datetime) -> str | None:
    """Windows' own record of the last shutdown: event 1074 (who restarted it) or 6008
    (unexpected shutdown), if it falls in the hour before boot."""
    wevtutil = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "wevtutil.exe")
    try:
        out = subprocess.run(  # noqa: S603 - fixed arguments, full path
            [
                wevtutil,
                "qe",
                "System",
                "/q:*[System[(EventID=1074 or EventID=6008)]]",
                "/c:1",
                "/rd:true",
                "/f:xml",  # SystemTime is real UTC here (the text format prints local + "Z")
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return restart_reason_from_xml(out, booted)


def restart_reason_from_xml(xml: str, booted: dt.datetime) -> str | None:
    m = re.search(r"SystemTime=['\"]([^'\"]+)['\"]", xml)
    if not m:
        return None
    try:
        at = dt.datetime.fromisoformat(m[1].replace("Z", "+00:00")).astimezone(ET)
    except ValueError:
        return None
    if not (booted - dt.timedelta(hours=1) <= at <= booted):
        return None
    if re.search(r"<EventID[^>]*>6008<", xml):
        return "after an unexpected shutdown"
    if UPDATE_PROCESSES.search(xml):
        return "Windows Update"
    return None


def system_probes() -> Probes:
    from agent.inbox.ollama_server import embed_check, ollama_up

    return Probes(ollama_up=ollama_up, ollama_embed_error=embed_check, last_boot=_windows_boot)
