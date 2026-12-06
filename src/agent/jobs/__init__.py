"""Job registry and runner.

``run_job`` is the single entry point for every scheduled job, live or simulated: it takes the
job's advisory lock (a duplicate run exits immediately as ``skipped``), logs the run in
``agent.job_runs`` with times from the injected clock, and records failures without letting
one job crash the scheduler.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

import psycopg

from agent.clock import Clock
from agent.db import try_advisory_lock

Mode = Literal["live", "simulated", "replay"]
Status = Literal["success", "failed", "skipped"]


@dataclass
class JobContext:
    conn: psycopg.Connection
    clock: Clock
    mode: Mode
    scenario: str | None = None
    extra: dict = field(default_factory=dict)


Handler = Callable[[JobContext], "str | None"]  # returns the new watermark (or None)

REGISTRY: dict[str, Handler] = {}


def register(name: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        REGISTRY[name] = fn
        return fn

    return deco


@dataclass(frozen=True)
class JobResult:
    job_run_id: int | None
    name: str
    status: Status
    error: str | None = None


def _short_error(exc: BaseException) -> str:
    # Exception text only (no tracebacks or locals) to keep secrets out of the log table.
    return f"{type(exc).__name__}: {exc}"[:500]


def run_job(
    name: str,
    ctx: JobContext,
    registry: dict[str, Handler] | None = None,
) -> JobResult:
    registry = REGISTRY if registry is None else registry
    if name not in registry:
        raise KeyError(f"no handler registered for job {name!r}")
    with try_advisory_lock(ctx.conn, f"job:{name}") as got:
        if not got:
            return _log_skipped(name, ctx)
        job_run_id = ctx.conn.execute(
            "INSERT INTO agent.job_runs (job_name, mode, started_at, status)"
            " VALUES (%s, %s, %s, 'running') RETURNING job_run_id",
            (name, ctx.mode, ctx.clock.now()),
        ).fetchone()[0]
        ctx.conn.commit()
        try:
            watermark = registry[name](ctx)
        except Exception as exc:
            ctx.conn.rollback()
            err = _short_error(exc)
            ctx.conn.execute(
                "UPDATE agent.job_runs SET status='failed', finished_at=%s, error=%s"
                " WHERE job_run_id=%s",
                (ctx.clock.now(), err, job_run_id),
            )
            ctx.conn.commit()
            return JobResult(job_run_id, name, "failed", err)
        ctx.conn.execute(
            "UPDATE agent.job_runs SET status='success', finished_at=%s, watermark=%s"
            " WHERE job_run_id=%s",
            (ctx.clock.now(), watermark, job_run_id),
        )
        ctx.conn.commit()
        return JobResult(job_run_id, name, "success")


def _log_skipped(name: str, ctx: JobContext) -> JobResult:
    now = ctx.clock.now()
    job_run_id = ctx.conn.execute(
        "INSERT INTO agent.job_runs (job_name, mode, started_at, finished_at, status, error)"
        " VALUES (%s, %s, %s, %s, 'skipped', 'lock held by another run') RETURNING job_run_id",
        (name, ctx.mode, now, now),
    ).fetchone()[0]
    ctx.conn.commit()
    return JobResult(job_run_id, name, "skipped")
