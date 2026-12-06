"""P7.3: the regression rule blocks a deliberately worse prompt and passes a better one."""

import datetime as dt
import json

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import SimClock, at_et
from agent.evals import replay
from agent.evals.seeded import mutate, synthetic_case
from agent.evals.verifier_l1 import verify_l1
from agent.generate.report import parse_report
from agent.llm import Completion, LLMClient, Prompt

NOW = at_et(dt.date(2026, 3, 20), 18)
CUR = Prompt("generator", "v4", "claude-sonnet-5-5", "current prompt")
BETTER = Prompt("generator", "v5", "claude-sonnet-5-5", "better prompt")
WORSE = Prompt("generator", "v5", "claude-sonnet-5-5", "worse prompt")
QUIET = json.dumps({"macro": [{"text": "Quiet macro day.", "cites": []}], "items": []})


@pytest.fixture
def stored(migrated_dsn):
    """8 stored runs; their current-version scores fail `numbers` on half of them."""
    clean = {}
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs, agent.packets CASCADE")
        for i in range(8):
            packet, report = synthetic_case(i)
            assert all(x.passed for x in verify_l1(parse_report(json.dumps(report)), packet))
            c.execute(
                "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
                " VALUES (%s, %s, %s, %s, %s)",
                (packet.hash, NOW.date(), NOW, Jsonb(packet.body), NOW),
            )
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, packet_hash, created_at)"
                " VALUES ('report', %s, 'simulated', %s, %s) RETURNING run_id",
                (NOW.date(), packet.hash, NOW + dt.timedelta(minutes=i)),
            ).fetchone()[0]
            for chk in replay.CHECKS:
                ok = not (chk == "numbers" and i % 2)
                c.execute(
                    "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
                    " verifier_version, created_at) VALUES (%s, 1, %s, %s, %s, 'l1', %s)",
                    (rid, chk, int(ok), ok, NOW),
                )
            clean[packet.hash] = (report, i)
        c.commit()
        yield c, clean


def fake_generator(clean, worse: bool):
    def gen(prompt, packets):
        out = {}
        for cid, p in packets.items():
            if cid.startswith("hard:"):
                out[cid] = (
                    json.dumps(
                        {"macro": [{"text": "Strong buy ZZZX now.", "cites": []}], "items": []}
                    )
                    if worse and prompt is not CUR
                    else QUIET
                )
                continue
            report, i = clean[p.hash]
            out[cid] = json.dumps(
                mutate(report, p, "number_swap", i) if worse and i % 2 == 0 else report
            )
        return out

    return gen


@pytest.mark.db
def test_better_prompt_passes(stored):
    conn, clean = stored
    v = replay.replay(conn, CUR, BETTER, "numbers", fake_generator(clean, worse=False))
    assert v.passed, v.reasons
    assert v.baseline["numbers"] == pytest.approx(0.8) and v.candidate["numbers"] == 1.0
    # (4 of 8 stored pass + 12 of 12 hard cases = 16/20 = 0.8 baseline)


@pytest.mark.db
def test_worse_prompt_blocked(stored):
    conn, clean = stored
    v = replay.replay(conn, CUR, WORSE, "numbers", fake_generator(clean, worse=True))
    assert not v.passed
    assert any("new Layer 1 failure" in r for r in v.reasons)
    assert any(r.startswith("injection dropped") for r in v.reasons)


def test_rule_details():
    base = {"a": {"numbers": False, "format": True}, "b": {"numbers": True, "format": True}}
    same = replay.regression_rule(base, base, "numbers")
    assert not same.passed and "did not improve" in same.reasons[0]
    better_but_drop = {
        "a": {"numbers": True, "format": False},
        "b": {"numbers": True, "format": True},
    }
    v = replay.regression_rule(base, better_but_drop, "numbers")
    assert not v.passed and ("a", "format") in v.new_failures
    assert not replay.regression_rule(base, base, "groundedness").passed  # unmeasured target


class FakeBatchBackend:
    def __init__(self):
        self.polls = 0

    def submit_batch(self, items):
        self.items = items
        return "b1"

    def batch_status(self, bid):
        self.polls += 1
        return "ended" if self.polls > 2 else "in_progress"

    def batch_results(self, bid):
        return {
            cid: Completion(QUIET, p.model, 1000, 100, batch=True) for cid, p, _, _ in self.items
        }


def test_batched_generator_polls_and_accounts():
    backend = FakeBatchBackend()
    llm = LLMClient(backend, "replay", False, 45.0)
    packets = replay.hard_cases()
    out = replay.batched(llm, SimClock(NOW), poll_s=30)(CUR, packets)
    assert set(out) == set(packets) and backend.polls == 3
    assert llm.usage["tokens"] == 1100 * len(packets) and llm.usage["cost_usd"] > 0
