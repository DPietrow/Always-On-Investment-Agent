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
from agent.evals import verifier_l1 as l1
from agent.evals.verifier_l1 import Check
from agent.generate.ledger import ON_DEMAND_BUY_JOB, record_control, record_recommendations
from agent.generate.packet import Packet, build_packet, store_packet
from agent.generate.report import GeneratorError, Report, generate, pick_slots, render
from agent.jobs import JobContext
from agent.llm import LLMClient
from agent.outbox import Outbox, OutboxError

ANCHOR_NEWSLETTER = "24/7 Wall St"
POLL_MINUTES = 2
WAIT_UNTIL = (8, 40)
LATE_AFTER = (8, 45)
FOLD_AT = (12, 0)
POST_ATTEMPTS = 3
FOOTER = (
    "_Rate this report with 👍 or 👎 on any part. Questions: reply in the thread on this message._"
)
# The chat's on-demand run has no thread of its own: the thread opens on the chat's summary
# just below it, where the owner reads on (owner request 2026-12-12).
ON_DEMAND_FOOTER = (
    "_Rate this analysis with 👍 or 👎 on any part. Questions: reply in the thread on my "
    "summary just below._"
)


def thread_title(
    kind: str,
    job_name: str | None,
    day,
    run_id: int,
    simulated: bool,
    focus: str | None = None,
) -> str:
    tag = "[SIM] " if simulated else ""
    title = "Buy candidates" if kind == "buy-candidates" else "Report"
    if job_name == ON_DEMAND_BUY_JOB:
        title = f"{focus}: buy-candidates analysis" if focus else "Buy candidates (on demand)"
    return f"{tag}{title} {day} · run {run_id}"


@dataclass
class ReportDeps:
    cfg: object
    embedder: object
    llm: LLMClient
    outbox: Outbox
    refresh_inbox: Callable[[JobContext], None] | None = None  # gmail fetch + index (live)
    verify: Callable[[Report, Packet], list[Check]] | None = l1.verify_l1
    # Production: L1 scores are written by the evaluator role (agent_reader may not write
    # agent.verifier_scores). None: store on the job's own connection (tests, simulations).
    scores_dsn: str | None = None
    # Layer 2 (owner-approved rubric, Opus): scores every posted report afterwards; it never
    # delays or blocks the post. (report, packet) -> (checks, injection_attempts, data).
    l2: Callable[[Report, Packet], tuple] | None = None
    # Haiku re-ranking of search results for the packet's excerpts (None: hybrid order)
    reranker: Callable | None = None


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


def _post_with_retry(ctx, deps, parts, thread_name, channel="daily_report"):
    last = None
    for attempt in range(POST_ATTEMPTS):
        try:
            return deps.outbox.post_report(parts, thread_name, channel)
        except OutboxError as e:
            last = e
            ctx.clock.sleep(30 * (attempt + 1))
    raise last  # type: ignore[misc]


BUY_MODEL = "claude-opus-5-5"


def run_report(
    ctx: JobContext,
    deps: ReportDeps,
    kind: str = "report",
    *,
    job_name: str | None = None,
    channel: str = "daily_report",
    focus: str | None = None,
) -> int | None:
    """Handler body for job ``report`` (returns the run_id; None when folded) and, with
    ``kind="buy-candidates"``, the deeper Opus run the evening before a contribution date
    (P6.5): no newsletter wait, no fold, picks allowed, posted for discussion.

    ``job_name``/``channel``: the owner's on-demand run from chat is stored as
    ``buy-candidates-chat`` (tracked, but left out of the scoreboard and the kill criterion)
    and posted in #chat. ``focus``: the owner's single-stock run (a ticker), see build_packet."""
    buy = kind == "buy-candidates"
    conn, clock = ctx.conn, ctx.clock
    day = clock.today()
    if not buy and clock.now() >= at_et(day, *FOLD_AT):
        return None  # too late: folded into the next report / digest (Phase 5)
    cost_before = deps.llm.usage["cost_usd"]
    tokens_before = deps.llm.usage["tokens"]
    ctx.extra["usage"] = {"tokens": 0, "cost_usd": 0.0}  # this run's share, for job_runs
    has_anchor = True if buy else wait_for_newsletter(ctx, deps)
    prompt_override = None
    if buy:
        from dataclasses import replace

        from agent.llm import load_prompt

        prompt_override = replace(load_prompt("generator"), model=BUY_MODEL, effort="high")
    now = clock.now()
    packet = build_packet(
        conn, deps.cfg, deps.embedder, now, day, deps.reranker, focus=focus if buy else None
    )
    store_packet(conn, packet, now)
    conn.commit()

    def record_share() -> None:
        ctx.extra["usage"]["tokens"] = deps.llm.usage["tokens"] - tokens_before
        ctx.extra["usage"]["cost_usd"] = deps.llm.usage["cost_usd"] - cost_before

    checks: list[Check] = []
    try:
        report, prompt = generate(deps.llm, packet, prompt_override, buy_run=buy)
        if deps.verify:
            checks = deps.verify(report, packet)
            if not l1.passed(checks):  # P3.5: one regeneration with the failures fed back
                report, prompt = generate(
                    deps.llm, packet, prompt_override, buy_run=buy, feedback=l1.feedback(checks)
                )
                checks = deps.verify(report, packet)
    except GeneratorError as e:
        record_share()
        _log(deps, f"⚠️ {kind} {day}: generation failed, nothing posted ({e}).")
        raise
    record_share()
    late = not buy and clock.now() > at_et(day, *LATE_AFTER)
    parts = render(
        report,
        packet,
        late_at=clock.now() if late else None,
        newsletter_missing=None if has_anchor else ANCHOR_NEWSLETTER,
        simulated=ctx.mode == "simulated",
        warning=None if l1.passed(checks) else l1.feedback(checks),
        footer=ON_DEMAND_FOOTER if job_name == ON_DEMAND_BUY_JOB else FOOTER,
        buy_run=buy,
        on_demand=job_name == ON_DEMAND_BUY_JOB,
    )
    slots = pick_slots(packet, buy_run=buy)
    picks_made = sum(1 for i in report.items if i.kind == "pick")
    # P6.3: broker trades the owner didn't mention get one deterministic question line.
    from agent.portfolio import reconcile

    # posted as the first message inside the report's thread (where the owner replies)
    question_ids, question = ([], None) if buy else reconcile.report_questions(conn)
    run_id = conn.execute(
        """INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, model,
               packet_hash, report_text, tokens_in, tokens_out, cost_usd, created_at,
               pick_slots, pick_eligible, picks_made, pick_shortfall)
           VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s, %s, %s, %s, %s)
           RETURNING run_id""",
        (
            job_name or kind,
            day,
            ctx.mode,
            prompt.version,
            prompt.model,
            packet.hash,
            "\n".join(parts),
            round(deps.llm.usage["cost_usd"] - cost_before, 6),
            clock.now(),
            slots.slots,
            slots.eligible,
            picks_made,
            # the reason line as posted (None when every allowed pick was made)
            slots.note(picks_made, report.pick_shortfall),
        ),
    ).fetchone()[0]
    conn.commit()
    if deps.scores_dsn:
        with psycopg.connect(deps.scores_dsn) as ec:
            l1.store_scores(ec, run_id, checks, clock.now())
    else:
        l1.store_scores(conn, run_id, checks, clock.now())
        conn.commit()
    try:
        on_demand = job_name == ON_DEMAND_BUY_JOB
        title = thread_title(kind, job_name, day, run_id, ctx.mode == "simulated", focus)
        posted = _post_with_retry(ctx, deps, parts, None if on_demand else title, channel)
    except OutboxError as e:
        _log(
            deps,
            f"⚠️ Report {day} (run {run_id}) could not be posted after "
            f"{POST_ATTEMPTS} attempts: {e}",
        )
        raise
    # P3.1/P3.2: ledger entries use the actual posting time (never earlier).
    posted_at = clock.now()
    # Thread -> run_id mapping (the Phase 4 bot links discussion in the thread to this run).
    # Every part is recorded with the run, so 👍/👎 counts on whichever part it lands.
    channels = getattr(deps.outbox, "channels", None)
    channel_id = getattr(channels, channel) if channels else channel
    for message_id, part in zip(posted.message_ids, parts, strict=True):
        conn.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, thread_id, run_id, author,"
            " body, sent_at) VALUES (%s, %s, %s, %s, 'agent', %s, %s)"
            " ON CONFLICT (discord_id) DO NOTHING",
            (message_id, channel_id, posted.thread_id, run_id, part, posted_at),
        )
    if question and posted.thread_id:
        try:
            qid = deps.outbox.post_in_thread(posted.thread_id, question)
        except OutboxError as e:  # non-essential: asked again in the next report
            _log(deps, f"Portfolio question for run {run_id} not posted: {e}")
            question_ids = []
        else:
            conn.execute(
                "INSERT INTO agent.messages (discord_id, channel_id, thread_id, run_id, author,"
                " body, sent_at) VALUES (%s, %s, %s, %s, 'agent', %s, %s)"
                " ON CONFLICT (discord_id) DO NOTHING",
                (qid, channel_id, posted.thread_id, run_id, question, posted_at),
            )
    elif question:  # no thread to ask in: ask again next time
        question_ids = []
    reconcile.mark_mentioned(conn, question_ids, posted_at)
    record_recommendations(conn, run_id, report, packet, posted_at, prompt.version)
    if not buy:
        record_control(conn, packet, posted_at, ctx.mode, deps.cfg.policy.picks_per_period[1])
    conn.commit()
    if deps.l2 is not None:
        _layer2(ctx, deps, run_id, report, packet, kind, day)
    return run_id


def _layer2(ctx, deps: ReportDeps, run_id: int, report, packet, kind: str, day) -> None:
    """Score the posted report with the rubric; flag injection findings in #log. Best effort:
    a failure is logged, the report stays posted."""
    from agent.evals import verifier_l2 as l2
    from agent.llm import load_prompt

    try:
        checks, attempts, data = deps.l2(report, packet)
    except Exception as e:
        _log(deps, f"Layer 2 scoring of {kind} {day} (run {run_id}) failed: {str(e)[:200]}")
        return
    version = load_prompt("verifier_rubric").version
    now = ctx.clock.now()
    if deps.scores_dsn:
        with psycopg.connect(deps.scores_dsn) as ec:
            l2.store_l2(ec, run_id, data, version, now)
    else:
        l2.store_l2(ctx.conn, run_id, data, version, now)
        ctx.conn.commit()
    failed = [c.name for c in checks if not c.passed]
    if attempts or "injection_check" in failed:
        _log(
            deps,
            f"⚠️ {kind} {day} (run {run_id}): Layer 2 found possible injection attempts "
            f"in excerpts {attempts[:8]}; injection_check "
            f"{'FAILED' if 'injection_check' in failed else 'passed'}.",
        )
    elif failed:
        _log(deps, f"{kind} {day} (run {run_id}): Layer 2 scored below 4 on {', '.join(failed)}.")


def _log(deps: ReportDeps, text: str) -> None:
    # #log is best effort; the job_runs row records the failure regardless
    with contextlib.suppress(OutboxError):
        deps.outbox.post("log", text)
