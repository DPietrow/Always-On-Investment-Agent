"""P7.4: the gate (project plan 11.4). Judge proposal -> replay -> #proposals -> owner ✅ ->
local commit of the new prompt version on branch ``prompts/approved`` (the owner pushes).

* ``record_verdict``: stores the replay verdict; a blocked proposal becomes ``rejected``.
* ``proposal_message``: the #proposals post; only a passing proposal invites ✅ and carries the
  ``[proposal #N]`` tag the bot reacts to.
* ``approve`` (bot, agent_reader): SECURITY DEFINER functions approve only an open proposal that
  passed the replay; then ``commit_approved`` writes the file in a separate git worktree and
  commits locally. It refuses if the prompt changed since the proposal was made.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from agent.evals.replay import Verdict

PROPOSAL_TAG = re.compile(r"\[proposal #(\d+)\]")
BRANCH = "prompts/approved"
TARGET = "prompts/generator.md"
DIFF_CHARS = 1200


class GateError(RuntimeError):
    pass


def record_verdict(conn: psycopg.Connection, pid: int, verdict: Verdict, now: dt.datetime) -> None:
    conn.execute(
        "UPDATE agent.change_proposals SET replay_results = replay_results || %s,"
        " status = CASE WHEN %s THEN status ELSE 'rejected' END,"
        " decided_at = CASE WHEN %s THEN decided_at ELSE %s END WHERE proposal_id = %s",
        (Jsonb({"verdict": verdict.summary()}), verdict.passed, verdict.passed, now, pid),
    )
    conn.commit()


def proposal_message(pid: int, diagnosis: str, diff: str, verdict: Verdict) -> str:
    v = verdict.summary()
    t = v["target"]
    scores = f"{t}: {v['baseline'].get(t, 0):.0%} -> {v['candidate'].get(t, 0):.0%}"
    diff_txt = diff if len(diff) <= DIFF_CHARS else diff[:DIFF_CHARS] + "\n... (truncated)"
    body = f"{diagnosis}\n\nReplay: {scores}.\n```diff\n{diff_txt}\n```"
    if verdict.passed:
        return (
            f"**Change proposal** [proposal #{pid}]\n{body}\nPassed the regression rule. "
            "React ✅ to approve (commits locally on `prompts/approved`; you push)."
        )
    return (
        f"**Change proposal #{pid} blocked by the regression rule** (no action needed)\n"
        f"{body}\nWhy: " + "; ".join(v["reasons"])
    )


def proposal_from_message(text: str) -> int | None:
    m = PROPOSAL_TAG.search(text or "")
    return int(m[1]) if m else None


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        ["git", *args],  # noqa: S607 - git from PATH, like the rest of the tooling
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if res.returncode != 0:
        raise GateError(f"git {args[0]} failed: {res.stderr.strip()[-300:]}")
    return res.stdout.strip()


@dataclass
class Applied:
    commit: str
    worktree: Path


def commit_approved(
    repo: Path,
    worktree: Path,
    pid: int,
    new_text: str,
    base_sha256: str,
    new_version: str,
    base_branch: str = "main",
) -> Applied:
    """Write the approved prompt on ``prompts/approved`` (created from ``base_branch``) in a
    separate worktree and commit it locally. Never pushes."""
    branches = _git(repo, "branch", "--list", BRANCH)
    if not branches:
        _git(repo, "branch", BRANCH, base_branch)
    if not (worktree / ".git").exists():
        worktree.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", str(worktree), BRANCH)
    target = worktree / TARGET
    current = target.read_bytes().replace(b"\r\n", b"\n") if target.exists() else b""
    if hashlib.sha256(current).hexdigest() != base_sha256:
        raise GateError(
            "the generator prompt changed since this proposal was made; "
            "the judge will propose again against the current version"
        )
    target.write_text(new_text, encoding="utf-8", newline="\n")
    _git(worktree, "add", TARGET)
    _git(
        worktree,
        "commit",
        "-q",
        "-m",
        f"Approved prompt: generator {new_version} (proposal #{pid})\n\n"
        "Approved by the owner with ✅ in #proposals after passing the replay regression rule.",
    )
    return Applied(_git(worktree, "rev-parse", "--short", "HEAD"), worktree)


def approve(
    reader: psycopg.Connection,
    pid: int,
    now: dt.datetime,
    repo: Path,
    worktree: Path,
    base_branch: str = "main",
) -> str:
    """Bot side of ✅: approve (only if it passed the replay) and commit. Returns the reply."""
    ok = reader.execute("SELECT agent.approve_proposal(%s, %s)", (pid, now)).fetchone()[0]
    reader.commit()
    if not ok:
        return f"Proposal #{pid} can't be approved (already decided, or it didn't pass the replay)."
    row = reader.execute("SELECT * FROM agent.approved_proposal_text(%s)", (pid,)).fetchone()
    try:
        applied = commit_approved(repo, worktree, pid, row[0], row[1], row[2], base_branch)
    except GateError as e:
        return f"Proposal #{pid} approved, but not committed: {e}"
    return (
        f"✅ Proposal #{pid} approved: generator {row[2]} committed locally on "
        f"`{BRANCH}` ({applied.commit}). Push it when ready: `git push origin {BRANCH}`; "
        "merging it into main makes it live."
    )
