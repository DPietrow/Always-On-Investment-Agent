"""``agent verify phase <N>``: the phase exit suite (BUILD_PLAN Part D).

Runs each check, prints PASS/FAIL, and appends a dated report to PROGRESS.md. Checks that
cannot be automated on this machine are reported as MANUAL with the reason, never as PASS.
"""

from __future__ import annotations

import os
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
        precision, n = golden.tagging_precision(tag_file)
        out.append(
            CheckResult(
                "tagging precision >= 0.95",
                "PASS" if precision >= 0.95 else "FAIL",
                f"{precision:.3f} on {n} labels",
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
    try:
        import psycopg

        from agent import db
        from agent.inbox.embed import Embedder

        with psycopg.connect(db.owner_dsn("live")) as conn:
            recall = golden.recall_at_k(conn, Embedder(), SystemClock().now(), ret_file)
        out.append(
            CheckResult(
                "retrieval recall@8 >= 0.80", "PASS" if recall >= 0.80 else "FAIL", f"{recall:.3f}"
            )
        )
    except (FileNotFoundError, ValueError):
        out.append(CheckResult("retrieval recall@8 >= 0.80", "MANUAL", "needs owner labels (H12)"))
    return out


def _multi(fn: Callable[[], list[CheckResult]]) -> Callable[[], list[CheckResult]]:
    fn.multi = True  # type: ignore[attr-defined]
    return fn


PHASE_CHECKS: dict[int, list[Callable[[], CheckResult]]] = {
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
