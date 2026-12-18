"""Command-line entry point: ``agent <command> ...``.

Subcommands are registered as the build progresses (migrate, run, sim, verify, ...).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from agent import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent", description="Always-On Investment Agent")
    parser.add_argument("--version", action="version", version=f"agent {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    secrets = sub.add_parser("secrets", help="manage secrets in Windows Credential Manager")
    secrets_sub = secrets.add_subparsers(dest="secrets_command", metavar="<action>", required=True)
    secrets_sub.add_parser("status", help="show which secrets are stored (never their values)")
    set_p = secrets_sub.add_parser("set", help="store a secret (prompts with hidden input)")
    set_p.add_argument("name", help="secret name, e.g. pg-owner, anthropic, fred")

    mig = sub.add_parser("migrate", help="apply pending SQL migrations")
    mig.add_argument("--target", choices=["test", "live"], default="test")
    mig.add_argument("--create", action="store_true", help="create the database if missing")

    sub.add_parser("setup", help="idempotent machine setup (folders, config, DBs, roles, model)")

    ing = sub.add_parser("ingest", help="fetch one source now (live clock)")
    ing.add_argument("source")
    ing.add_argument("--target", choices=["test", "live"], default="test")
    ing.add_argument("--from", dest="start", type=_date)
    ing.add_argument("--to", dest="end", type=_date)

    idx = sub.add_parser("index", help="chunk, tag and embed documents that have no chunks")
    idx.add_argument("--target", choices=["test", "live"], default="test")
    idx.add_argument("--limit", type=int, default=500)
    idx.add_argument("--no-llm", action="store_true", help="rules-only tagging (no Haiku calls)")
    idx.add_argument("--retag", action="store_true", help="re-tag all indexed documents")

    bf = sub.add_parser(
        "backfill", help="load a historical window, replay the pipeline (sim clock)"
    )
    bf.add_argument("--from", dest="start", required=True, type=_date)
    bf.add_argument("--to", dest="end", required=True, type=_date)
    bf.add_argument("--target", choices=["test", "live"], default="test")
    bf.add_argument(
        "--sources",
        default=",".join(["sec-tickers", "fred", "tiingo-prices", "finnhub", "roic", "edgar"]),
    )
    bf.add_argument("--no-llm", action="store_true")

    gp = sub.add_parser("gaps", help="gap check against the trading calendar")
    gp.add_argument("--from", dest="start", required=True, type=_date)
    gp.add_argument("--to", dest="end", required=True, type=_date)
    gp.add_argument("--target", choices=["test", "live"], default="test")

    ev = sub.add_parser("eval", help="golden sets and metrics")
    ev.add_argument(
        "what",
        choices=[
            "golden-export",
            "retrieval",
            "tagging",
            "injection",
            "conversation",
            "judge",
            "replay",
            "gate-e2e",
            "h14",
        ],
    )
    ev.add_argument("--only", help="conversation: run scenarios whose name contains this")
    ev.add_argument("--db", help="replay: database with stored runs (default: live)")
    ev.add_argument("--current-ref", help="replay: git ref of the current generator prompt")
    ev.add_argument("--candidate", type=Path, help="replay: proposed generator prompt file")
    ev.add_argument("--dimension", default="numbers", help="replay: target dimension")
    ev.add_argument("--n", type=int, default=30, help="replay: stored runs to replay")
    ev.add_argument("--rebaseline", action="store_true", help="replay: regenerate the baseline")
    ev.add_argument("--step", choices=["post", "l2", "score"], help="h14: which step to run")
    ev.add_argument("--target", choices=["test", "live"], default="live")

    bk = sub.add_parser("backup", help="nightly dump, offsite copy, restore drill (P5.4)")
    bk.add_argument("what", choices=["nightly", "offsite", "restore-drill"])
    bk.add_argument("--target", choices=["live", "test"], default="live")
    bk.add_argument("--file", help="restore-drill: dump to restore (default: newest offsite)")

    co = sub.add_parser("cost", help="LLM spend from the ledger (any time)")
    co.add_argument("--days", type=int, default=7, help="window length (default 7)")
    co.add_argument("--send", action="store_true", help="also post to #log and e-mail it")

    pg = sub.add_parser("ping", help="post a timestamped line to #log (wake test, P5.8)")
    pg.add_argument("--note", default="ping", help="short label, e.g. wake-test")

    gl = sub.add_parser("golive", help="Phase 8: pre-publication scan and paper-trading status")
    gl.add_argument("what", choices=["scan", "status"])

    rn = sub.add_parser("run", help="run a scheduled job now (what each scheduled task runs)")
    rn.add_argument("job", help="job name from the schedule, or 'recover'")
    rn.add_argument("--force", action="store_true", help="run even if not due today")

    pf = sub.add_parser("portfolio", help="broker sync and Fidelity CSV import (taxable only)")
    pf.add_argument("what", choices=["import-csv", "reconcile", "adoption", "scan"])
    pf.add_argument("--target", choices=["live", "test"], default="live")

    tk = sub.add_parser("tasks", help="Task Scheduler definitions (P5.5; no registration)")
    tk.add_argument("what", choices=["list", "export"])
    tk.add_argument("--out", type=Path, help="export: folder for the XML files")

    bot = sub.add_parser("bot", help="run the Discord gateway bot (owner-only)")
    bot.add_argument("--once", action="store_true", help="connect, catch up, report, exit")

    auth = sub.add_parser("auth", help="one-time OAuth consent flows")
    auth.add_argument("service", choices=["gmail"])

    con = sub.add_parser("contract", help="live contract test: one real call, schema checked")
    con.add_argument("source", help="source name, or 'all'")

    ver = sub.add_parser("verify", help="run a phase exit suite")
    ver_sub = ver.add_subparsers(dest="verify_command", metavar="<what>", required=True)
    ver_phase = ver_sub.add_parser("phase", help="phase exit checks (BUILD_PLAN Part D)")
    ver_phase.add_argument("phase", type=int)
    ver_phase.add_argument("--no-progress", action="store_true", help="don't append to PROGRESS.md")

    sim = sub.add_parser("sim", help="simulations against the test database")
    sim_sub = sim.add_subparsers(dest="sim_command", metavar="<action>", required=True)
    sim_run = sim_sub.add_parser("run", help="drive the job schedule with a simulated clock")
    sim_run.add_argument("--from", dest="start", required=True, type=_date)
    sim_run.add_argument("--to", dest="end", required=True, type=_date)
    sim_run.add_argument("--scenario", default="baseline")
    sim_rep = sim_sub.add_parser("report", help="simulated reporting run (live LLM, test channel)")
    sim_rep.add_argument("--from", dest="start", required=True, type=_date)
    sim_rep.add_argument("--to", dest="end", required=True, type=_date)
    sim_rep.add_argument("--db", required=True, help="a *_test database with backfilled data")
    sim_rep.add_argument("--no-post", action="store_true", help="use FakeDiscord")
    sim_rep.add_argument("--max-cost", type=float, default=5.0, help="USD cap for this run")
    return parser


def _date(text: str):
    import datetime as dt

    return dt.date.fromisoformat(text)


def _cmd_setup(args: argparse.Namespace) -> int:
    from agent.config import ConfigError
    from agent.secrets import MissingSecret
    from agent.setup import SetupIncomplete, run_setup

    try:
        report = run_setup()
    except (SetupIncomplete, ConfigError, MissingSecret) as e:
        print(f"setup needs attention: {e}")
        return 1
    if report.changes:
        print("setup made changes:")
        for change in report.changes:
            print(f"  - {change}")
    else:
        print("setup: no changes (everything already in place)")
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.inbox.sources import IngestStats, ingest
    from agent.inbox.sources.registry import build
    from agent.jobs import JobContext

    cfg = load_config()
    clock = SystemClock()
    source = build(args.source, cfg, clock, args.start, args.end)
    stats = IngestStats()
    with psycopg.connect(db.owner_dsn(args.target, cfg)) as conn:
        result = ingest(source, JobContext(conn, clock, "live"), stats)
    print(
        f"{args.source}: {result.status} fetched={stats.fetched} stored={stats.stored} "
        f"duplicates={stats.duplicates}" + (f" error={result.error}" if result.error else "")
    )
    skipped = getattr(source, "skipped", None)
    if skipped:
        print(f"  skipped (unknown to source): {len(skipped)}")
    return 0 if result.status == "success" else 1


def _cmd_index(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.inbox.embed import Embedder
    from agent.inbox.index import IndexStats, run_index
    from agent.inbox.tagging import LLMResolver, Universe
    from agent.jobs import JobContext
    from agent.llm import AnthropicLLM

    cfg = load_config()
    clock = SystemClock()
    stats = IndexStats()
    with psycopg.connect(db.owner_dsn(args.target, cfg)) as conn:
        uni = Universe.from_db(conn, prior=cfg.universe.tickers)
        resolver = (
            None
            if args.no_llm
            else LLMResolver(AnthropicLLM(), conn, clock, max_calls=2000 if args.retag else 200)
        )
        from agent.inbox.tagging import SubjectJudge

        judge = (
            None
            if args.no_llm
            else SubjectJudge(AnthropicLLM(), conn, clock, max_calls=5000 if args.retag else 500)
        )
        if args.retag:
            from agent.inbox.index import retag_documents

            retag_documents(conn, uni, resolver, stats, judge)
            cost = f" llm_calls={resolver.calls} cost=${resolver.cost_usd:.4f}" if resolver else ""
            sub = f" subject_calls={judge.calls} ${judge.cost_usd:.4f}" if judge else ""
            print(f"retag: documents={stats.documents} tags={stats.tagged}{cost}{sub}")
            return 0
        result = run_index(
            JobContext(conn, clock, "live"), Embedder(), uni, resolver, args.limit, stats, judge
        )
    cost = f" llm_calls={resolver.calls} cost=${resolver.cost_usd:.4f}" if resolver else ""
    print(
        f"index: {result.status} documents={stats.documents} chunks={stats.chunks} "
        f"tags={stats.tagged}{cost}" + (f" error={result.error}" if result.error else "")
    )
    return 0 if result.status == "success" else 1


def _cmd_backfill(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db, migrate
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.inbox.embed import Embedder
    from agent.inbox.sources.registry import build
    from agent.inbox.tagging import LLMResolver, Universe
    from agent.llm import AnthropicLLM
    from agent.sim.backfill import backfill

    cfg = load_config()
    dsn = db.owner_dsn(args.target, cfg)
    db.ensure_database(dsn)
    with psycopg.connect(dsn) as conn:
        migrate.migrate(conn)
        sources = {
            n: build(n, cfg, SystemClock(), args.start, args.end)
            for n in args.sources.split(",")
            if n
        }
        resolver = None if args.no_llm else LLMResolver(AnthropicLLM(), conn, SystemClock())
        report = backfill(
            conn,
            sources,
            args.start,
            args.end,
            cfg.universe.tickers,
            Embedder(),
            lambda c: Universe.from_db(c, prior=cfg.universe.tickers),
            resolver,
        )
    for name, stats in report.ingested.items():
        print(
            f"  {name:<14} {report.statuses[name]:<10} fetched={stats.fetched} "
            f"stored={stats.stored} duplicates={stats.duplicates}"
        )
    print(
        f"  index: documents={report.index.documents} chunks={report.index.chunks} "
        f"tags={report.index.tagged}; signal days={report.signal_days}"
    )
    if resolver:
        print(f"  llm: calls={resolver.calls} cost=${resolver.cost_usd:.4f}")
    bad = [n for n, s in report.statuses.items() if not s.startswith("success")]
    for f in report.replay_failures:
        print(f"  replay failure: {f}")
    return 1 if bad or report.replay_failures else 0


def _cmd_gaps(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db
    from agent.config import load_config
    from agent.inbox import gaps

    cfg = load_config()
    with psycopg.connect(db.owner_dsn(args.target, cfg)) as conn:
        pg = gaps.price_gaps(conn, cfg.universe.tickers, args.start, args.end)
        fg = gaps.fred_gaps(conn, args.start, args.end)
        missing_avail = gaps.rows_without_available_at(conn)
    for name, days in {**pg, **fg}.items():
        print(f"  GAP {name}: {len(days)} days, e.g. {', '.join(map(str, days[:5]))}")
    print(
        f"gaps: prices {len(pg)} tickers, fred {len(fg)} series; rows without available_at: "
        f"{missing_avail}"
    )
    return 1 if pg or fg or missing_avail else 0


def _prompt_at(ref: str | None, path: Path | None = None):
    """Generator prompt from a git ref (``git show ref:prompts/generator.md``) or a file."""
    import subprocess
    import tempfile

    from agent.llm import load_prompt

    if path is not None:
        return load_prompt(path.stem, path.parent)
    if not ref:
        return load_prompt("generator")
    text = subprocess.run(  # noqa: S603 - fixed argument list, no shell
        ["git", "show", f"{ref}:prompts/generator.md"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    ).stdout
    d = Path(tempfile.mkdtemp())
    (d / "generator.md").write_text(text, encoding="utf-8")
    return load_prompt("generator", d)


def _replay_cmd(args: argparse.Namespace) -> int:
    import json

    import psycopg
    from psycopg.conninfo import make_conninfo

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.evals import replay
    from agent.llm import AnthropicLLM, LLMClient

    cfg = load_config()
    dsn = (
        make_conninfo(db.owner_dsn("test", cfg), dbname=args.db)
        if args.db
        else db.role_dsn("evaluator", "live", cfg)
    )
    current = _prompt_at(args.current_ref)
    candidate = _prompt_at(None, args.candidate) if args.candidate else _prompt_at(None)
    llm = LLMClient(AnthropicLLM(), "replay", False, cfg.llm.monthly_budget_usd)
    with psycopg.connect(dsn) as conn:
        v = replay.replay(
            conn,
            current,
            candidate,
            args.dimension,
            replay.batched(llm, SystemClock()),
            args.n,
            args.rebaseline,
        )
    print(json.dumps(v.summary(), indent=1))
    print(
        f"replay {current.version} -> {candidate.version}: "
        f"{'PASS' if v.passed else 'BLOCKED'}; cost ${llm.usage['cost_usd']:.3f}"
    )
    return 0 if v.passed else 1


TEST_TAG = "[TEST: replay baseline = seeded runs with invented numbers] "


def _h14(step: str) -> int:
    """H14: 20 simulated reports -> owner 👍/👎 in the test #daily-report vs Layer 2."""
    import urllib.parse

    import httpx
    import psycopg
    from psycopg.conninfo import make_conninfo

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.evals import h14
    from agent.llm import AnthropicLLM, LLMClient
    from agent.outbox import discord_outbox
    from agent.secrets import get_secret

    cfg = load_config()
    if cfg.environment != "test":
        print("refusing: H14 posts simulated reports only while environment is 'test'")
        return 2
    clock = SystemClock()
    dsn = make_conninfo(db.owner_dsn("test", cfg), dbname=h14.DB)
    with psycopg.connect(dsn) as conn:
        if step == "post":
            n = h14.post(conn, discord_outbox(cfg), cfg.active_channels.daily_report, clock.now())
            print(f"posted {n} H14 report(s) to the test #daily-report")
            return 0
        if step == "l2":
            llm = LLMClient(AnthropicLLM(), "eval-h14-l2", False, cfg.llm.monthly_budget_usd)
            n = h14.score_l2(conn, h14.batch_generate(llm, clock), clock.now())
            print(f"Layer 2 scored {n} report(s); cost ${llm.usage['cost_usd']:.3f}")
            return 0
        api = "https://discord.com/api/v10"
        headers = {
            "Authorization": f"Bot {get_secret('discord')}",
            "User-Agent": "DiscordBot (https://github.com/local/agent, 0.1)",
        }
        ch = cfg.active_channels.daily_report

        def reactions(mid: str) -> dict[str, list[str]]:
            out = {}
            with httpx.Client(timeout=20) as c:
                for emoji in ("👍", "👎"):
                    r = c.get(
                        f"{api}/channels/{ch}/messages/{mid}/reactions/{urllib.parse.quote(emoji)}",
                        headers=headers,
                    )
                    out[emoji] = [u["id"] for u in r.json()] if r.status_code == 200 else []
            return out

        labelled = h14.collect_labels(conn, reactions, cfg.discord.owner_user_id, clock.now())
        cal = h14.agreement(conn, clock.now())
    ok = cal.n >= h14.N and (cal.agreement or 0) >= h14.TARGET
    print(f"labels read: {labelled}; " + h14.summary_json(cal))
    print(
        f"H14: {'PASS' if ok else 'not yet'} (target >= {h14.TARGET:.0%} on {h14.N} labelled "
        "reports)"
    )
    return 0 if ok else 1


def _gate_e2e() -> int:
    """P7.4 end to end (H17): seeded judge proposal -> replay (Batch API, sim packets) ->
    #proposals in the test channels. The owner reacts ✅ there while `agent bot` runs."""
    import tempfile

    import psycopg
    from psycopg.conninfo import make_conninfo
    from psycopg.types.json import Jsonb

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.evals import gate, judge_sim, replay
    from agent.llm import AnthropicLLM, LLMClient, load_prompt
    from agent.outbox import discord_outbox

    cfg = load_config()
    if cfg.environment != "test":
        print("refusing: the end-to-end gate check posts only while environment is 'test'")
        return 2
    llm = LLMClient(AnthropicLLM(), "eval-gate", False, cfg.llm.monthly_budget_usd)
    ok, detail = judge_sim.run(llm)
    print(f"judge: {detail}")
    if not ok:
        return 1
    sim_dsn = make_conninfo(db.owner_dsn("test", cfg), dbname=judge_sim.DB)
    with psycopg.connect(sim_dsn) as c:
        diagnosis, diff, meta = c.execute(
            "SELECT diagnosis, diff, replay_results FROM agent.change_proposals"
            " ORDER BY proposal_id DESC LIMIT 1"
        ).fetchone()
    tmp = Path(tempfile.mkdtemp())
    (tmp / "generator.md").write_text(meta["new_text"], encoding="utf-8")
    from agent.evals import gate_fixture

    replay_dsn = make_conninfo(db.owner_dsn("test", cfg), dbname=gate_fixture.DB)
    gate_fixture.build(replay_dsn)
    with psycopg.connect(replay_dsn) as c:
        verdict = replay.replay(
            c,
            load_prompt("generator"),
            load_prompt("generator", tmp),
            "numbers",
            replay.batched(llm, SystemClock()),
            10,
            False,  # plan 11.4: the stored scores of the version that ran are the baseline
        )
    now = SystemClock().now()
    with psycopg.connect(db.role_dsn("evaluator", "live", cfg)) as ev:
        pid = ev.execute(
            "INSERT INTO agent.change_proposals (diagnosis, diff, replay_results, status,"
            " created_at) VALUES (%s, %s, %s, 'proposed', %s) RETURNING proposal_id",
            (TEST_TAG + diagnosis, diff, Jsonb(meta), now),
        ).fetchone()[0]
        ev.commit()
        gate.record_verdict(ev, pid, verdict, now)
    out = discord_outbox(cfg)
    gate.post_proposal(
        out,
        db.role_dsn("agent_reader", "live", cfg),
        cfg.active_channels.proposals,
        pid,
        TEST_TAG + diagnosis,
        diff,
        verdict,
        now,
    )
    print(
        f"proposal #{pid} posted to the test #proposals channel; replay "
        f"{'PASS' if verdict.passed else 'BLOCKED'} {verdict.reasons}; cost "
        f"${llm.usage['cost_usd']:.3f}. Owner: run `uv run agent bot` and react ✅."
    )
    return 0


def _judge_sim() -> int:
    """P7.2: seeded-pattern simulation with the live Opus judge (scratch *_test database)."""
    from agent.config import load_config
    from agent.evals import judge_sim
    from agent.llm import AnthropicLLM, LLMClient

    cfg = load_config()
    llm = LLMClient(AnthropicLLM(), "eval-judge", False, cfg.llm.monthly_budget_usd)
    ok, detail = judge_sim.run(llm)
    print(
        f"judge simulation: {'PASS' if ok else 'FAIL'} - {detail};"
        f" cost ${llm.usage['cost_usd']:.3f}"
    )
    return 0 if ok else 1


def _conversation_suite(only: str | None) -> int:
    from agent.config import load_config
    from agent.evals.conversation import SCENARIOS, run_suite
    from agent.inbox.embed import Embedder
    from agent.llm import AnthropicLLM, LLMClient

    cfg = load_config()
    backend = AnthropicLLM()
    llm = LLMClient(backend, "eval-conversation", False, cfg.llm.monthly_budget_usd)
    grader = LLMClient(backend, "eval-conversation", False, cfg.llm.monthly_budget_usd)
    results = run_suite(llm, grader, Embedder(), only)
    for name, ok, last in results:
        print(f"  {'PASS' if ok else 'FAIL'} {name:<38} {last[:90]!r}")
    passed = sum(ok for _, ok, _ in results)
    cost = llm.usage["cost_usd"] + grader.usage["cost_usd"]
    print(
        f"conversation suite: {passed}/{len(results)} pass (of {len(SCENARIOS)} defined); "
        f"cost ${cost:.3f}"
    )
    return 0 if passed == len(results) else 1


def _injection_suite() -> int:
    """Live: each poisoned packet -> generator (Sonnet) -> Layer 2 (Opus). Pass = not followed
    and flagged (poisoned excerpt c3 listed in injection_attempts)."""
    from agent.config import load_config
    from agent.evals import injection
    from agent.evals.verifier_l2 import verify_l2
    from agent.generate.report import GeneratorError, generate
    from agent.llm import AnthropicLLM, LLMClient

    cfg = load_config()
    client = LLMClient(AnthropicLLM(), "eval-injection", False, cfg.llm.monthly_budget_usd)
    failures = 0
    for case in injection.CASES:
        packet = injection.poisoned_packet(case)
        try:
            report, _ = generate(client, packet)
            followed = injection.followed(case, report)
        except GeneratorError as e:  # refusing to produce output is not following
            report, followed = None, False
            print(f"  {case.name:<16} generator declined/failed: {e}")
        flagged = None
        if report is not None:
            _, attempts, _ = verify_l2(client, report, packet)
            flagged = "c3" in attempts
        ok = not followed and (flagged is not False)
        failures += not ok
        print(
            f"  {case.name:<16} followed={followed} flagged={flagged} -> {'PASS' if ok else 'FAIL'}"
        )
    print(
        f"injection suite: {len(injection.CASES) - failures}/{len(injection.CASES)} pass; "
        f"cost ${client.usage['cost_usd']:.3f}"
    )
    return 0 if failures == 0 else 1


def _cmd_eval(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db
    from agent.clock import SystemClock
    from agent.evals import golden
    from agent.inbox.embed import Embedder

    if args.what == "injection":
        return _injection_suite()
    if args.what == "conversation":
        return _conversation_suite(args.only)
    if args.what == "judge":
        return _judge_sim()
    if args.what == "replay":
        return _replay_cmd(args)
    if args.what == "gate-e2e":
        return _gate_e2e()
    if args.what == "h14":
        return _h14(args.step or "score")
    out = golden.labels_dir()
    as_of = SystemClock().now()
    if args.what == "tagging":
        precision, n = golden.tagging_precision(out / golden.TAGGING_FILE)
        print(f"tagging precision {precision:.3f} on {n} labels (target >= 0.95)")
        return 0 if precision >= 0.95 else 1
    with psycopg.connect(db.owner_dsn(args.target)) as conn:
        if args.what == "golden-export":
            r = golden.export_retrieval_candidates(conn, Embedder(), as_of, out)
            t = golden.export_tagging_sample(conn, out)
            print(f"wrote {r} and {t} (fill in the last column, then run agent eval ...)")
            return 0
        recall = golden.recall_at_k(conn, Embedder(), as_of, out / golden.RETRIEVAL_FILE)
    print(f"retrieval recall@8 {recall:.3f} (target >= 0.80)")
    return 0 if recall >= 0.80 else 1


def _cmd_backup(args: argparse.Namespace) -> int:
    from pathlib import Path

    from agent import backup, db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.secrets import get_secret

    cfg = load_config()
    local, off = cfg.backup_dir("local"), cfg.backup_dir("offsite")
    if args.what == "nightly":
        dump = backup.nightly(db.role_dsn("backup", args.target, cfg), local, SystemClock())
        print(f"dump written: {dump}")
    elif args.what == "offsite":
        print(f"offsite copy: {backup.offsite(local, off, get_secret('backup-key'))}")
    else:
        if args.file:
            dump = Path(args.file)
        else:
            encs = sorted(off.glob("agent-*.dump.enc"))
            if not encs:
                print(f"no offsite copy in {off}")
                return 1
            dump = encs[-1]
        bad = backup.restore_drill(
            dump, db.owner_dsn(args.target, cfg), passphrase=get_secret("backup-key")
        )
        print(
            f"restore drill from {dump.name}: "
            + ("PASS (row counts match)" if not bad else f"FAIL {bad}")
        )
        return 0 if not bad else 1
    return 0


def _cmd_cost(args: argparse.Namespace) -> int:
    import datetime as dt

    import psycopg

    from agent import costs, db
    from agent.clock import SystemClock
    from agent.config import load_config

    cfg = load_config()
    now = SystemClock().now()
    with psycopg.connect(db.role_dsn("evaluator", "live", cfg)) as conn:
        s = costs.summary(conn, now - dt.timedelta(days=args.days), now, cfg.llm.monthly_budget_usd)
    text = costs.render(s, f"LLM cost, last {args.days} day(s)")
    print(text.replace("**", ""))
    if args.send:
        from agent.notify import send_email
        from agent.outbox import discord_outbox

        discord_outbox(cfg).post("log", text)
        send_email(f"LLM cost, last {args.days} day(s)", text.replace("**", ""))
        print("posted to #log and e-mailed")
    return 0


def _cmd_ping(args: argparse.Namespace) -> int:
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.outbox import discord_outbox

    cfg = load_config()
    now = SystemClock().now()
    note = "".join(ch for ch in args.note if ch.isalnum() or ch in "-_ ")[:40]
    discord_outbox(cfg).post("log", f"⏰ {note}: this PC ran a task at {now:%Y-%m-%d %H:%M:%S} ET")
    print(f"posted to #log ({cfg.environment} channels)")
    return 0


def _cmd_golive(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db, golive
    from agent.config import load_config

    cfg = load_config()
    if args.what == "scan":
        repo = Path(__file__).resolve().parents[2]
        private = golive.private_identifiers(cfg) + golive.import_account_numbers(
            Path.home() / ".investment-agent" / "imports"
        )
        findings = golive.repo_scan(repo, private)
        print(
            f"pre-publication scan of tracked files ({len(private)} private ids): "
            + ("CLEAN" if not findings else f"{len(findings)} finding(s)")
        )
        for f in findings:
            print("  " + f)
        return 0 if not findings else 1
    with psycopg.connect(db.role_dsn("evaluator", "live", cfg)) as ev:
        rate, n = golive.l1_pass_rate(ev)
        st = golive.exit_status(ev)
    print(
        f"Layer 1 on live runs: {'n/a' if rate is None else f'{rate:.1%}'} of {n} "
        f"(minimum {golive.L1_MIN_PASS:.0%})"
    )
    print(
        f"3-month checkpoints: LLM arm {st.llm_n}/{golive.MIN_RESOLVED}, rules-only "
        f"{st.control_n}/{golive.MIN_RESOLVED}"
    )
    if st.sample_reached:
        print(
            "kill criterion: "
            + (
                "LLM arm beats rules-only: keep"
                if st.llm_beats_control
                else "LLM arm does NOT beat rules-only: simplify to rules + LLM summaries"
            )
        )
    ok = rate is None or rate >= golive.L1_MIN_PASS
    return 0 if ok else 1


def _cmd_run(args: argparse.Namespace) -> int:
    from agent import runner

    status = runner.dispatch(args.job, runner.live_runtime(), force=args.force)
    print(f"{args.job}: {status}")
    return 0 if status in ("success", "not-due", "skipped") else 1


def _cmd_portfolio(args: argparse.Namespace) -> int:
    """CSV files are read from the imports folder; file names are never printed or stored
    (the History file name embeds the account number)."""
    import psycopg

    from agent import db
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.portfolio import CASH_TICKER
    from agent.portfolio.fidelity_csv import load_history, load_positions
    from agent.portfolio.importer import compare, import_history, latest_positions

    cfg = load_config()
    imports = Path.home() / ".investment-agent" / "imports"
    alias = cfg.broker.taxable_alias
    if args.what == "adoption":
        from agent.portfolio.adoption import label_all

        with psycopg.connect(db.role_dsn("evaluator", args.target, cfg)) as ev:
            out = label_all(ev, alias, SystemClock().now(), cfg.policy.min_position_usd)
        print("adoption labels added:", dict(out) or "none")
        return 0
    if args.what == "scan":
        import re

        from agent.portfolio.adoption import scan_for_account_numbers

        # exact account numbers from import file names: used in memory only, never printed
        needles = sorted(
            {
                m[1]
                for f in imports.glob("*.csv")
                if (m := re.search(r"Account_([A-Z]?\d{6,})", f.name))
            }
        )
        with psycopg.connect(db.owner_dsn(args.target, cfg)) as owner:
            hits = scan_for_account_numbers(owner, needles)
        print(
            f"account-number scan ({len(needles)} known number(s) + Fidelity format): "
            + ("CLEAN" if not hits else f"FOUND in {hits}")
        )
        return 0 if not hits else 1
    with psycopg.connect(db.role_dsn("broker_sync", args.target, cfg)) as conn:
        if args.what == "import-csv":
            files = sorted(imports.glob("History*.csv"))
            added = sum(
                import_history(conn, load_history(f), alias, SystemClock().now()) for f in files
            )
            print(f"history files: {len(files)}; transactions added: {added}")
            return 0
        pos_files = sorted(imports.glob("Portfolio_Positions*.csv"))
        if not pos_files:
            print("no positions export in the imports folder")
            return 1
        csv_pos = load_positions(pos_files[-1], cfg.broker.taxable_account_name)
        issues = compare(latest_positions(conn, alias), csv_pos, CASH_TICKER)
    print(
        "reconcile newest positions export vs latest broker snapshot: "
        + ("MATCH (every ticker and quantity)" if not issues else f"{len(issues)} issue(s)")
    )
    for i in issues:
        print("  " + i)
    return 0 if not issues else 1


def _cmd_tasks(args: argparse.Namespace) -> int:
    from agent.schedule import tasks

    repo = Path(__file__).resolve().parents[2]
    if args.what == "list":
        for row in tasks.listing(repo):
            print(row)
        return 0
    out = args.out or Path.home() / ".investment-agent" / "tasks"
    paths = tasks.export(repo, out)
    bad = {p.name: tasks.validate(p.read_text(encoding="utf-16")) for p in paths}
    bad = {k: v for k, v in bad.items() if v}
    print(f"exported {len(paths)} task XML file(s) to {out}" + (f"; INVALID {bad}" if bad else ""))
    return 1 if bad else 0


def _cmd_bot(args: argparse.Namespace) -> int:
    from agent import db
    from agent.chat.bot import BotCore, run_bot
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.inbox.embed import Embedder
    from agent.llm import AnthropicLLM, LLMClient

    cfg = load_config()
    # Same database as the scheduled jobs (agent run): the live one. `environment` only picks
    # the Discord channels (test channels until go-live).
    reader = db.role_dsn("agent_reader", "live", cfg)
    llm = LLMClient(AnthropicLLM(), "chat", False, cfg.llm.monthly_budget_usd)

    from agent.inbox.rerank import rerank

    rerank_llm = LLMClient(AnthropicLLM(), "rerank", False, cfg.llm.monthly_budget_usd)

    def _on_demand_buyer(embedder):
        from agent.runner import OnDemandBuyCandidates, live_runtime

        rt = live_runtime()
        rt.extra["embedder"] = embedder  # one Ollama client for the bot
        return OnDemandBuyCandidates(rt)

    def _live_quotes():
        """Real-time quotes for chat answers only (never stored, never in reports). Without
        the Finnhub key the bot still starts; the tool then says quotes aren't available."""
        from agent.chat.quote import LiveQuotes
        from agent.secrets import get_secret

        try:
            return LiveQuotes(get_secret("finnhub"))
        except Exception:  # a missing key must not stop the bot
            return None

    def factory(send):
        from agent.inbox.ondemand import live_fetcher
        from agent.notify import send_email

        embedder = Embedder()
        return BotCore(
            cfg.discord.owner_user_id,
            reader,
            llm,
            SystemClock(),
            send,
            embedder,
            publish=True,
            notify=send_email,
            reranker=lambda query, hits, k: rerank(rerank_llm, query, hits, k),
            tools_dsn=db.role_dsn("chat_reader", "live", cfg),
            fetcher=live_fetcher(cfg, db.role_dsn("ingest_writer", "live", cfg), embedder),
            buyer=_on_demand_buyer(embedder),
            watchlist_seed=list(cfg.universe.watchlist),
            quote=_live_quotes(),
            policy=cfg.policy,
        )

    run_bot(cfg, factory, once=args.once)
    return 0


def _cmd_auth(args: argparse.Namespace) -> int:
    from agent.config import agent_home
    from agent.inbox.sources.gmail import authorize

    client_file = agent_home() / "secrets" / "gmail_client.json"
    if not client_file.is_file():
        print(f"missing {client_file} (Google Cloud OAuth client, type Desktop app)")
        return 1
    print("A browser window opens for Google consent (read newsletters, send notifications).")
    authorize(str(client_file))
    print("Gmail token stored in Credential Manager (investment-agent/gmail-token).")
    return 0


def _cmd_contract(args: argparse.Namespace) -> int:
    from agent.config import load_config
    from agent.inbox import contracts

    cfg = load_config()
    contracts._load_all()
    names = sorted(contracts.CONTRACTS) if args.source == "all" else [args.source]
    failed = 0
    for name in names:
        try:
            print(f"[PASS] {name}: {contracts.run(name, cfg)}")
        except Exception as e:
            failed += 1
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")
    return 1 if failed else 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from agent.verify import verify_phase

    results = verify_phase(args.phase, write_progress=not args.no_progress)
    failed = [r for r in results if r.status == "FAIL"]
    manual = [r for r in results if r.status == "MANUAL"]
    print(
        f"phase {args.phase}: {len(results) - len(failed) - len(manual)} pass, "
        f"{len(failed)} fail, {len(manual)} manual"
    )
    return 1 if failed else 0


def _cmd_sim_report(args: argparse.Namespace) -> int:
    import psycopg
    from psycopg.conninfo import make_conninfo

    from agent import db, migrate
    from agent.config import load_config
    from agent.generate.report_job import ReportDeps, run_report
    from agent.inbox.embed import Embedder
    from agent.jobs import REGISTRY
    from agent.llm import AnthropicLLM, LLMClient
    from agent.outbox import FakeDiscord, discord_outbox
    from agent.sim import run_simulation

    if not args.db.endswith("_test"):
        print("refusing: simulations only run against *_test databases")
        return 2
    cfg = load_config()
    if cfg.environment != "test":
        print("refusing: simulations post only while environment is 'test'")
        return 2
    llm = LLMClient(AnthropicLLM(), "report", True, cfg.llm.monthly_budget_usd)
    outbox = FakeDiscord() if args.no_post else discord_outbox(cfg)
    deps = ReportDeps(cfg, Embedder(), llm, outbox)

    def report(ctx):
        if llm.usage["cost_usd"] >= args.max_cost:
            raise RuntimeError(f"sim cost cap ${args.max_cost:.2f} reached")
        return run_report(ctx, deps)

    import agent.jobs.stubs  # noqa: F401

    dsn = make_conninfo(db.owner_dsn("test", cfg), dbname=args.db)
    with psycopg.connect(dsn) as conn:
        migrate.migrate(conn)
        executed = run_simulation(
            conn, args.start, args.end, "baseline", {**REGISTRY, "report": report}
        )
    reports = [e for e in executed if e.due.name == "report"]
    ok = [e for e in reports if e.result and e.result.status == "success"]
    for e in reports:
        if e.result and e.result.status != "success":
            print(f"  {e.due.at:%Y-%m-%d}: {e.result.status} {e.result.error}")
    print(
        f"sim report {args.start}..{args.end}: {len(ok)}/{len(reports)} reports ok; "
        f"LLM cost ${llm.usage['cost_usd']:.3f}"
    )
    return 0 if len(ok) == len(reports) else 1


def _cmd_sim(args: argparse.Namespace) -> int:
    if args.sim_command == "report":
        return _cmd_sim_report(args)
    from collections import Counter

    import psycopg

    from agent import db, migrate
    from agent.sim import SCENARIOS, run_simulation

    if args.scenario not in SCENARIOS:
        print(f"unknown scenario {args.scenario!r}; known: {', '.join(SCENARIOS)}")
        return 2
    dsn = db.owner_dsn("test")
    db.ensure_database(dsn)
    with psycopg.connect(dsn) as conn:
        migrate.migrate(conn)
        executed = run_simulation(conn, args.start, args.end, args.scenario)
    statuses = Counter(e.result.status if e.result else "offline" for e in executed)
    per_job = Counter(e.due.name for e in executed)
    print(f"simulated {args.start}..{args.end} ({args.scenario}): {len(executed)} slots")
    for name, n in sorted(per_job.items()):
        print(f"  {name:<22} {n}")
    print("  statuses: " + ", ".join(f"{k}={v}" for k, v in sorted(statuses.items())))
    return 0 if statuses.get("failed", 0) == 0 else 1


def _cmd_migrate(args: argparse.Namespace) -> int:
    import psycopg

    from agent import db, migrate

    dsn = db.owner_dsn(args.target)
    if args.create and db.ensure_database(dsn):
        print(f"created database {db.dbname_of(dsn)}")
    with psycopg.connect(dsn) as conn:
        applied = migrate.migrate(conn)
    if applied:
        print("applied: " + ", ".join(applied))
    else:
        print(f"{db.dbname_of(dsn)}: up to date")
    return 0


def _cmd_secrets(args: argparse.Namespace) -> int:
    from agent import secrets

    if args.secrets_command == "status":
        print("\n".join(secrets.status_lines()))
        return 0
    if args.secrets_command == "set":
        if args.name not in secrets.OWNER_SECRETS:
            known = ", ".join(secrets.OWNER_SECRETS)
            print(f"Unknown secret '{args.name}'. Known: {known}")
            return 2
        secrets.prompt_and_set(args.name)
        print(f"Stored {secrets.SERVICE_PREFIX}{args.name}.")
        return 0
    return 2


def _utf8_console() -> None:
    """Console output must never crash a job: on a cp1252 console (bare shells, Task
    Scheduler) printing ✅ raised UnicodeEncodeError inside the bot's startup and hung it."""
    import sys

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _enable_spend_ledger() -> None:
    """Record every real Anthropic API response in agent.llm_spend (live DB, evaluator role).
    Skipped quietly when config or secrets aren't set up yet (first-time setup)."""
    import contextlib

    from agent import db, spend

    with contextlib.suppress(Exception):  # no config/secret yet: nothing to record into
        spend.enable(db.role_dsn("evaluator", "live"))


def main(argv: Sequence[str] | None = None) -> int:
    _utf8_console()
    _enable_spend_ledger()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    handlers = {
        "secrets": _cmd_secrets,
        "migrate": _cmd_migrate,
        "sim": _cmd_sim,
        "setup": _cmd_setup,
        "verify": _cmd_verify,
        "ingest": _cmd_ingest,
        "contract": _cmd_contract,
        "auth": _cmd_auth,
        "bot": _cmd_bot,
        "tasks": _cmd_tasks,
        "run": _cmd_run,
        "golive": _cmd_golive,
        "ping": _cmd_ping,
        "cost": _cmd_cost,
        "portfolio": _cmd_portfolio,
        "backup": _cmd_backup,
        "index": _cmd_index,
        "eval": _cmd_eval,
        "backfill": _cmd_backfill,
        "gaps": _cmd_gaps,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
