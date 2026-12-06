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


PHASE_CHECKS: dict[int, list[Callable[[], CheckResult]]] = {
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
        result = check()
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
