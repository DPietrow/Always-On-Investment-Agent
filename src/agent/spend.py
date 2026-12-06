"""LLM spend ledger (``agent.llm_spend``): every real Anthropic API response is recorded by the
client itself, so reports and the monthly budget guard see all real spend, including commands,
evaluations and simulations that don't run as scheduled jobs.

The CLI enables the ledger at start-up (``enable``); tests never do, so they write nothing.
Recording never breaks a job: a database problem is logged and the call's result is kept.
"""

from __future__ import annotations

import contextvars
import datetime as dt

import psycopg
import structlog

log = structlog.get_logger()

CURRENT_JOB: contextvars.ContextVar[str] = contextvars.ContextVar("current_job", default="cli")
_DSN: str | None = None


def enable(dsn: str) -> None:
    global _DSN
    _DSN = dsn


def disable() -> None:
    global _DSN
    _DSN = None


def enabled() -> bool:
    return _DSN is not None


def record(
    model: str,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    batch: bool = False,
    at: dt.datetime | None = None,
    job: str | None = None,
) -> None:
    if _DSN is None:
        return
    from agent.clock import SystemClock

    try:
        with psycopg.connect(_DSN, connect_timeout=5) as conn:
            conn.execute(
                "INSERT INTO agent.llm_spend (at, job_name, model, tokens_in, tokens_out,"
                " cost_usd, batch) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    at or SystemClock().now(),
                    job or CURRENT_JOB.get(),
                    model,
                    tokens_in,
                    tokens_out,
                    round(cost_usd, 6),
                    batch,
                ),
            )
    except psycopg.Error as e:
        log.warning("spend.record_failed", error=type(e).__name__)


def month_to_date(now: dt.datetime | None = None) -> float:
    """Real spend this calendar month (0.0 when the ledger isn't enabled)."""
    if _DSN is None:
        return 0.0
    from agent.clock import SystemClock

    now = now or SystemClock().now()
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    try:
        with psycopg.connect(_DSN, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT coalesce(sum(cost_usd), 0) FROM agent.llm_spend WHERE at >= %s", (start,)
            ).fetchone()
        return float(row[0])
    except psycopg.Error as e:
        log.warning("spend.read_failed", error=type(e).__name__)
        return 0.0
