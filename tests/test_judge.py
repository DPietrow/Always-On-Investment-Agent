"""P7.2: judge input (failure patterns), edit validation, storage (fake model)."""

import datetime as dt
import json
import shutil

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.evals import judge
from agent.llm import PROMPTS_DIR, Completion, LLMClient

NOW = at_et(dt.date(2026, 3, 15), 18)


def seed(conn, n_runs=8, failing=(1, 2, 4, 5, 7)):
    conn.execute("TRUNCATE agent.runs, agent.change_proposals, agent.human_labels CASCADE")
    runs = []
    for i in range(n_runs):
        at = NOW - dt.timedelta(days=6) + dt.timedelta(hours=12 * i)
        rid = conn.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
            " ('report', %s, 'simulated', %s) RETURNING run_id",
            (at.date(), at),
        ).fetchone()[0]
        runs.append(rid)
        bad = i in failing
        conn.execute(
            "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
            " evidence, verifier_version, created_at) VALUES (%s, 1, 'numbers', %s, %s, %s,"
            " 'l1-v1', %s)",
            (
                rid,
                0 if bad else 1,
                not bad,
                Jsonb({"detail": f"not supported by the packet: [{1.5 + i}, {2.25 * i}]"}),
                at,
            ),
        )
    conn.execute(
        "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed, evidence,"
        " verifier_version, created_at) VALUES (%s, 1, 'format', 0, false, %s, 'l1-v1', %s)",
        (runs[0], Jsonb({"detail": "too long"}), NOW),
    )
    conn.commit()
    return runs


@pytest.mark.db
def test_patterns_group_by_normalized_detail(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        runs = seed(c)
        pats = judge.failure_patterns(c, NOW - dt.timedelta(days=7))
    top = pats[0]
    assert top["check"] == "numbers" and top["n_runs"] == 5 and top["of_runs"] == 8
    assert top["runs"] == [runs[i] for i in (1, 2, 4, 5, 7)]
    assert top["pattern"] == "not supported by the packet: [...]"
    assert any(p.get("check") == "format" and p["n_runs"] == 1 for p in pats)


def _prompts(tmp_path):
    d = tmp_path / "prompts"
    shutil.copytree(PROMPTS_DIR, d)
    return d


def test_edits_validated(tmp_path):
    d = _prompts(tmp_path)
    good = {
        "pattern": "computed numbers",
        "diagnosis": "x",
        "failing_runs": [1],
        "target": "numbers",
        "expected_improvement": "fewer",
        "possible_regressions": "none",
        "edits": [{"find": "Be concise.", "replace": "Be concise. Never compute numbers."}],
    }
    p = judge.build_proposal(good, d)
    assert "+Be concise. Never compute numbers." in p.diff or "Never compute numbers" in p.diff
    assert "-version: v10" in p.diff and "+version: v11" in p.diff
    for bad_edit in (
        {"find": "nonexistent text", "replace": "y"},
        {"find": "the", "replace": "y"},  # occurs many times
        {"find": "Be concise.", "replace": "Raise beta_cap to 2."},  # policy
        {"find": "Be concise.", "replace": "Edit verifier_rubric.md too."},  # rubric
    ):
        with pytest.raises(judge.ProposalError):
            judge.build_proposal({**good, "edits": [bad_edit]}, d)
    with pytest.raises(judge.ProposalError):
        judge.build_proposal({**good, "edits": [good["edits"][0]] * 4}, d)


class FakeOpus:
    def __init__(self, payload):
        self.payload, self.seen = payload, None

    def complete(self, prompt, user, max_tokens=1024):
        self.seen = (prompt.name, prompt.model, user)
        return Completion(json.dumps(self.payload), prompt.model, 3000, 400)


@pytest.mark.db
def test_run_judge_stores_proposal(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        runs = seed(c)
        fake = FakeOpus(
            {
                "proposal": {
                    "pattern": "self-computed numbers",
                    "diagnosis": "The writer computes differences.",
                    "failing_runs": runs[1:3],
                    "target": "numbers",
                    "edits": [
                        {"find": "Be concise.", "replace": "Be concise. Quote numbers only."}
                    ],
                    "expected_improvement": "numbers check passes",
                    "possible_regressions": "slightly less analysis",
                }
            }
        )
        pid, _, note = judge.run_judge(c, LLMClient(fake, "judge", True, 45.0), NOW)
        assert note == "proposed" and fake.seen[:2] == ("judge", "claude-opus-5-5")
        assert "not supported by the packet" in fake.seen[2]  # the pattern reached the judge
        row = c.execute(
            "SELECT status, diagnosis, diff FROM agent.change_proposals WHERE proposal_id = %s",
            (pid,),
        ).fetchone()
        assert row[0] == "proposed" and "self-computed numbers" in row[1]
        assert f"run {runs[1]}" in row[1] and "Quote numbers only" in row[2]


@pytest.mark.db
def test_no_recurring_pattern_no_llm_call(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        seed(c, failing=(1,))
        fake = FakeOpus({"proposal": None, "reason": "x"})
        assert judge.run_judge(c, LLMClient(fake, "judge", True, 45.0), NOW)[0] is None
        assert fake.seen is None
