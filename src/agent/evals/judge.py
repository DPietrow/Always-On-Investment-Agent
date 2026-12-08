"""P7.2: the weekly judge (project plan 11.3).

Deterministic code prepares the input (failure patterns, owner labels, adoption, aggregated
outcomes, the current generator prompt); Opus proposes at most one change as exact find/replace
edits to ``prompts/generator.md``. Code validates the edits (each ``find`` occurs exactly once;
only the generator prompt; never the rubric or the policy), renders a unified diff and stores a
``proposed`` row in ``agent.change_proposals``. Nothing changes until the gate and the owner.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from agent.llm import PROMPTS_DIR, LLMClient, load_prompt

TARGET_FILE = "prompts/generator.md"
MIN_RUNS_PER_PATTERN = 3
MAX_EDITS = 3
FORBIDDEN_IN_EDITS = re.compile(r"verifier_rubric|beta_cap|vol_cap|single_stock_cap|taxable", re.I)


class ProposalError(ValueError):
    pass


def _normalize(detail: str) -> str:
    """Group failures that differ only in the numbers/tickers involved."""
    d = re.sub(r"\[[^\]]*\]", "[...]", detail or "")
    d = re.sub(r"\b\d+(\.\d+)?\b", "N", d)
    d = re.sub(r"\b[A-Z]{2,5}\b", "TICKER", d)
    return d[:160]


def _sentence_with(report_text: str, detail: str) -> str | None:
    """The report sentence containing the first value named in a failure detail (context for
    the judge; report text is our own output, not fetched data)."""
    m = re.search(r"\[([^\],]+)", detail)
    if not m:
        return None
    raw = m[1].strip().rstrip("0").rstrip(".")
    for sent in re.split(r"(?<=[.!?])\s+|\n", report_text):
        if raw and raw in sent:
            return sent.strip()[:240]
    return None


def failure_patterns(conn: psycopg.Connection, since: dt.datetime) -> list[dict]:
    rows = conn.execute(
        """SELECT v.check_name, v.evidence->>'detail', v.run_id, r.report_text
           FROM agent.verifier_scores v JOIN agent.runs r USING (run_id)
           WHERE v.layer = 1 AND NOT v.passed AND r.created_at >= %s AND r.job_name = 'report'
           ORDER BY v.run_id""",
        (since,),
    ).fetchall()
    groups: dict[tuple, set] = defaultdict(set)
    examples: dict[tuple, str] = {}
    sentences: dict[tuple, list[str]] = defaultdict(list)
    for check, detail, run, text in rows:
        key = (check, _normalize(detail))
        groups[key].add(run)
        examples.setdefault(key, (detail or "")[:200])
        line = _sentence_with(text or "", detail or "")
        if line and len(sentences[key]) < 3:
            sentences[key].append(line)
    total_runs = conn.execute(
        "SELECT count(*) FROM agent.runs WHERE job_name = 'report' AND created_at >= %s", (since,)
    ).fetchone()[0]
    out = [
        {
            "check": k[0],
            "pattern": k[1],
            "example": examples[k],
            "report_sentences": sentences[k],
            "runs": sorted(v),
            "n_runs": len(v),
            "of_runs": total_runs,
        }
        for k, v in groups.items()
    ]
    out.sort(key=lambda p: -p["n_runs"])
    l2 = conn.execute(
        """SELECT v.check_name, round(avg(v.score)::numeric, 3), count(*)
           FROM agent.verifier_scores v JOIN agent.runs r USING (run_id)
           WHERE v.layer = 2 AND r.created_at >= %s GROUP BY 1 ORDER BY 1""",
        (since,),
    ).fetchall()
    out += [{"layer2_dimension": d, "mean_score": float(m), "n": n} for d, m, n in l2]
    return out


def gather(conn: psycopg.Connection, now: dt.datetime, days: int = 7) -> dict:
    since = now - dt.timedelta(days=days)
    # one rating per report: the owner's latest (a report posts in parts; each can be rated)
    labels = conn.execute(
        """SELECT DISTINCT ON (run_id) reaction, note FROM agent.human_labels
           WHERE labeled_at >= %s ORDER BY run_id, labeled_at DESC, label_id DESC""",
        (since,),
    ).fetchall()
    notes = conn.execute(
        "SELECT note FROM agent.human_labels WHERE labeled_at >= %s AND note <> ''"
        " ORDER BY labeled_at",
        (since,),
    ).fetchall()
    adoption = dict(
        conn.execute("SELECT label, count(*) FROM agent.adoption GROUP BY 1").fetchall()
    )
    outcomes = [
        {"prompt_version": v, "horizon": h, "n": n, "mean_excess_vs_spy": float(m)}
        for v, h, n, m in conn.execute(
            """SELECT r.prompt_version, o.horizon, count(*), avg(o.excess)
               FROM agent.outcomes o JOIN agent.recommendations r USING (rec_id)
               WHERE o.benchmark = 'SPY' GROUP BY 1, 2 ORDER BY 1, 2"""
        ).fetchall()
    ]
    return {
        "window": {"from": since.isoformat(), "to": now.isoformat()},
        "patterns": failure_patterns(conn, since),
        "owner_labels": {
            "counts": dict(Counter(r for r, _ in labels)),
            "notes": [n[:200] for (n,) in notes][:20],
        },
        "adoption": adoption,
        "outcomes": outcomes,
        "generator_prompt": load_prompt("generator").text,
    }


@dataclass
class Proposal:
    pattern: str
    diagnosis: str
    failing_runs: list[int]
    target: str
    edits: list[dict]
    expected_improvement: str
    possible_regressions: str
    diff: str = ""
    new_text: str = ""
    base_sha256: str = ""
    new_version: str = ""


def _bump(version: str) -> str:
    m = re.match(r"^v(\d+)$", version)
    return f"v{int(m[1]) + 1}" if m else version + "-next"


def apply_edits(file_text: str, edits: list[dict]) -> str:
    if not 1 <= len(edits) <= MAX_EDITS:
        raise ProposalError(f"need 1-{MAX_EDITS} edits")
    out = file_text
    for e in edits:
        find, rep = e.get("find") or "", e.get("replace")
        if rep is None or not find.strip():
            raise ProposalError("each edit needs find and replace")
        if FORBIDDEN_IN_EDITS.search(rep) and not FORBIDDEN_IN_EDITS.search(find):
            raise ProposalError("edits may not touch the rubric or investment-policy settings")
        if out.count(find) != 1:
            raise ProposalError(f"find text must occur exactly once (found {out.count(find)})")
        out = out.replace(find, rep, 1)
    return out


def build_proposal(raw: dict, prompts_dir: Path = PROMPTS_DIR) -> Proposal:
    p = Proposal(
        str(raw["pattern"])[:120],
        str(raw["diagnosis"])[:2000],
        [int(x) for x in raw.get("failing_runs") or []][:50],
        str(raw.get("target", ""))[:80],
        list(raw["edits"]),
        str(raw.get("expected_improvement", ""))[:600],
        str(raw.get("possible_regressions", ""))[:600],
    )
    path = prompts_dir / "generator.md"
    old = path.read_text(encoding="utf-8")
    body_start = old.index("---", 3) + 3  # edits apply to the prompt body, not front matter
    new_body = apply_edits(old[body_start:], p.edits)
    version = load_prompt("generator", prompts_dir).version
    head = old[:body_start].replace(f"version: {version}", f"version: {_bump(version)}", 1)
    p.new_text = head + new_body
    p.new_version = _bump(version)
    p.base_sha256 = hashlib.sha256(old.encode()).hexdigest()
    p.diff = "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            p.new_text.splitlines(keepends=True),
            fromfile=f"a/{TARGET_FILE}",
            tofile=f"b/{TARGET_FILE}",
        )
    )
    return p


def parse(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ProposalError("judge output has no JSON object")
    data = json.loads(m[0])
    return data.get("proposal")


def run_judge(
    conn: psycopg.Connection, llm: LLMClient, now: dt.datetime, days: int = 7
) -> tuple[int | None, Proposal | None, str]:
    """Returns (proposal_id, proposal, note). Stores the proposal as ``proposed``."""
    data = gather(conn, now, days)
    recurring = [p for p in data["patterns"] if p.get("n_runs", 0) >= MIN_RUNS_PER_PATTERN]
    if not recurring and not data["owner_labels"]["notes"]:
        return None, None, "no recurring failure pattern this week"
    prompt = load_prompt("judge")
    out = llm.complete(
        prompt, "<data>\n" + json.dumps(data, default=str) + "\n</data>", max_tokens=4000
    )
    raw = parse(out.text)
    if raw is None:
        return None, None, "judge returned no proposal"
    prop = build_proposal(raw)
    diagnosis = (
        f"**{prop.pattern}**\n{prop.diagnosis}\n\nFailing runs: "
        + ", ".join(f"run {r}" for r in prop.failing_runs)
        + f"\nTarget: {prop.target}\nExpected: {prop.expected_improvement}"
        + f"\nPossible regressions: {prop.possible_regressions}"
    )
    pid = conn.execute(
        "INSERT INTO agent.change_proposals (diagnosis, diff, replay_results, status, created_at)"
        " VALUES (%s, %s, %s, 'proposed', %s) RETURNING proposal_id",
        (
            diagnosis,
            prop.diff,
            Jsonb(
                {
                    "pattern": prop.pattern,
                    "target": prop.target,
                    "failing_runs": prop.failing_runs,
                    "new_text": prop.new_text,
                    "new_version": prop.new_version,
                    "base_sha256": prop.base_sha256,
                }
            ),
            now,
        ),
    ).fetchone()[0]
    conn.commit()
    return pid, prop, "proposed"
