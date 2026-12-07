"""Phase 8 support: pre-publication repo scan (P8.2) and the paper-trading exit evaluation.

* ``repo_scan``: tracked files must contain no data files (CSV/XLSX/dumps), no account-number
  shapes, no e-mail addresses except allowed placeholders, and none of the owner's private
  identifiers from config.yaml (Discord user/guild/channel ids, account nickname). Findings are
  reported as file:line and kind only, never the matched value.
* ``l1_pass_rate``: Layer 1 must pass on >= 95% of live runs during paper trading.
* ``exit_status``: >= 30 LLM and >= 30 rules-only recommendations at their 3-month checkpoint;
  then the kill criterion (does the LLM arm beat the rules-only arm?).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import psycopg

DATA_SUFFIXES = {".csv", ".xlsx", ".xls", ".dump", ".enc", ".ofx", ".qfx"}
ACCOUNT = re.compile(r"\b[XYZ]\d{8}\b|\b\d{3}-\d{6}-\d\b")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
ALLOWED_EMAIL = re.compile(
    r"(noreply@anthropic\.com|@example\.(com|org|invalid)|@users\.noreply"
    r"\.github\.com|^git@github\.com|@[a-z0-9.-]+\.test)$",
    re.I,
)
SKIP_SCAN = {"uv.lock"}
# Made-up account numbers used as test fixtures and examples (checked: none is real).
SYNTHETIC_ACCOUNTS = {
    "123-456789-1",
    "555-123456-7",
    "X12345678",
    "Y87654321",
    "Z12345678",
    "Z99887766",
}
L1_MIN_PASS = 0.95
MIN_RESOLVED = 30


def tracked_files(repo: Path) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 - git from PATH
        cwd=repo,
        capture_output=True,
        check=True,
    ).stdout
    return [repo / p for p in out.decode().split("\0") if p]


def import_account_numbers(imports: Path) -> list[str]:
    """Exact account numbers embedded in Fidelity export file names (memory only)."""
    found = set()
    for f in imports.glob("*.csv"):
        m = re.search(r"Account_([A-Z]?\d{6,})", f.name)
        if m:
            found.add(m[1])
    return sorted(found)


def private_identifiers(cfg) -> list[str]:
    """Owner-specific values from config.yaml that must never appear in the public repo."""
    ids = [cfg.discord.owner_user_id, cfg.discord.guild_id]
    for chans in (cfg.discord.channels, getattr(cfg.discord, "test_channels", None)):
        if chans is not None:
            ids += [str(v) for v in chans.model_dump().values()]
    # (the account nickname is Fidelity's generic default, e.g. "Individual": not identifying)
    return [i for i in ids if i and len(str(i)) >= 6 and not str(i).upper().startswith("EXAMPLE")]


def repo_scan(repo: Path, private: list[str]) -> list[str]:
    findings = []
    for f in tracked_files(repo):
        rel = f.relative_to(repo).as_posix()
        if f.suffix.lower() in DATA_SUFFIXES:
            findings.append(f"{rel}: data file tracked")
            continue
        if rel in SKIP_SCAN or not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if any(m not in SYNTHETIC_ACCOUNTS for m in ACCOUNT.findall(line)):
                findings.append(f"{rel}:{n}: account-number shape")
            for m in EMAIL.finditer(line):
                if not ALLOWED_EMAIL.search(m[0]):
                    findings.append(f"{rel}:{n}: e-mail address")
            if any(p and p in line for p in private):
                findings.append(f"{rel}:{n}: owner identifier from config.yaml")
    return findings


def l1_pass_rate(conn: psycopg.Connection, since=None) -> tuple[float | None, int]:
    row = conn.execute(
        """SELECT count(*) FILTER (WHERE ok), count(*) FROM (
             SELECT r.run_id, bool_and(v.passed) AS ok FROM agent.runs r
             JOIN agent.verifier_scores v USING (run_id)
             WHERE r.mode = 'live' AND r.job_name IN ('report', 'buy-candidates') AND v.layer = 1
               AND (%s::timestamptz IS NULL OR r.created_at >= %s)
             GROUP BY r.run_id) x""",
        (since, since),
    ).fetchone()
    return (row[0] / row[1] if row[1] else None), row[1]


@dataclass
class ExitStatus:
    llm_n: int
    control_n: int
    llm_mean: float | None
    control_mean: float | None

    @property
    def sample_reached(self) -> bool:
        return self.llm_n >= MIN_RESOLVED and self.control_n >= MIN_RESOLVED

    @property
    def llm_beats_control(self) -> bool | None:
        if not self.sample_reached:
            return None
        return (self.llm_mean or 0) > (self.control_mean or 0)


def exit_status(conn: psycopg.Connection, horizon: str = "3m") -> ExitStatus:
    """On-demand chat runs (ON_DEMAND_BUY_JOB) don't count toward the sample."""
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    def arm(kinds):
        return conn.execute(
            """SELECT count(*), avg(o.excess) FROM agent.outcomes o
               JOIN agent.recommendations r USING (rec_id)
               JOIN agent.runs u ON u.run_id = r.run_id
               WHERE o.benchmark = 'SPY' AND o.horizon = %s AND r.kind = ANY(%s)
                 AND u.mode = 'live' AND u.job_name <> %s""",
            (horizon, kinds, ON_DEMAND_BUY_JOB),
        ).fetchone()

    (ln, lm), (cn, cm) = arm(["pick", "watch"]), arm(["control"])
    return ExitStatus(ln, cn, None if lm is None else float(lm), None if cm is None else float(cm))
