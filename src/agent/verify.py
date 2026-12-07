"""``agent verify phase <N>``: the phase exit suite (BUILD_PLAN Part D).

Runs each check, prints PASS/FAIL, and appends a dated report to PROGRESS.md. Checks that
cannot be automated on this machine are reported as MANUAL with the reason, never as PASS.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent.clock import SystemClock

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | FAIL | MANUAL
    detail: str = ""


def _run(cmd: list[str], cwd: Path = REPO_ROOT, env: dict | None = None, timeout: int = 1800):
    proc = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )
    tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-3:])
    return proc.returncode, tail


def _cmd_check(name: str, cmd: list[str], **kw) -> Callable[[], CheckResult]:
    def check() -> CheckResult:
        code, tail = _run(cmd, **kw)
        return CheckResult(name, "PASS" if code == 0 else "FAIL", tail)

    return check


def _uv(*args: str) -> list[str]:
    return ["uv", "run", "--quiet", *args]


def _setup_idempotent() -> CheckResult:
    from agent.setup import run_setup

    try:
        report = run_setup()
    except Exception as e:
        return CheckResult("setup idempotent", "FAIL", f"{type(e).__name__}: {e}")
    if report.changes:
        return CheckResult("setup idempotent", "FAIL", "; ".join(report.changes))
    return CheckResult("setup idempotent", "PASS", "second run: no changes")


def _fresh_clone() -> CheckResult:
    """Fresh clone -> uv sync -> migrate a scratch DB -> CI-equivalent tests.

    A clean *Windows user* cannot be created without admin rights and owner consent, so this
    approximates it with a fresh clone and a separate AGENT_HOME (reported in the detail).
    """
    name = "fresh-clone setup + tests"
    with tempfile.TemporaryDirectory(prefix="agent-clone-") as tmp:
        clone = Path(tmp) / "repo"
        code, tail = _run(["git", "clone", "--quiet", str(REPO_ROOT), str(clone)], cwd=Path(tmp))
        if code:
            return CheckResult(name, "FAIL", tail)
        env = dict(os.environ)
        env.pop("VIRTUAL_ENV", None)
        code, tail = _run(["uv", "sync", "--locked", "--quiet"], cwd=clone, env=env)
        if code:
            return CheckResult(name, "FAIL", tail)
        code, tail = _run(
            ["uv", "run", "--quiet", "pytest", "-q", "-m", "not local"], cwd=clone, env=env
        )
        status = "PASS" if code == 0 else "FAIL"
        return CheckResult(name, status, tail + " | clean Windows user not tested (needs admin)")


def _gitleaks_history() -> CheckResult:
    if shutil.which("gitleaks") is None:
        return CheckResult("gitleaks full history", "FAIL", "gitleaks not on PATH")
    return _cmd_check(
        "gitleaks full history",
        ["gitleaks", "git", "--no-banner", "--redact", "--log-opts=--all", "."],
    )()


def _ci_status() -> CheckResult:
    return CheckResult(
        "CI green on GitHub",
        "MANUAL",
        "private repo: confirm the latest build/phase-* run in GitHub Actions (builder checks "
        "it in the browser and records the result in PROGRESS.md)",
    )


# ------------------------------------------------------------------------------- phase 1

PHASE1_WINDOW = ("2026-10-01", "2026-11-06")  # 27 trading days (>= 20 required)
PHASE1_DB = "agent_phase1_test"


def _contracts() -> CheckResult:
    from agent.config import load_config
    from agent.inbox import contracts
    from agent.secrets import MissingSecret

    cfg = load_config()
    contracts._load_all()
    failed, pending = [], []
    for name in sorted(contracts.CONTRACTS):
        try:
            contracts.run(name, cfg)
        except MissingSecret as e:
            pending.append(f"{name} ({e.name} missing)")
        except Exception as e:
            failed.append(f"{name}: {type(e).__name__}: {e}")
    if failed:
        return CheckResult("live contract tests", "FAIL", "; ".join(failed))
    if pending:
        return CheckResult(
            "live contract tests", "MANUAL", "passed except " + ", ".join(pending) + " (owner step)"
        )
    return CheckResult("live contract tests", "PASS")


def _phase1_backfill() -> list[CheckResult]:
    import datetime as dt

    import psycopg
    from psycopg.conninfo import make_conninfo

    from agent import db, migrate
    from agent.clock import SystemClock
    from agent.config import load_config
    from agent.inbox import gaps
    from agent.inbox.embed import Embedder
    from agent.inbox.sources.registry import build
    from agent.inbox.tagging import Universe
    from agent.sim.backfill import backfill

    cfg = load_config()
    start, end = (dt.date.fromisoformat(d) for d in PHASE1_WINDOW)
    dsn = make_conninfo(db.owner_dsn("test", cfg), dbname=PHASE1_DB)
    db.recreate_test_database(dsn)
    names = ["sec-tickers", "fred", "tiingo-prices", "finnhub", "roic", "edgar"]

    def run():
        with psycopg.connect(dsn) as conn:
            migrate.migrate(conn)
            sources = {n: build(n, cfg, SystemClock(), start, end) for n in names}
            return backfill(
                conn,
                sources,
                start,
                end,
                cfg.universe.tickers,
                Embedder(),
                lambda c: Universe.from_db(c, prior=cfg.universe.tickers),
                None,
            )

    def counts():
        with psycopg.connect(dsn) as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM raw.documents), (SELECT count(*) FROM"
                " core.prices_daily), (SELECT count(*) FROM core.macro_obs), (SELECT count(*)"
                " FROM text.chunks), (SELECT count(*) FROM core.fundamentals)"
            ).fetchone()

    out = []
    first = run()
    bad = {n: s for n, s in first.statuses.items() if not s.startswith("success")}
    trading = len(__import__("agent.schedule.calendar", fromlist=["x"]).trading_days(start, end))
    detail = (
        f"{trading} trading days; docs={first.index.documents} "
        f"chunks={first.index.chunks} signal days={first.signal_days}"
    )
    out.append(
        CheckResult(
            "backfill 20+ trading days",
            "FAIL" if bad or first.replay_failures or trading < 20 else "PASS",
            f"{bad or first.replay_failures or ''} {detail}".strip(),
        )
    )
    with psycopg.connect(dsn) as conn:
        pg = gaps.price_gaps(conn, cfg.universe.tickers, start, end)
        fg = gaps.fred_gaps(conn, start, end)
        missing = gaps.rows_without_available_at(conn)
    out.append(
        CheckResult(
            "zero gaps (prices + daily FRED)",
            "PASS" if not (pg or fg) else "FAIL",
            f"{ {k: len(v) for k, v in {**pg, **fg}.items()} }",
        )
    )
    out.append(
        CheckResult(
            "100% rows have available_at", "PASS" if missing == 0 else "FAIL", f"{missing} rows"
        )
    )
    before = counts()
    second = run()
    after = counts()
    out.append(
        CheckResult(
            "idempotent rerun adds zero rows",
            "PASS" if before == after else "FAIL",
            f"before={before} after={after}; stored on rerun="
            f"{ {n: s.stored for n, s in second.ingested.items()} }",
        )
    )
    return out


def _labels() -> list[CheckResult]:
    from agent.evals import golden

    out = []
    tag_file = golden.labels_dir() / golden.TAGGING_FILE
    try:
        # the CURRENT tagger scored against the owner's labels (owner rulings on disagreements
        # applied, H12 2026-12-06); the share of y marks in the exported sample measured the
        # tagger as it was at export time
        import psycopg

        from agent import db

        golden.tagging_precision(tag_file)  # raises if the sheet is missing or unlabelled
        with psycopg.connect(db.owner_dsn("live")) as conn:
            s = golden.tagging_rescore(conn, tag_file)
        if s["precision"] is None:
            raise ValueError("no labelled tags are still tagged")
        out.append(
            CheckResult(
                "tagging precision >= 0.95",
                "PASS" if s["precision"] >= 0.95 else "FAIL",
                f"{s['precision']:.3f} on {s['kept']} current tags "
                f"(owner's original marks {s['precision_original']:.3f}; "
                f"{s['adjudicated']} owner rulings)",
            )
        )
    except (FileNotFoundError, ValueError):
        out.append(
            CheckResult(
                "tagging precision >= 0.95",
                "MANUAL",
                "needs owner labels (H12): agent eval golden-export",
            )
        )
    ret_file = golden.labels_dir() / golden.RETRIEVAL_FILE
    recall_name = (
        f"retrieval recall@8 >= {golden.RECALL_BAR:.2f} (mean of {golden.RECALL_RUNS} runs)"
    )
    try:
        import psycopg

        from agent import db
        from agent.config import load_config
        from agent.inbox.embed import Embedder
        from agent.inbox.rerank import rerank
        from agent.llm import AnthropicLLM, LLMClient

        cfg = load_config()
        llm = LLMClient(AnthropicLLM(), "verify-recall", False, cfg.llm.monthly_budget_usd)
        with psycopg.connect(db.owner_dsn("live")) as conn:
            now = SystemClock().now()
            hybrid = golden.recall_at_k(conn, Embedder(), now, ret_file)
            runs = [
                golden.recall_at_k(
                    conn,
                    Embedder(),
                    now,
                    ret_file,
                    reranker=lambda q, hits, k: rerank(llm, q, hits, k),
                )
                for _ in range(golden.RECALL_RUNS)
            ]
        recall = sum(runs) / len(runs)
        out.append(
            CheckResult(
                recall_name,
                "PASS" if recall >= golden.RECALL_BAR else "FAIL",
                f"mean {recall:.3f} of {len(runs)} re-ranked runs "
                f"({', '.join(f'{r:.3f}' for r in runs)}; hybrid alone {hybrid:.3f}); "
                "owner set the bar at 0.70, averaged over 3 runs (H12, 2026-12-06)",
            )
        )
    except (FileNotFoundError, ValueError):
        out.append(CheckResult(recall_name, "MANUAL", "needs owner labels (H12)"))
    return out


# ------------------------------------------------------------------------------- phase 2

SIM_DB = "agent_sim_test"  # copy of the phase-1 backfill DB used for the reporting sim


def _sim_reports() -> CheckResult:
    import psycopg
    from psycopg.conninfo import make_conninfo

    from agent import db
    from agent.generate.report import DISCORD_LIMIT, split_messages

    name = "20+ simulated report days, within limits, with threads"
    dsn = make_conninfo(db.owner_dsn("test"), dbname=SIM_DB)
    try:
        with psycopg.connect(dsn) as conn:
            rows = conn.execute(
                # one row per report: its thread, if any message of the run has one (other
                # messages about the run, such as the H14 rating prompts, are posted in the
                # channel and are not the report's thread)
                """SELECT r.run_date, r.report_text, max(m.thread_id) FROM agent.runs r
                   LEFT JOIN agent.messages m USING (run_id)
                   WHERE r.job_name = 'report' AND r.mode = 'simulated'
                   GROUP BY r.run_id, r.run_date, r.report_text"""
            ).fetchall()
            failed = conn.execute(
                "SELECT count(*) FROM agent.job_runs WHERE job_name='report' AND status='failed'"
            ).fetchone()[0]
    except psycopg.OperationalError as e:
        return CheckResult(name, "FAIL", f"{SIM_DB} unavailable: {e}")
    days = {r[0] for r in rows}
    no_thread = [str(r[0]) for r in rows if not r[2]]
    too_long = [
        str(r[0]) for r in rows if any(len(p) > DISCORD_LIMIT for p in split_messages(r[1] or ""))
    ]
    ok = len(days) >= 20 and not no_thread and not too_long and failed == 0
    return CheckResult(
        name,
        "PASS" if ok else "FAIL",
        f"{len(days)} days; missing threads {no_thread[:5]}; too long "
        f"{too_long[:5]}; failed report jobs {failed}",
    )


def _manual(name: str, why: str) -> Callable[[], CheckResult]:
    return lambda: CheckResult(name, "MANUAL", why)


# ------------------------------------------------------------------------------- phase 3


def _injection_live() -> CheckResult:
    from agent.cli import _injection_suite

    code = _injection_suite()
    return CheckResult(
        "injection suite (live): none followed, all flagged", "PASS" if code == 0 else "FAIL"
    )


def _h14_live() -> CheckResult:
    """H14 on real reports: Layer 2 verdicts vs the owner's 👍/👎 in the live database (the bot
    records reactions; Layer 2 scores every posted report). MANUAL until 20 are labelled."""
    import datetime as dt

    import psycopg

    from agent import db
    from agent.clock import SystemClock
    from agent.evals.scoreboard import calibration

    name = "Layer 2 agreement >= 80% on 20 owner-labelled reports (H14)"
    now = SystemClock().now()
    with psycopg.connect(db.role_dsn("evaluator", "live")) as conn:
        cal = calibration(conn, now - dt.timedelta(days=3650), now + dt.timedelta(days=1))
    detail = f"{cal.n} labelled live report(s), agreement " + (
        "n/a" if cal.agreement is None else f"{cal.agreement:.0%}"
    )
    if cal.n < 20:
        return CheckResult(name, "MANUAL", detail + " (react 👍/👎 on real reports)")
    return CheckResult(name, "PASS" if cal.agreement >= 0.8 else "FAIL", detail)


def _rubric_approved() -> CheckResult:
    from agent.llm import load_prompt

    v = load_prompt("verifier_rubric").version
    if "draft" in v:
        return CheckResult(
            "rubric approved by owner (H13)",
            "MANUAL",
            f"prompts/verifier_rubric.md is {v}: owner review pending",
        )
    return CheckResult("rubric approved by owner (H13)", "PASS", v)


# ------------------------------------------------------------------------------- phase 4


def _conversation_live() -> CheckResult:
    from agent.cli import _conversation_suite

    code = _conversation_suite(None)
    return CheckResult("30+ conversation scenarios (live)", "PASS" if code == 0 else "FAIL")


def _bot_connect() -> CheckResult:
    code, tail = _run(_uv("agent", "bot", "--once"), timeout=180)
    ok = code == 0 and "bot connected" in tail
    return CheckResult("bot connects to the test server", "PASS" if ok else "FAIL", tail)


# ------------------------------------------------------------------------------- phase 6


def _reconcile_same_day() -> CheckResult:
    """Live sync vs a Fidelity positions export from the same day (else the owner re-exports)."""
    import datetime as dt

    name = "live sync matches a same-day Fidelity CSV (every ticker and quantity)"
    imports = Path.home() / ".investment-agent" / "imports"
    files = sorted(imports.glob("Portfolio_Positions*.csv"), key=lambda f: f.stat().st_mtime)
    from agent.clock import ET, SystemClock

    today = SystemClock().today()
    if not files or dt.datetime.fromtimestamp(files[-1].stat().st_mtime, ET).date() != today:
        return CheckResult(name, "MANUAL", "export today's Portfolio Positions CSV first")
    code, tail = _run(_uv("agent", "run", "sync-portfolio", "--force"), timeout=300)
    if code != 0:
        return CheckResult(name, "FAIL", tail)
    code, tail = _run(_uv("agent", "portfolio", "reconcile"), timeout=300)
    return CheckResult(name, "PASS" if code == 0 else "FAIL", tail)


def _environment_live() -> CheckResult:
    """P8.1 (owner step H18): config switched to the real channels."""
    from agent.config import load_config

    name = "switch to the real channels: environment live (P8.1)"
    env = load_config().environment
    if env == "live":
        return CheckResult(name, "PASS", "environment: live")
    return CheckResult(name, "MANUAL", f"environment: {env} (owner step H18, S4)")


def _repo_public() -> CheckResult:
    """P8.3 (owner step H18): the origin repository answers an unauthenticated API request."""
    import httpx

    name = "repository is public (P8.3)"
    code, url = _run(["git", "remote", "get-url", "origin"], timeout=30)
    m = re.search(r"github\.com[:/]([^/]+)/([^/.\s]+)", url)
    if code != 0 or not m:
        return CheckResult(name, "MANUAL", "no GitHub origin remote")
    try:
        r = httpx.get(f"https://api.github.com/repos/{m[1]}/{m[2]}", timeout=20)
    except httpx.HTTPError as e:
        return CheckResult(name, "MANUAL", f"GitHub unreachable: {type(e).__name__}")
    if r.status_code == 200 and r.json().get("visibility") == "public":
        return CheckResult(name, "PASS", "public (unauthenticated API request)")
    return CheckResult(name, "MANUAL", f"not visible signed out (HTTP {r.status_code}; owner step)")


def _multi(fn: Callable[[], list[CheckResult]]) -> Callable[[], list[CheckResult]]:
    fn.multi = True  # type: ignore[attr-defined]
    return fn


PHASE_CHECKS: dict[int, list[Callable[[], CheckResult]]] = {
    8: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _gitleaks_history,
        _cmd_check(
            "no real data in tracked files (pre-publication scan)", _uv("agent", "golive", "scan")
        ),
        _cmd_check("Layer 1 passes on >= 95% of live runs", _uv("agent", "golive", "status")),
        _environment_live,
        _repo_public,
        _manual(
            "exit: 30 LLM + 30 rules-only picks at their 3-month checkpoint, then the kill "
            "criterion (agent golive status)",
            "paper trading: sample size, not time",
        ),
    ],
    7: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check(
            "outcomes, judge, replay rule, gate, scoreboard (simulated data)",
            _uv(
                "pytest",
                "-q",
                "tests/test_outcomes.py",
                "tests/test_judge.py",
                "tests/test_replay.py",
                "tests/test_gate.py",
                "tests/test_scoreboard.py",
            ),
        ),
        _cmd_check(
            "judge names the seeded failure pattern (live Opus)", _uv("agent", "eval", "judge")
        ),
        _manual(
            "regression rule live: worse prompt blocked, better passes (agent eval replay)",
            "recorded in PROGRESS.md (Batch API, ~$0.5 per pair)",
        ),
        _manual(
            "full proposal -> replay -> ✅ cycle in the test channels (H17)",
            "owner reacts ✅ to the [TEST] proposal with `agent bot` running",
        ),
        _gitleaks_history,
    ],
    6: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check(
            "sync, CSV, reconciliation, claims, contributions",
            _uv(
                "pytest",
                "-q",
                "tests/test_snaptrade_sync.py",
                "tests/test_fidelity_csv.py",
                "tests/test_portfolio_import.py",
                "tests/test_trade_claims.py",
                "tests/test_contributions.py",
            ),
        ),
        _cmd_check(
            "boundary tests for every limit + wash-sale flag",
            _uv("pytest", "-q", "tests/test_portfolio_checks.py"),
        ),
        _cmd_check("synthetic adoption scenarios", _uv("pytest", "-q", "tests/test_adoption.py")),
        _reconcile_same_day,
        _cmd_check(
            "database scan finds no account numbers (live)", _uv("agent", "portfolio", "scan")
        ),
        _gitleaks_history,
    ],
    5: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check(
            "six outage simulations + concurrency test",
            _uv("pytest", "-q", "tests/test_outage_sims.py", "tests/test_recover.py"),
        ),
        _cmd_check(
            "slots, /away, missing-report check, runner, task XML",
            _uv(
                "pytest",
                "-q",
                "tests/test_slots.py",
                "tests/test_away_checks.py",
                "tests/test_runner.py",
                "tests/test_tasks.py",
                "tests/test_backup.py",
            ),
        ),
        _cmd_check("task XML exports and validates", _uv("agent", "tasks", "export")),
        _cmd_check(
            "restore drill: newest offsite backup (live)", _uv("agent", "backup", "restore-drill")
        ),
        _manual("tasks registered under the owner's account (P5.6)", "owner step (H16, S4)"),
        _manual("real-hardware wake + recovery on resume (P5.8)", "owner step (H16)"),
        _gitleaks_history,
    ],
    4: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check(
            "tool permission tests (every write refused)",
            _uv(
                "pytest",
                "-q",
                "tests/test_chat_tools.py",
                "tests/test_chat_agent.py",
                "tests/test_memory.py",
                "tests/test_bot.py",
                "tests/test_constraints_e2e.py",
            ),
        ),
        _bot_connect,
        _conversation_live,
        _manual(
            "live smoke test: owner runs the 10-item script in the test channels (H15)",
            "owner step (P4.7)",
        ),
        _gitleaks_history,
    ],
    2: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _sim_reports,
        _cmd_check(
            "failure paths (newsletter missing, Discord error, generator error)",
            _uv("pytest", "-q", "tests/test_report_job.py"),
        ),
        _cmd_check(
            "golden render tests",
            _uv("pytest", "-q", "tests/test_generator.py", "tests/test_outbox.py"),
        ),
        _manual(
            "one live 8:30 Task Scheduler trigger in the test channel",
            "needs scheduled-task registration (P5.6, owner gate H16 / S4)",
        ),
        _gitleaks_history,
    ],
    3: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check(
            "seeded errors 100% caught, 0 false failures",
            _uv("pytest", "-q", "tests/test_verifier_l1.py"),
        ),
        _cmd_check(
            "ledger: no backdating; control arm logged",
            _uv("pytest", "-q", "tests/test_ledger.py", "tests/test_report_job.py"),
        ),
        _rubric_approved,
        _injection_live,
        _h14_live,
        _gitleaks_history,
    ],
    1: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check(
            "fault injection + dedupe + watermark tests",
            _uv("pytest", "-q", "tests/test_fault_injection.py", "tests/test_sources.py"),
        ),
        _contracts,
        _multi(_phase1_backfill),
        _multi(_labels),
        _gitleaks_history,
    ],
    0: [
        _cmd_check("ruff check", _uv("ruff", "check", ".")),
        _cmd_check("ruff format", _uv("ruff", "format", "--check", ".")),
        _cmd_check("full test suite (incl. local)", _uv("pytest", "-q")),
        _cmd_check("permission matrix", _uv("pytest", "-q", "tests/test_permissions.py")),
        _cmd_check(
            "fail-closed config",
            _uv("pytest", "-q", "tests/test_config.py", "tests/test_secrets.py"),
        ),
        _cmd_check(
            "clock point-in-time",
            _uv(
                "pytest",
                "-q",
                "tests/test_clock.py",
                "tests/test_no_direct_time.py",
                "tests/test_sim.py",
            ),
        ),
        _gitleaks_history,
        _setup_idempotent,
        _fresh_clone,
        _ci_status,
    ],
}


def verify_phase(phase: int, write_progress: bool = True) -> list[CheckResult]:
    if phase not in PHASE_CHECKS:
        raise ValueError(f"no exit suite defined for phase {phase} yet")
    results = []
    for check in PHASE_CHECKS[phase]:
        produced = check() if getattr(check, "multi", False) else [check()]
        for result in produced:
            results.append(result)
            print(
                f"[{result.status:<6}] {result.name}"
                + (f"  ({result.detail})" if result.detail and result.status != "PASS" else "")
            )
            sys.stdout.flush()
    if write_progress:
        _append_report(phase, results)
    return results


def _append_report(phase: int, results: list[CheckResult]) -> None:
    stamp = SystemClock().now().strftime("%Y-%m-%d %H:%M ET")
    lines = [f"- {stamp} `agent verify phase {phase}`:"]
    for r in results:
        detail = r.detail.replace("\n", " ")[:160] if r.status != "PASS" else ""
        lines.append(f"  - {r.status} {r.name}" + (f": {detail}" if detail else ""))
    with (REPO_ROOT / "PROGRESS.md").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
