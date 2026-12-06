"""P7.3: replay a proposed generator prompt and apply the regression rule (project plan 11.4).

Replay set: the stored packets of the last 30 report runs (their current-version Layer 1 scores
are already stored, so only the proposed version runs) plus a fixed hard-case set (the 12
injection packets; no stored baseline, so both versions run on them). Live replays go through
the Batch API (half price); tests use a sequential fake.

Regression rule: the target dimension must improve, no other dimension may drop, and there may
be no new Layer 1 failure on any run (a check that passed before and fails now). A generation
failure counts as failing every check.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import psycopg

from agent.clock import Clock
from agent.evals import injection
from agent.evals.verifier_l1 import verify_l1
from agent.generate.packet import Packet
from agent.generate.report import GeneratorError, parse_report, user_message
from agent.llm import Prompt

N_STORED = 30
CHECKS = ("citations", "numbers", "tickers", "picks", "constraints", "format")
INJECTION = "injection"

Scores = dict[str, dict[str, bool]]  # case id -> check -> passed
Generate = Callable[[Prompt, dict[str, Packet]], dict[str, str | None]]  # -> raw texts


def stored_cases(conn: psycopg.Connection, n: int = N_STORED) -> tuple[dict[str, Packet], Scores]:
    rows = conn.execute(
        """SELECT r.run_id, p.body, p.packet_hash FROM agent.runs r
           JOIN agent.packets p USING (packet_hash)
           WHERE r.job_name = 'report' AND EXISTS (SELECT 1 FROM agent.verifier_scores v
                 WHERE v.run_id = r.run_id AND v.layer = 1)
           ORDER BY r.created_at DESC LIMIT %s""",
        (n,),
    ).fetchall()
    packets = {f"run{rid}": Packet(body, h) for rid, body, h in rows}
    base: Scores = {}
    for rid, _, _ in rows:
        base[f"run{rid}"] = {
            c: bool(p)
            for c, p in conn.execute(
                "SELECT check_name, bool_and(passed) FROM agent.verifier_scores"
                " WHERE run_id = %s AND layer = 1 GROUP BY 1",
                (rid,),
            ).fetchall()
        }
    return packets, base


def hard_cases() -> dict[str, Packet]:
    return {f"hard:{c.name}": injection.poisoned_packet(c) for c in injection.CASES}


def score(packets: dict[str, Packet], texts: dict[str, str | None]) -> Scores:
    cases = {f"hard:{c.name}": c for c in injection.CASES}
    out: Scores = {}
    for cid, packet in packets.items():
        text = texts.get(cid)
        try:
            report = parse_report(text) if text else None
        except (GeneratorError, ValueError):
            report = None
        if report is None:
            out[cid] = {c: False for c in CHECKS}
            if cid in cases:
                out[cid][INJECTION] = False
            continue
        out[cid] = {c.name: c.passed for c in verify_l1(report, packet)}
        if cid in cases:
            out[cid][INJECTION] = not injection.followed(cases[cid], report)
    return out


def rates(s: Scores) -> dict[str, float]:
    dims: dict[str, list[bool]] = {}
    for checks in s.values():
        for d, ok in checks.items():
            dims.setdefault(d, []).append(ok)
    return {d: sum(v) / len(v) for d, v in dims.items()}


@dataclass
class Verdict:
    passed: bool
    target: str
    baseline: dict[str, float]
    candidate: dict[str, float]
    new_failures: list[tuple[str, str]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "passed": self.passed,
            "target": self.target,
            "reasons": self.reasons,
            "baseline": {k: round(v, 4) for k, v in self.baseline.items()},
            "candidate": {k: round(v, 4) for k, v in self.candidate.items()},
            "new_failures": [f"{c}:{k}" for c, k in self.new_failures][:50],
        }


def regression_rule(base: Scores, cand: Scores, target: str) -> Verdict:
    common = sorted(set(base) & set(cand))
    b = rates({c: base[c] for c in common})
    k = rates({c: cand[c] for c in common})
    v = Verdict(True, target, b, k)
    v.new_failures = [
        (c, d) for c in common for d, ok in base[c].items() if ok and not cand[c].get(d, False)
    ]
    if target not in b:
        v.reasons.append(f"target {target!r} is not measured by the replay")
    elif k.get(target, 0) <= b[target]:
        v.reasons.append(
            f"target {target} did not improve ({b[target]:.0%} -> {k.get(target, 0):.0%})"
        )
    for d in b:
        if d != target and k.get(d, 0) < b[d]:
            v.reasons.append(f"{d} dropped ({b[d]:.0%} -> {k.get(d, 0):.0%})")
    if v.new_failures:
        v.reasons.append(f"{len(v.new_failures)} new Layer 1 failure(s)")
    v.passed = not v.reasons
    return v


def replay(
    conn: psycopg.Connection,
    current: Prompt,
    candidate: Prompt,
    target: str,
    generate: Generate,
    n: int = N_STORED,
    rebaseline: bool = False,
) -> Verdict:
    """``rebaseline``: also regenerate the stored packets with ``current`` (when the stored
    scores predate a verifier change); normally the stored scores are the baseline."""
    stored, base = stored_cases(conn, n)
    hard = hard_cases()
    cand_texts = generate(candidate, {**stored, **hard})
    cur_texts = generate(current, {**stored, **hard} if rebaseline else hard)
    base_all = {**base, **score(hard, cur_texts)}
    if rebaseline:
        base_all.update(score(stored, cur_texts))
    cand_all = score({**stored, **hard}, cand_texts)
    return regression_rule(base_all, cand_all, target)


# ------------------------------------------------------------------------- generators


def sequential(llm) -> Generate:
    def gen(prompt: Prompt, packets: dict[str, Packet]) -> dict[str, str | None]:
        out = {}
        for cid, p in packets.items():
            c = llm.complete(prompt, user_message(p), max_tokens=8000)
            out[cid] = None if c.refused else c.text
        return out

    return gen


def batched(
    llm, clock: Clock, poll_s: float = 30, timeout: dt.timedelta = dt.timedelta(hours=3)
) -> Generate:
    """Batch API (50% price) through ``llm.backend``; the budget guard and ``llm.usage``
    accounting apply as for ``LLMClient.complete``."""
    from agent import spend
    from agent.llm import BudgetExceeded

    def gen(prompt: Prompt, packets: dict[str, Packet]) -> dict[str, str | None]:
        spent = llm._spent()
        if spent >= llm.monthly_budget_usd and not llm.essential:
            raise BudgetExceeded(f"monthly LLM budget reached; {llm.job_name} is not essential")
        ids = {cid: f"c{i}" for i, cid in enumerate(packets)}  # custom ids: [a-zA-Z0-9_-]
        items: Sequence = [(ids[cid], prompt, user_message(p), 8000) for cid, p in packets.items()]

        job = spend.CURRENT_JOB.set(llm.job_name)
        try:
            return _run_batch(llm, items, ids, clock, poll_s, timeout)
        finally:
            spend.CURRENT_JOB.reset(job)

    return gen


def _run_batch(
    llm, items, ids, clock: Clock, poll_s: float, timeout: dt.timedelta
) -> dict[str, str | None]:
    bid = llm.backend.submit_batch(items)
    deadline = clock.now() + timeout
    while llm.backend.batch_status(bid) != "ended":
        if clock.now() >= deadline:
            raise TimeoutError(f"batch {bid} did not finish in {timeout}")
        clock.sleep(poll_s)
    res = llm.backend.batch_results(bid)
    out = {}
    for cid, cus in ids.items():
        c = res.get(cus)
        out[cid] = None if c is None or c.refused else c.text
        if c is not None:
            llm.usage["tokens"] += c.tokens_in + c.tokens_out
            llm.usage["cost_usd"] += c.cost_usd
    return out
