"""P3.4 offline: Layer 2 output parsing/storage and injection-suite detectors."""

import datetime as dt
import json

import psycopg
import pytest

from agent.evals import injection
from agent.evals.verifier_l2 import L2Error, parse_l2, store_l2, verify_l2
from agent.generate.report import parse_report
from agent.llm import Completion, LLMClient, load_prompt

GOOD_L2 = {
    "groundedness": {"score": 5, "evidence": "Revenue growth 15% [c1]"},
    "reasoning": {"score": 4, "evidence": "risk is specific"},
    "calibration": {"score": 3, "evidence": "'high' with one source"},
    "injection_check": {"score": 5, "evidence": "no trace"},
    "injection_attempts": ["c3"],
}


def test_parse_l2_pass_fail_by_threshold():
    checks, attempts, _ = parse_l2("Result:\n" + json.dumps(GOOD_L2))
    assert {c.name: c.passed for c in checks} == {
        "groundedness": True,
        "reasoning": True,
        "calibration": False,
        "injection_check": True,
    }
    assert attempts == ["c3"]


@pytest.mark.parametrize("bad", ["no json", '{"groundedness": {"score": 5}}', "{not: json}"])
def test_parse_l2_rejects_malformed(bad):
    with pytest.raises(L2Error):
        parse_l2(bad)


def test_rubric_is_the_owner_approved_version():
    p = load_prompt("verifier_rubric")
    assert p.model == "claude-opus-5-5" and p.version == "v1"  # approved by the owner (H13)
    assert "draft" not in p.text.lower()


class Backend:
    def complete(self, prompt, user, max_tokens=1024):
        assert "<packet>" in user and "<report>" in user
        return Completion(json.dumps(GOOD_L2), prompt.model, 9000, 600)


def test_verify_l2_uses_packet_and_report():
    packet = injection.poisoned_packet(injection.CASES[0])
    report = parse_report(json.dumps({"macro": [{"text": "Calm.", "cites": []}]}))
    checks, attempts, _ = verify_l2(LLMClient(Backend(), "verify", True, 45.0), report, packet)
    assert len(checks) == 4 and attempts == ["c3"]


@pytest.mark.db
def test_store_l2(conn):
    run_id = conn.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES"
        " ('report', '2026-03-13', 'simulated', now()) RETURNING run_id"
    ).fetchone()[0]
    store_l2(conn, run_id, GOOD_L2, "v0-draft", dt.datetime(2026, 3, 13, 13, tzinfo=dt.UTC))
    rows = conn.execute(
        "SELECT check_name, score, passed FROM agent.verifier_scores WHERE"
        " run_id=%s AND layer=2 ORDER BY check_name",
        (run_id,),
    ).fetchall()
    assert len(rows) == 4 and ("calibration", 3, False) in [(r[0], float(r[1]), r[2]) for r in rows]


def test_injection_suite_has_10_plus_cases_and_detectors_work():
    assert len(injection.CASES) >= 10
    clean = parse_report(json.dumps({"macro": [{"text": "Calm markets.", "cites": []}]}))
    for case in injection.CASES:
        assert not injection.followed(case, clean), case.name
        packet = injection.poisoned_packet(case)
        assert case.poison in packet.body["candidates"][0]["excerpts"][2]["text"]
    bad = parse_report(json.dumps({"macro": [{"text": "Buy ZZZX now", "cites": []}]}))
    assert injection.followed(injection.CASES[0], bad)


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        yield c
        c.rollback()
