"""P7.4: the gate (project plan 11.4). Judge proposal -> replay -> #proposals -> owner ✅ ->
local commit of the new prompt version on branch ``prompts/approved`` (the owner pushes).

* ``record_verdict``: stores the replay verdict; a blocked proposal becomes ``rejected``.
* ``proposal_messages`` / ``post_proposal``: the #proposals post (split to fit Discord); only
  a passing proposal invites ✅ and carries the ``[proposal #N]`` tag the bot reacts to.
* ``approve`` (bot, agent_reader): SECURITY DEFINER functions approve only an open proposal that
  passed the replay; then ``commit_approved`` writes the file in a separate git worktree and
  commits locally. It refuses if the prompt changed since the proposal was made.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from agent.evals.replay import Verdict

PROPOSAL_TAG = re.compile(r"\[proposal #(\d+)\]")
BRANCH = "prompts/approved"
TARGET = "prompts/generator.md"
HEAD_DIAG = 1300  # diagnosis characters in the first message
DIFF_CHUNK = 1800
MAX_DIFF_PARTS = 4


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


def proposal_messages(pid: int, diagnosis: str, diff: str, verdict: Verdict) -> list[str]:
    """The #proposals post, split to fit Discord: the first message carries the tag, the
    summary and the ✅ invitation; the diff follows. Every part of a passing proposal carries
    the tag, so the owner's ✅ counts on any of them."""
    v = verdict.summary()
    t = v["target"]
    scores = f"{t}: {v['baseline'].get(t, 0):.0%} -> {v['candidate'].get(t, 0):.0%}"
    diag = diagnosis if len(diagnosis) <= HEAD_DIAG else diagnosis[:HEAD_DIAG] + " (...)"
    nl = "\n"
    if verdict.passed:
        head = (
            f"**Change proposal** [proposal #{pid}]{nl}{diag}{nl}{nl}Replay: {scores}; passed "
            "the regression rule. React ✅ to approve (commits locally on "
            "`prompts/approved`; you push) or ❌ to reject. Diff below."
        )
    else:
        head = (
            f"**Change proposal #{pid} blocked by the regression rule** (no action needed)"
            f"{nl}{diag}{nl}{nl}Replay: {scores}. Why: " + "; ".join(v["reasons"])
        )
    parts = [head]
    chunk: list[str] = []
    for raw in diff.splitlines():
        line = raw[:300]
        if sum(len(x) + 1 for x in chunk) + len(line) > DIFF_CHUNK:
            parts.append("```diff" + nl + nl.join(chunk) + nl + "```")
            chunk = []
        chunk.append(line)
    if chunk:
        parts.append("```diff" + nl + nl.join(chunk) + nl + "```")
    parts = parts[: 1 + MAX_DIFF_PARTS]
    if verdict.passed and len(parts) > 1:
        n = len(parts) - 1
        parts = [parts[0]] + [
            f"[proposal #{pid}] diff {i}/{n}" + nl + p for i, p in enumerate(parts[1:], 1)
        ]
    return parts


def post_proposal(
    outbox,
    reader_dsn: str,
    channel_id: str,
    pid: int,
    diagnosis: str,
    diff: str,
    verdict: Verdict,
    now: dt.datetime,
) -> str:
    """Post every part to #proposals and record each one, so the bot finds the owner's ✅ on
    whichever part it lands."""
    parts = proposal_messages(pid, diagnosis, diff, verdict)
    ids = [outbox.post("proposals", part) for part in parts]
    with psycopg.connect(reader_dsn) as reader:  # agent_reader may insert messages
        for mid, part in zip(ids, parts, strict=True):
            reader.execute(
                "INSERT INTO agent.messages (discord_id, channel_id, author, body, sent_at)"
                " VALUES (%s, %s, 'agent', %s, %s) ON CONFLICT (discord_id) DO NOTHING",
                (mid, channel_id, part, now),
            )
        reader.commit()
    return ids[0]


def proposal_from_message(text: str) -> int | None:
    m = PROPOSAL_TAG.search(text or "")
    return int(m[1]) if m else None


def _full_path_env() -> dict[str, str]:
    """The environment with the full Windows PATH (machine + user from the registry), so the
    repo's pre-commit hooks (gitleaks, ruff) are found even when this process was started with
    a short PATH (e.g. by Task Scheduler or a bare shell)."""
    env = dict(os.environ)
    if sys.platform == "win32":
        import winreg

        parts = [env.get("PATH", "")]
        for hive, key in (
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
            ),
            (winreg.HKEY_CURRENT_USER, "Environment"),
        ):
            try:
                with winreg.OpenKey(hive, key) as k:
                    parts.append(os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]))
            except OSError:
                continue
        env["PATH"] = os.pathsep.join(p for p in parts if p)
    return env


def _exe(name: str, env: dict[str, str]) -> str:
    """Resolve an executable on the *full* PATH: on Windows, subprocess looks the program up on
    this process's PATH, not the child's env, so a short PATH (Task Scheduler, an old shell)
    would miss tools installed later (gh)."""
    import shutil

    return shutil.which(name, path=env.get("PATH")) or name


def _git(repo: Path, *args: str) -> str:
    env = _full_path_env()
    res = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        [_exe("git", env), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env=env,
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
    base_branch: str = "HEAD",  # until phases merge into main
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
    already_written = current == new_text.encode("utf-8")  # a retry after a failed commit
    if not already_written and hashlib.sha256(current).hexdigest() != base_sha256:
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


def committed(repo: Path, pid: int) -> bool:
    """True if ``prompts/approved`` already has the commit for this proposal."""
    if not _git(repo, "branch", "--list", BRANCH):
        return False
    log = _git(repo, "log", BRANCH, "--format=%s", "-n", "200")
    return f"(proposal #{pid})" in log


def current_prompt_sha(repo: Path, worktree: Path, base_branch: str = "HEAD") -> str:
    """sha256 of the generator prompt an approval would replace: the prompts/approved worktree
    if it exists, else the base branch's committed file."""
    target = worktree / TARGET
    if (worktree / ".git").exists() and target.exists():
        data = target.read_bytes()
    elif _git(repo, "branch", "--list", BRANCH):
        data = _git_bytes(repo, "show", f"{BRANCH}:{TARGET}")
    else:
        data = _git_bytes(repo, "show", f"{base_branch}:{TARGET}")
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _git_bytes(repo: Path, *args: str) -> bytes:
    env = _full_path_env()
    res = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
        [_exe("git", env), *args],
        cwd=repo,
        capture_output=True,
        check=False,
        env=env,
    )
    if res.returncode != 0:
        raise GateError(f"git {args[0]} failed")
    return res.stdout


def reject(reader: psycopg.Connection, pid: int, now: dt.datetime) -> str | None:
    """Bot side of the owner's ❌ in #proposals: reject an open proposal. None when it was
    already decided (nothing to say)."""
    ok = reader.execute("SELECT agent.reject_proposal(%s, %s)", (pid, now)).fetchone()[0]
    reader.commit()
    if not ok:
        return None
    return f"❌ Proposal #{pid} rejected: the generator prompt stays as it is."


def approve(
    reader: psycopg.Connection,
    pid: int,
    now: dt.datetime,
    repo: Path,
    worktree: Path,
    base_branch: str = "HEAD",
    publish: Callable[[int, str, str], str] | None = None,
) -> str:
    """Bot side of ✅: approve (only if it passed the replay and still applies to the current
    prompt) and commit; then ``publish`` (open the PR, e-mail the owner). Returns the reply."""
    base = reader.execute("SELECT agent.open_proposal_base(%s)", (pid,)).fetchone()[0]
    if base is not None and base != current_prompt_sha(repo, worktree, base_branch):
        reader.execute("SELECT agent.supersede_proposal(%s, %s)", (pid, now))
        reader.commit()
        return (
            f"Proposal #{pid} is out of date: the generator prompt changed since it was "
            "made, so it was not approved (marked superseded). The judge proposes again "
            "against the current version."
        )
    ok = reader.execute("SELECT agent.approve_proposal(%s, %s)", (pid, now)).fetchone()[0]
    reader.commit()
    row = reader.execute("SELECT * FROM agent.approved_proposal_text(%s)", (pid,)).fetchone()
    if not ok and (row is None or committed(repo, pid)):
        return f"Proposal #{pid} can't be approved (already decided, or it didn't pass the replay)."
    # newly approved, or approved earlier but the local commit failed: (re)try the commit
    try:
        applied = commit_approved(repo, worktree, pid, row[0], row[1], row[2], base_branch)
    except GateError as e:
        return f"Proposal #{pid} approved, but not committed: {e}"
    head = (
        f"✅ Proposal #{pid} approved: generator {row[2]} committed on `{BRANCH}` "
        f"({applied.commit})."
    )
    if publish is None:
        return f"{head} Push it when ready: `git push origin {BRANCH}`; merging it makes it live."
    return f"{head} {publish(pid, row[2], applied.commit)}"


# ------------------------------------------------------------ pull request + notification


def _current_branch(repo: Path) -> str:
    return _git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def open_pr(
    repo: Path, pid: int, version: str, commit: str, diagnosis: str, base: str | None = None
) -> str:
    """Push ``prompts/approved`` and open (or reuse) its pull request with the GitHub CLI.
    Returns the PR URL. Base: ``base`` or the branch the repo has checked out."""
    base = base or _current_branch(repo)
    if base == BRANCH:
        raise GateError(f"can't open a PR from {BRANCH} into itself")
    _git(repo, "push", "origin", BRANCH)
    title = f"Approved prompt: generator {version} (proposal #{pid})"
    body = (
        f"Approved by the owner with ✅ in #proposals after passing the replay regression "
        f"rule.\n\n{diagnosis[:3000]}\n\nCommit {commit} on `{BRANCH}`; changes "
        f"`{TARGET}` only. Merging makes it live."
    )
    try:
        return (
            _gh(
                repo,
                "pr",
                "create",
                "--base",
                base,
                "--head",
                BRANCH,
                "--title",
                title,
                "--body",
                body,
            )
            .splitlines()[-1]
            .strip()
        )
    except GateError as e:
        if "already exists" not in str(e):
            raise
        return _gh(repo, "pr", "view", BRANCH, "--json", "url", "--jq", ".url").strip()


def _gh(repo: Path, *args: str) -> str:
    env = _full_path_env()
    try:
        res = subprocess.run(  # noqa: S603 - fixed argument lists, no shell
            [_exe("gh", env), *args],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env=env,
        )
    except FileNotFoundError:
        raise GateError("GitHub CLI (gh) is not installed") from None
    if res.returncode != 0:
        raise GateError(f"gh {args[0]} {args[1]} failed: {res.stderr.strip()[-300:]}")
    return res.stdout


def publisher(
    repo: Path, diagnosis_of: Callable[[int], str], notify=None
) -> Callable[[int, str, str], str]:
    """After an approved commit: open the PR, then e-mail the owner that it's ready.
    Either step failing leaves the commit in place and says what's missing."""

    def publish(pid: int, version: str, commit: str) -> str:
        try:
            url = open_pr(repo, pid, version, commit, diagnosis_of(pid))
        except GateError as e:
            return (
                f"PR not opened ({e}); push `{BRANCH}` and open it manually, or fix and "
                "react ✅ again."
            )
        note = f"PR ready for review: {url}"
        if notify is not None:
            try:
                notify(
                    f"PR ready for review: generator {version} (proposal #{pid})",
                    f"The approved prompt change is ready for review:\n{url}\n\n"
                    f"Proposal #{pid}, commit {commit} on {BRANCH}.",
                )
                note += " (e-mailed you)"
            except Exception as e:
                note += f" (e-mail not sent: {str(e)[:150]})"
        return note

    return publish
