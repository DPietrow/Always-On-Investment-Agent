"""Report and newsletter-poll jobs (P2.5).

* Wait for the anchor newsletter (24/7 Wall St) until 8:40; then post without it and say so.
* Packet -> generate (essential: runs even over budget) -> store run -> post with a thread.
* Generator failure: nothing is posted; the error goes to #log; the job fails.
* Discord failure: retried 3 times, then reported to #log (job fails if #log fails too).
* Late until noon (marked "late"); after noon nothing is posted (Phase 5 folds it).
The verifier (Phase 3) plugs in between generation and posting.
"""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

import psycopg

from agent.clock import at_et
from agent.generate.packet import Packet, build_packet, store_packet
from agent.generate.report import GeneratorError, Report, generate, render
from agent.jobs import JobContext
from agent.llm import LLMClient
from agent.outbox import Outbox, OutboxError

ANCHOR_NEWSLETTER = "24/7 Wall St"
POLL_MINUTES = 2
WAIT_UNTIL = (8, 40)
LATE_AFTER = (8, 45)
FOLD_AT = (12, 0)
POST_ATTEMPTS = 3


@dataclass
class ReportDeps:
    cfg: object
    embedder: object
    llm: LLMClient
    outbox: Outbox
    refresh_inbox: Callable[[JobContext], None] | None = None  # gmail fetch + index (live)
    verify: Callable[[Report, Packet], tuple[bool, str]] | None = None  # Phase 3


def anchor_arrived(conn: psycopg.Connection, day: dt.date, now: dt.datetime) -> bool:
    row = conn.execute(
        """SELECT 1 FROM text.documents WHERE doc_type = 'newsletter'
           AND source ILIKE %s AND available_at >= %s AND available_at <= %s LIMIT 1""",
        (f"gmail:%{ANCHOR_NEWSLETTER}%", at_et(day, 0), now),
    ).fetchone()
    return row is not None


def wait_for_newsletter(ctx: JobContext, deps: ReportDeps) -> bool:
    day = ctx.clock.today()
    deadline = at_et(day, *WAIT_UNTIL)
    while True:
        if deps.refresh_inbox:
            deps.refresh_inbox(ctx)
        if anchor_arrived(ctx.conn, day, ctx.clock.now()):
            return True
        if ctx.clock.now() >= deadline:
            return False
        ctx.clock.sleep(min(POLL_MINUTES * 60, (deadline - ctx.clock.now()).total_seconds()))


def _post_with_retry(ctx, deps, parts, thread_name):
    last = None
    for attempt in range(POST_ATTEMPTS):
        try:
            return deps.outbox.post_report(parts, thread_name)
        except OutboxError as e:
            last = e
            ctx.clock.sleep(30 * (attempt + 1))
    raise last  # type: ignore[misc]


def run_report(ctx: JobContext, deps: ReportDeps) -> int | None:
    """Handler body for job ``report``. Returns the run_id (None when folded)."""
    conn, clock = ctx.conn, ctx.clock
    day = clock.today()
    if clock.now() >= at_et(day, *FOLD_AT):
        return None  # too late: folded into the next report / digest (Phase 5)
    cost_before = deps.llm.usage["cost_usd"]
    tokens_before = deps.llm.usage["tokens"]
    ctx.extra["usage"] = {"tokens": 0, "cost_usd": 0.0}  # this run's share, for job_runs
    has_anchor = wait_for_newsletter(ctx, deps)
    now = clock.now()
    packet = build_packet(conn, deps.cfg, deps.embedder, now, day)
    store_packet(conn, packet, now)
    conn.commit()

    def record_share() -> None:
        ctx.extra["usage"]["tokens"] = deps.llm.usage["tokens"] - tokens_before
        ctx.extra["usage"]["cost_usd"] = deps.llm.usage["cost_usd"] - cost_before

    try:
        report, prompt = generate(deps.llm, packet)
        if deps.verify:
            ok, feedback = deps.verify(report, packet)
            if not ok:
                report, prompt = generate(deps.llm, packet, feedback=feedback)
    except GeneratorError as e:
        record_share()
        _log(deps, f"⚠️ Report {day}: generation failed, nothing posted ({e}).")
        raise
    record_share()
    late = clock.now() > at_et(day, *LATE_AFTER)
    parts = render(
        report,
        packet,
        late_at=clock.now() if late else None,
        newsletter_missing=None if has_anchor else ANCHOR_NEWSLETTER,
        simulated=ctx.mode == "simulated",
    )
    run_id = conn.execute(
        """INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, model,
               packet_hash, report_text, tokens_in, tokens_out, cost_usd, created_at)
           VALUES ('report', %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s) RETURNING run_id""",
        (
            day,
            ctx.mode,
            prompt.version,
            prompt.model,
            packet.hash,
            "\n".join(parts),
            round(deps.llm.usage["cost_usd"] - cost_before, 6),
            clock.now(),
        ),
    ).fetchone()[0]
    conn.commit()
    try:
        tag = "[SIM] " if ctx.mode == "simulated" else ""
        _post_with_retry(ctx, deps, parts, f"{tag}Report {day} · run {run_id}")
    except OutboxError as e:
        _log(
            deps,
            f"⚠️ Report {day} (run {run_id}) could not be posted after "
            f"{POST_ATTEMPTS} attempts: {e}",
        )
        raise
    return run_id


def _log(deps: ReportDeps, text: str) -> None:
    # #log is best effort; the job_runs row records the failure regardless
    with contextlib.suppress(OutboxError):
        deps.outbox.post("log", text)
