"""Production job dispatcher: ``agent run <job>`` (what each Task Scheduler task executes).

Each job connects as its own least-privilege role, re-checks its day rule (trading days,
contribution windows) unless forced, runs under ``run_job`` (advisory lock + job_runs log), and
marks today's schedule slot. Jobs whose phase isn't built yet run their stub (logged no-op).
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace

import psycopg

from agent import db
from agent.clock import Clock, SystemClock
from agent.jobs import REGISTRY, JobContext, run_job
from agent.schedule import checks, slots
from agent.schedule.jobs import JOBS, JobSpec

MORNING_SOURCES = ("fred", "finnhub")
EVENING_SOURCES = ("sec-tickers", "etf-holdings", "tiingo-prices", "edgar", "finnhub", "roic")
NEWSLETTER_SOURCES = ("gmail",)
LOG_ROLE = {  # connection role for each job's run_job log (and its main work)
    "maintenance": "scheduler",
    "backup-offsite": "scheduler",
    "recover": "scheduler",
    "ingest-morning": "ingest_writer",
    "ingest-evening": "ingest_writer",
    "newsletter-poll": "ingest_writer",
    "report": "agent_reader",
    "missing-report-check": "agent_reader",
    "memory-consolidate": "agent_reader",
    "buy-candidates": "agent_reader",
    "sync-portfolio": "broker_sync",
    "cash-check": "broker_sync",
    "judge-weekly": "evaluator",
    "calibrate-monthly": "evaluator",
    "cost-report": "evaluator",
}
# roles whose jobs use the watchlist: it is resolved (config + holdings + owner changes) at start
WATCHLIST_ROLES = {"ingest_writer", "agent_reader"}
# jobs that embed: in live runs they start Ollama for their duration if it isn't running
OLLAMA_JOBS = {"ingest-morning", "ingest-evening", "newsletter-poll", "report", "buy-candidates"}


@dataclass
class Runtime:
    """Everything a handler needs; tests swap in fakes."""

    cfg: object
    target: str
    clock: Clock
    dsn: Callable[[str], str]  # role -> DSN
    outbox_factory: Callable[[], object] | None = None
    extra: dict = field(default_factory=dict)

    def outbox(self):
        if "outbox" not in self.extra:
            from agent.outbox import discord_outbox

            factory = self.outbox_factory or (lambda: discord_outbox(self.cfg))
            self.extra["outbox"] = factory()
        return self.extra["outbox"]


def spec_for(name: str) -> JobSpec | None:
    return next((s for s in JOBS if s.name == name), None)


def due_today(name: str, now: dt.datetime) -> list[JobSpec]:
    return [s for s in JOBS if s.name == name and s.runs_on(now.date())]


# --------------------------------------------------------------------------------- handlers


def _ingest_sources(rt: Runtime, ctx: JobContext, sources: tuple[str, ...], stats) -> list[str]:
    """Fetch each source into raw.documents; returns the failures ("name: error")."""
    from agent.inbox.sources import ingest
    from agent.inbox.sources.registry import build

    failed = []
    for name in sources:
        try:
            src = build(name, rt.cfg, rt.clock)
        except Exception as e:
            failed.append(f"{name}: {type(e).__name__}")
            continue
        res = ingest(src, JobContext(ctx.conn, rt.clock, ctx.mode), stats)
        if res.status == "failed":
            failed.append(f"{name}: {res.error}")
    return failed


def _index(rt: Runtime, ctx: JobContext) -> None:
    """Index new raw documents (embeddings, tickers), cluster, recompute signals."""
    from agent.inbox.cluster import cluster_documents
    from agent.inbox.embed import Embedder
    from agent.inbox.index import index_documents
    from agent.inbox.signals import compute_all
    from agent.inbox.tagging import LLMResolver, SubjectJudge, Universe
    from agent.llm import AnthropicLLM

    uni = Universe.from_db(ctx.conn, prior=rt.cfg.universe.tickers)
    resolver = LLMResolver(AnthropicLLM(), ctx.conn, rt.clock)
    judge = SubjectJudge(AnthropicLLM(), ctx.conn, rt.clock)
    index_documents(ctx.conn, Embedder(), uni, resolver, limit=2000, judge=judge)
    cluster_documents(ctx.conn)
    now = rt.clock.now()
    compute_all(ctx.conn, signal_tickers(ctx.conn, rt.cfg, now), now)
    ctx.conn.commit()


def signal_tickers(conn, cfg, as_of: dt.datetime) -> list[str]:
    """Every ticker the candidate screen ranks: config tickers plus the discovery universe.
    Signals for the config tickers alone (until 2026-12-15) left discovery names scoring on
    beta and volatility only, so the one watchlist stock that passed (AAPL) led every run."""
    from agent.inbox.discovery import expand

    return expand(conn, cfg.universe.tickers, as_of, cfg.universe.discovery_top_n)


def _pipeline(rt: Runtime, ctx: JobContext, sources: tuple[str, ...]) -> str | None:
    from agent.inbox.sources import IngestStats

    failed = _ingest_sources(rt, ctx, sources, IngestStats())
    _index(rt, ctx)
    if failed:
        raise RuntimeError("sources failed: " + "; ".join(failed))
    return None


def _newsletter_poll(rt: Runtime, ctx: JobContext) -> str | None:
    """Check Gmail every POLL_MINUTES from 8:10 until the anchor newsletter is indexed, up to a
    minute before the report stops waiting at 8:40 (a single 8:10 pass missed a newsletter that
    landed at 8:10). Indexing runs only when new mail came in (signals are stamped per run), and
    once at the end if none did. Run late (recovery), it is a single pass. Only the last pass's
    failures fail the job; earlier ones are in job_runs as source:gmail."""
    from agent.clock import at_et
    from agent.generate.report_job import POLL_MINUTES, WAIT_UNTIL, anchor_arrived
    from agent.inbox.sources import IngestStats

    day = rt.clock.today()
    deadline = at_et(day, *WAIT_UNTIL) - dt.timedelta(minutes=1)
    indexed = False
    while True:
        stats = IngestStats()
        failed = _ingest_sources(rt, ctx, NEWSLETTER_SOURCES, stats)
        last = rt.clock.now() >= deadline
        if stats.stored or (last and not indexed):
            _index(rt, ctx)
            indexed = True
        if last or anchor_arrived(ctx.conn, day, rt.clock.now()):
            if failed:
                raise RuntimeError("sources failed: " + "; ".join(failed))
            return None
        rt.clock.sleep(min(POLL_MINUTES * 60, (deadline - rt.clock.now()).total_seconds()))


def _maintenance(rt: Runtime, ctx: JobContext) -> None:
    from agent import backup

    slots.generate_slots(ctx.conn, rt.clock.today())
    ctx.conn.commit()
    backup.nightly(rt.dsn("backup"), rt.cfg.backup_dir("local"), rt.clock)


def _offsite(rt: Runtime, ctx: JobContext) -> None:
    from agent import backup
    from agent.secrets import get_secret

    backup.offsite(
        rt.cfg.backup_dir("local"), rt.cfg.backup_dir("offsite"), get_secret("backup-key")
    )


def _layer2(rt: Runtime):
    """Layer 2 scorer with its own budget-guarded client (not essential: it stops at the cap,
    the report doesn't)."""
    from agent.evals.verifier_l2 import verify_l2
    from agent.llm import AnthropicLLM, LLMClient

    client = LLMClient(AnthropicLLM(), "verifier-l2", False, rt.cfg.llm.monthly_budget_usd)
    return lambda report, packet: verify_l2(client, report, packet)


def _reranker(rt: Runtime):
    """Haiku re-ranking for report excerpts (non-essential: at the budget cap it stops and the
    hybrid order is used)."""
    from agent.inbox.rerank import rerank
    from agent.llm import AnthropicLLM, LLMClient

    client = LLMClient(AnthropicLLM(), "rerank", False, rt.cfg.llm.monthly_budget_usd)
    return lambda query, hits, k: rerank(client, query, hits, k)


def _report(rt: Runtime, ctx: JobContext) -> None:
    from agent.generate.report_job import ReportDeps, run_report
    from agent.inbox.embed import Embedder
    from agent.llm import AnthropicLLM, LLMClient

    llm = LLMClient(AnthropicLLM(), "report", False, rt.cfg.llm.monthly_budget_usd)
    deps = ReportDeps(
        rt.cfg,
        Embedder(),
        llm,
        rt.outbox(),
        scores_dsn=rt.dsn("evaluator"),
        l2=_layer2(rt),
        reranker=_reranker(rt),
    )
    ctx.extra["run_id"] = run_report(ctx, deps)


def _missing_report(rt: Runtime, ctx: JobContext) -> None:
    from agent.schedule.diagnose import system_probes

    probes = rt.extra.get("probes") or system_probes()
    alert = checks.missing_report_alert(ctx.conn, rt.clock.now(), probes)
    if alert:
        rt.outbox().post("log", alert)


def _recover(rt: Runtime, ctx: JobContext) -> None:
    from agent.schedule import recover

    def ready() -> bool:
        with psycopg.connect(rt.dsn("scheduler"), connect_timeout=5) as c:
            return c.execute("SELECT 1").fetchone() is not None

    if not recover.wait_ready(ready, rt.clock, dt.timedelta(minutes=10)):
        raise RuntimeError("database not reachable after 10 minutes")
    with (
        psycopg.connect(rt.dsn("agent_reader")) as reader,
        psycopg.connect(rt.dsn("evaluator")) as evaluator,
    ):
        out = recover.recover(
            ctx.conn,
            rt.clock,
            lambda job: dispatch(job, rt, force=True, mark=False),
            lambda text: rt.outbox().post("daily_report", text),
            reader,
            evaluator,
        )
    ctx.extra["recover"] = out


def _sync_portfolio(rt: Runtime, ctx: JobContext) -> None:
    from agent.portfolio.snaptrade import SnapTradeAPI, sync

    api = rt.extra.get("broker_api") or SnapTradeAPI.from_secrets()
    stats = sync(
        ctx.conn, api, rt.cfg.broker.taxable_account_name, rt.cfg.broker.taxable_alias, rt.clock
    )
    ctx.extra["sync"] = stats
    from agent.portfolio.reconcile import after_sync

    for question in after_sync(ctx.conn, rt.clock.now()):
        _post_chat(rt, ctx, question)


def _post_chat(rt: Runtime, ctx: JobContext, text: str) -> None:
    """Post to #chat AND record it in agent.messages: the chat model reads its history from
    there, so an unrecorded question looked like no question at all when the owner replied."""
    discord_id = rt.outbox().post("chat", text)
    ctx.conn.execute(
        "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
        " VALUES (%s, %s, 'agent', %s, %s)",
        (str(discord_id), rt.cfg.active_channels.chat, text, rt.clock.now()),
    )
    ctx.conn.commit()


def _cash_check(rt: Runtime, ctx: JobContext) -> None:
    from agent.portfolio import CASH_TICKER, contributions
    from agent.portfolio.checks import sizing

    alias = rt.cfg.broker.taxable_alias
    period = contributions.cash_check(ctx.conn, alias, rt.clock.now())
    if period is None:
        return
    row = ctx.conn.execute(
        "SELECT market_value FROM core.broker_positions WHERE account_alias = %s AND ticker = %s"
        " ORDER BY as_of DESC LIMIT 1",
        (alias, CASH_TICKER),
    ).fetchone()
    names = sizing(float(row[0]) if row else period["amount"], rt.cfg.policy).max_names
    with psycopg.connect(rt.dsn("agent_reader")) as reader:
        lines = contributions.recheck(reader, period["expected_date"], rt.clock.now())
    rt.outbox().post("daily_report", contributions.cash_arrived_message(period, lines, names))


def _buy_candidates(
    rt: Runtime, ctx: JobContext, on_demand: bool = False, focus: str | None = None
) -> None:
    from agent.generate.ledger import ON_DEMAND_BUY_JOB
    from agent.generate.report_job import ReportDeps, run_report
    from agent.inbox.embed import Embedder
    from agent.llm import AnthropicLLM, LLMClient

    job = ON_DEMAND_BUY_JOB if on_demand else "buy-candidates"
    llm = LLMClient(AnthropicLLM(), job, False, rt.cfg.llm.monthly_budget_usd)
    deps = ReportDeps(
        rt.cfg,
        rt.extra.get("embedder") or Embedder(),
        llm,
        rt.outbox(),
        scores_dsn=rt.dsn("evaluator"),
        l2=_layer2(rt),
        reranker=_reranker(rt),
    )
    if on_demand:  # tracked but not scored; posted in #chat where the owner asked
        ctx.extra["run_id"] = run_report(
            ctx,
            deps,
            kind="buy-candidates",
            job_name=ON_DEMAND_BUY_JOB,
            channel="chat",
            focus=focus,
        )
    else:
        ctx.extra["run_id"] = run_report(ctx, deps, kind="buy-candidates")


ON_DEMAND_PER_DAY = 2  # completed runs; owner decision 2026-12-06
ON_DEMAND_DEFAULT_S = 180.0


def on_demand_estimate(conn: psycopg.Connection) -> float:
    """Median duration of recent buy-candidates runs (scheduled or on demand), for the chat's
    "working on it" message."""
    row = conn.execute(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM"
        " finished_at - started_at)) FROM (SELECT started_at, finished_at FROM agent.job_runs"
        " WHERE job_name IN ('buy-candidates', 'buy-candidates-chat') AND status = 'success'"
        " ORDER BY job_run_id DESC LIMIT 10) recent"
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else ON_DEMAND_DEFAULT_S


TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def focus_coverage(conn: psycopg.Connection, ticker: str, as_of) -> str | None:
    """Why a single-stock run can't cover ``ticker`` (None when it can): checked before the
    run, so a ticker with no data costs neither a model call nor one of the day's runs."""
    from agent.generate.screen import MIN_DAYS
    from agent.inbox.sectors import NON_OPERATING_SIC

    if not TICKER_RE.match(ticker):
        return f"{ticker!r} is not a ticker"
    prof = conn.execute(
        "SELECT sic FROM core.company_profile WHERE ticker = %s", (ticker,)
    ).fetchone()
    if prof is None:
        return (
            f"{ticker} has no company profile in the database (it is outside the universe "
            "the agent ingests), so the screen can't score it"
        )
    if prof[0] in NON_OPERATING_SIC:
        return f"{ticker} is a fund, ETF or trust, never a pick under the policy"
    n = conn.execute(
        "SELECT count(*) FROM core.prices_daily WHERE ticker = %s AND available_at <= %s"
        " AND date >= %s",
        (ticker, as_of, (as_of - dt.timedelta(days=400)).date()),
    ).fetchone()[0]
    if n < MIN_DAYS:
        return (
            f"{ticker} has {n} days of price history in the database; the screen needs "
            f"{MIN_DAYS} for volatility, so it can't be scored"
        )
    return None


def on_demand_buy_candidates(
    rt: Runtime,
    handler: Callable[[JobContext], object] | None = None,
    check_only: bool = False,
    ticker: str | None = None,
) -> dict:
    """The owner's "buy candidates now" from chat: at most ON_DEMAND_PER_DAY completed runs a
    day (ET), one at a time; a run that failed or was killed doesn't count (owner 2026-12-18).
    Returns a summary for the chat model; the report itself is posted in #chat with a thread.
    ``handler``: tests swap in a fake run. ``ticker``: run one stock through
    the analysis (owner request 2026-12-16): it is screened and ranked with the whole
    universe, and is the run's only candidate."""
    from agent.clock import at_et
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    with psycopg.connect(rt.dsn("agent_reader")) as conn:
        used = conn.execute(
            "SELECT count(*) FROM agent.job_runs WHERE job_name = %s AND status = 'success'"
            " AND started_at >= %s",
            (ON_DEMAND_BUY_JOB, at_et(rt.clock.today(), 0)),
        ).fetchone()[0]
        if check_only:  # the chat asks how many are left, without running one
            return {
                "status": "not run (check only)",
                "limit_per_day": ON_DEMAND_PER_DAY,
                "used_today": used,
                "runs_left_today": max(ON_DEMAND_PER_DAY - used, 0),
                "resets": "midnight ET",
            }
        if used >= ON_DEMAND_PER_DAY:
            return {
                "status": "daily limit reached",
                "limit_per_day": ON_DEMAND_PER_DAY,
                "used_today": used,
                "next": "the limit resets at midnight ET; the scheduled run is the evening "
                "before each contribution date",
            }
        focus = (ticker or "").strip().upper().lstrip("$") or None
        if focus:
            gap = focus_coverage(conn, focus, rt.clock.now())
            if gap:
                return {
                    "status": "not run (nothing used from today's limit)",
                    "ticker": focus,
                    "reason": gap,
                    "runs_left_today": max(ON_DEMAND_PER_DAY - used, 0),
                }
        conn.commit()
        from agent.watchlist import with_watchlist

        rt = replace(rt, cfg=with_watchlist(rt.cfg, conn))
        ctx = JobContext(conn, rt.clock, "live")
        fn = handler or (lambda c: _buy_candidates(rt, c, on_demand=True, focus=focus))
        result = run_job(ON_DEMAND_BUY_JOB, ctx, {ON_DEMAND_BUY_JOB: fn})
        if result.status == "skipped":
            return {"status": "a run is already in progress; wait for it to post"}
        if result.status != "success":
            return {
                "status": "failed, nothing posted (nothing used from today's limit)",
                "error": result.error,
                "runs_left_today": ON_DEMAND_PER_DAY - used,
            }
        run_id = ctx.extra.get("run_id")
        picks = conn.execute(
            "SELECT ticker, kind, confidence FROM agent.recommendations WHERE run_id = %s"
            " AND kind IN ('pick', 'watch') ORDER BY kind, rec_id",
            (run_id,),
        ).fetchall()
        row = conn.execute(
            "SELECT report_text FROM agent.runs WHERE run_id = %s", (run_id,)
        ).fetchone()
        conn.rollback()
    # The posted analysis itself, so the chat answers from it: with only tickers it told the
    # owner it hadn't read the rationale, then called the report the full rationale (owner
    # report 2026-12-12).
    from agent.generate.report_job import thread_title

    return {
        "status": "posted in #chat; the thread for questions opens on your summary reply",
        "run_id": run_id,
        "thread_name": thread_title(
            "buy-candidates", ON_DEMAND_BUY_JOB, rt.clock.today(), run_id, False, focus
        )
        if run_id
        else None,
        "items": [{"ticker": t, "kind": k, "confidence": c} for t, k, c in picks],
        "report": row[0] if row else None,
        "about_report": "the full analysis exactly as posted: every pick's thesis, why now, "
        "management, evidence, bear case and portfolio fit, and why each runner-up wasn't picked",
        "runs_left_today": ON_DEMAND_PER_DAY - used - 1,
        "note": "on-demand picks are tracked but not counted in the scoreboard",
        **(
            {
                "ticker": focus,
                "about_focus": "a single-stock run: the stock's screen result, "
                "its rank among today's screened names, then the full deep-dive and a verdict",
            }
            if focus
            else {}
        ),
    }


class OnDemandBuyCandidates:
    """The bot's buy-candidates runner: callable, plus ``estimate()`` in seconds."""

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt

    def estimate(self) -> float:
        try:
            with psycopg.connect(self.rt.dsn("agent_reader"), connect_timeout=5) as conn:
                return on_demand_estimate(conn)
        except psycopg.Error:
            return ON_DEMAND_DEFAULT_S

    def __call__(self, check_only: bool = False, ticker: str | None = None) -> dict:
        return on_demand_buy_candidates(self.rt, check_only=check_only, ticker=ticker)


def _shadow_scores(rt: Runtime, ctx: JobContext) -> list[str]:
    """Screen scoring v2 in shadow: score the reports not scored yet; returns the scoreboard
    lines. Best effort: a failure goes to #log and never stops the job it runs in."""
    from agent.evals import shadow_scores

    now = rt.clock.now()
    try:
        done = shadow_scores.record_missing(ctx.conn, rt.cfg, now)
        if done["mismatch"]:
            rt.outbox().post(
                "log",
                f"Shadow scoring skipped {done['mismatch']} report(s): the rebuilt scores "
                "don't match the stored ones.",
            )
        return shadow_scores.render(ctx.conn, now)
    except Exception as e:
        ctx.conn.rollback()
        rt.outbox().post("log", f"Shadow scoring failed: {type(e).__name__}: {str(e)[:150]}")
        return []


def _judge_weekly(rt: Runtime, ctx: JobContext) -> None:
    """P7.2-P7.4: judge -> replay (Batch API) -> #proposals (owner ✅ approves in the bot)."""
    from agent.evals import gate, judge, replay
    from agent.evals.outcomes import measure_all
    from agent.llm import AnthropicLLM, LLMClient, load_prompt

    measure_all(ctx.conn, rt.clock.now())  # outcome summaries the judge reads
    _shadow_scores(rt, ctx)
    llm = LLMClient(AnthropicLLM(), "judge-weekly", False, rt.cfg.llm.monthly_budget_usd)
    pid, prop, note = judge.run_judge(ctx.conn, llm, rt.clock.now())
    ctx.extra["judge"] = note
    if pid is None:
        return
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    (tmp / "generator.md").write_text(prop.new_text, encoding="utf-8")
    verdict = replay.replay(
        ctx.conn,
        load_prompt("generator"),
        load_prompt("generator", tmp),
        prop.target.split()[0].lower(),
        replay.batched(llm, rt.clock),
    )
    gate.record_verdict(ctx.conn, pid, verdict, rt.clock.now())
    diagnosis = ctx.conn.execute(
        "SELECT diagnosis FROM agent.change_proposals WHERE proposal_id = %s", (pid,)
    ).fetchone()[0]
    channels = getattr(rt.outbox(), "channels", None)
    gate.post_proposal(
        rt.outbox(),
        rt.dsn("agent_reader"),
        channels.proposals if channels else "proposals",
        pid,
        diagnosis,
        prop.diff,
        verdict,
        rt.clock.now(),
    )
    ctx.extra["usage"] = {"tokens": llm.usage["tokens"], "cost_usd": llm.usage["cost_usd"]}


def _calibrate_monthly(rt: Runtime, ctx: JobContext) -> None:
    """P7.5: outcomes, then last month's scoreboard and verifier calibration (no LLM)."""
    from agent.clock import at_et
    from agent.evals import scoreboard as sb
    from agent.evals.outcomes import measure_all

    now = rt.clock.now()
    measure_all(ctx.conn, now)
    first = now.date().replace(day=1)
    prev = (first - dt.timedelta(days=1)).replace(day=1)
    start, end = at_et(prev, 0), at_et(first, 0)
    cal_ = sb.calibration(ctx.conn, start, end)
    # posts of last month mostly reach the 1-month checkpoint during this month: report the
    # month before that at 1m, so every arm has resolved outcomes
    prev2 = (prev - dt.timedelta(days=1)).replace(day=1)
    arms, spy = sb.scoreboard(
        ctx.conn, rt.cfg.broker.taxable_alias, at_et(prev2, 0), at_et(prev, 0), now, "1m"
    )
    slots = (f"{prev:%Y-%m}", sb.pick_slot_stats(ctx.conn, start, end))
    rt.outbox().post(
        "daily_report",
        sb.render(
            f"{prev2:%Y-%m}", cal_, arms, spy, "1m", slots=slots, shadow=_shadow_scores(rt, ctx)
        ),
    )


def _cost_report(rt: Runtime, ctx: JobContext) -> str:
    """Budget alerts (each threshold once a month) every day; the weekly summary on Sundays.
    Both go to #log and by e-mail. Returns the alert watermark for next time."""
    from agent import costs

    now = rt.clock.now()
    budget = rt.cfg.llm.monthly_budget_usd
    last = ctx.conn.execute(
        "SELECT watermark FROM agent.job_runs WHERE job_name = 'cost-report'"
        " AND status = 'success' ORDER BY job_run_id DESC LIMIT 1"
    ).fetchone()
    alerted = costs.parse_alerted(last[0] if last else None, now)
    mtd = costs.month_to_date(ctx.conn, now)
    messages = []
    for t in costs.crossed(mtd, budget, alerted):
        messages.append(("LLM budget alert", costs.alert_text(mtd, budget, t)))
        alerted.add(t)
    if now.weekday() == 6:  # Sunday: the weekly summary
        s = costs.summary(ctx.conn, now - dt.timedelta(days=7), now, budget)
        messages.append(("Weekly LLM cost report", costs.render(s)))
    for subject, text in messages:
        rt.outbox().post("log", text)
        notify = rt.extra.get("notify")
        if notify is None:
            from agent.notify import send_email as notify
        try:
            notify(subject, text.replace("**", ""))
        except Exception as e:
            rt.outbox().post("log", f"(cost e-mail not sent: {str(e)[:150]})")
    return costs.watermark(now, alerted)


HANDLERS: dict[str, Callable[[Runtime, JobContext], object]] = {
    "cost-report": _cost_report,
    "calibrate-monthly": _calibrate_monthly,
    "judge-weekly": _judge_weekly,
    "cash-check": _cash_check,
    "buy-candidates": _buy_candidates,
    "sync-portfolio": _sync_portfolio,
    "maintenance": _maintenance,
    "backup-offsite": _offsite,
    "ingest-morning": lambda rt, ctx: _pipeline(rt, ctx, MORNING_SOURCES),
    "ingest-evening": lambda rt, ctx: _pipeline(rt, ctx, EVENING_SOURCES),
    "newsletter-poll": _newsletter_poll,
    "report": _report,
    "missing-report-check": _missing_report,
    "recover": _recover,
}


# --------------------------------------------------------------------------------- dispatch


def _ollama_for(name: str, rt: Runtime):
    """Live embedding jobs: Ollama for the job's duration if it isn't already running."""
    if name not in OLLAMA_JOBS or rt.target != "live":
        return nullcontext()
    from agent.inbox.ollama_server import ensure_ollama

    return (rt.extra.get("ensure_ollama") or ensure_ollama)(rt.clock)


def dispatch(name: str, rt: Runtime, force: bool = False, mark: bool = True) -> str:
    """Run job ``name`` now. Returns the job status ('success', 'failed', 'skipped', or
    'not-due' when its day rule says it doesn't run today)."""
    import agent.jobs.stubs  # noqa: F401 - stubs for jobs of later phases

    if name != "recover" and spec_for(name) is None:
        raise KeyError(f"unknown job {name!r}")
    now = rt.clock.now()
    todays = due_today(name, now)
    if name != "recover" and not force and not todays:
        return "not-due"
    role = LOG_ROLE.get(name, "agent_reader")
    with _ollama_for(name, rt), psycopg.connect(rt.dsn(role)) as conn:
        if role in WATCHLIST_ROLES:
            from agent.watchlist import with_watchlist

            rt = replace(rt, cfg=with_watchlist(rt.cfg, conn))
        ctx = JobContext(conn, rt.clock, "live")
        handler = HANDLERS.get(name)
        fn = (lambda c: handler(rt, c)) if handler else REGISTRY[name]
        result = run_job(name, ctx, {name: fn})
    if mark and todays:
        with psycopg.connect(rt.dsn("scheduler")) as sc:
            for spec in todays:
                due = spec.due_at(now.date())
                if due is not None and due <= now:
                    status = "done" if result.status == "success" else "missed"
                    slots.mark(sc, name, due, status, rt.clock.now())
            sc.commit()
    return result.status


def live_runtime() -> Runtime:
    from agent.config import load_config

    cfg = load_config()
    target = "live"  # the live database; Discord posts follow cfg.environment (test channels)
    return Runtime(cfg, target, SystemClock(), lambda role: db.role_dsn(role, target, cfg))
