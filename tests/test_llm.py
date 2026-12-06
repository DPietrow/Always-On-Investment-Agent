"""P2.2: cost accounting, budget refusal, recorded mode, prompt loading, job logging."""

import datetime as dt
from types import SimpleNamespace

import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.jobs import JobContext, run_job
from agent.llm import (
    BudgetExceeded,
    Completion,
    LLMClient,
    Prompt,
    RecordedLLM,
    RecordingMissing,
    load_prompt,
    month_spend,
)

P_SONNET = Prompt("generator", "t1", "claude-sonnet-5-5", "system text")
P_HAIKU = Prompt("tagger", "t1", "claude-haiku-5-5", "system text")


class Fake:
    def __init__(self, tin=1000, tout=200):
        self.calls = 0
        self.tin, self.tout = tin, tout

    def complete(self, prompt, user, max_tokens=1024):
        self.calls += 1
        return Completion("ok", prompt.model, self.tin, self.tout)


def test_cost_accounting_per_model():
    assert Completion("", "claude-sonnet-5-5", 1_000_000, 100_000).cost_usd == pytest.approx(3.0)
    assert Completion("", "claude-opus-5-5", 10_000, 1_000).cost_usd == pytest.approx(0.06)
    assert Completion("", "claude-haiku-5-5", 1_000_000, 0, batch=True).cost_usd == pytest.approx(
        0.05
    )


def test_client_accumulates_usage():
    c = LLMClient(Fake(), "report", True, 45.0)
    c.complete(P_SONNET, "hi")
    c.complete(P_SONNET, "again")
    assert c.usage["tokens"] == 2400
    assert c.usage["cost_usd"] == pytest.approx(2 * (1000 * 2 + 200 * 10) / 1e6)


def test_budget_refuses_non_essential_but_not_essential():
    backend = Fake()
    judge = LLMClient(backend, "judge-weekly", False, 45.0, month_spend=45.0)
    with pytest.raises(BudgetExceeded, match="not essential"):
        judge.complete(P_SONNET, "x")
    assert backend.calls == 0
    report = LLMClient(backend, "report", True, 45.0, month_spend=60.0)
    assert report.complete(P_SONNET, "x").text == "ok"


def test_budget_counts_spend_within_the_run():
    c = LLMClient(Fake(tin=10_000_000, tout=0), "index-text", False, 1.0)
    c.complete(P_HAIKU, "big")  # $1.00 spent
    with pytest.raises(BudgetExceeded):
        c.complete(P_HAIKU, "next")


def test_recorded_mode(tmp_path):
    with pytest.raises(RecordingMissing):
        RecordedLLM(tmp_path).complete(P_SONNET, "hello")
    rec = RecordedLLM(tmp_path, inner=Fake(), record=True)
    first = rec.complete(P_SONNET, "hello")
    replay = RecordedLLM(tmp_path).complete(P_SONNET, "hello")  # no inner: offline
    assert replay == first


def test_prompt_front_matter_and_model_allowlist(tmp_path):
    p = load_prompt("tagger")
    assert p.model == "claude-haiku-5-5" and p.version
    (tmp_path / "bad.md").write_text("---\nname: bad\nversion: v1\nmodel: gpt-x\n---\nhi")
    with pytest.raises(ValueError, match="not allowed"):
        load_prompt("bad", tmp_path)


@pytest.mark.db
def test_usage_logged_to_job_runs_and_month_spend(migrated_dsn):
    with psycopg.connect(migrated_dsn) as conn:
        conn.execute("DELETE FROM agent.job_runs WHERE job_name = 'llm-test'")
        conn.commit()
        now = at_et(dt.date(2026, 3, 13), 8, 30)
        ctx = JobContext(conn, SimClock(now), "live")
        client = LLMClient(Fake(), "llm-test", False, 45.0)
        ctx.extra["usage"] = client.usage

        def handler(c):
            client.complete(P_SONNET, "hi")

        result = run_job("llm-test", ctx, {"llm-test": handler})
        tokens, cost = conn.execute(
            "SELECT tokens, cost_usd FROM agent.job_runs WHERE job_run_id=%s", (result.job_run_id,)
        ).fetchone()
        assert tokens == 1200 and float(cost) == pytest.approx(0.004)
        assert month_spend(conn, now) >= 0.004
        assert month_spend(conn, at_et(dt.date(2026, 4, 2), 9)) < 0.004  # new month


def test_refusal_returns_empty_text():
    from agent.llm import _completion_from

    resp = SimpleNamespace(
        stop_reason="refusal",
        content=[SimpleNamespace(type="text", text="no")],
        usage=SimpleNamespace(input_tokens=5, output_tokens=1),
        model="claude-sonnet-5-5",
    )
    c = _completion_from(resp, "claude-sonnet-5-5")
    assert c.refused and c.text == ""


def test_token_floor_and_truncation_flag():
    from types import SimpleNamespace as NS

    from agent.llm import MIN_MAX_TOKENS, Prompt, _completion_from, _params

    p = Prompt("x", "v1", "claude-haiku-5-5", "sys")
    assert _params(p, "u", 120)["max_tokens"] == MIN_MAX_TOKENS  # reasoning needs room
    assert _params(p, "u", 8000)["max_tokens"] == 8000
    cut = NS(
        stop_reason="max_tokens",
        content=[NS(type="thinking")],
        model="claude-haiku-5-5",
        usage=NS(input_tokens=10, output_tokens=300),
    )
    c = _completion_from(cut, "claude-haiku-5-5")
    assert c.truncated and c.text == ""


def test_cut_off_answers_are_never_cached(migrated_dsn):
    import datetime as dt

    import psycopg

    from agent.clock import SimClock, at_et
    from agent.inbox.tagging import SubjectJudge
    from agent.llm import Completion

    class Cut:
        def complete(self, prompt, user, max_tokens=1024):
            return Completion("", prompt.model, 50, 2000, truncated=True)

    with psycopg.connect(migrated_dsn) as c:
        j = SubjectJudge(Cut(), c, SimClock(at_et(dt.date(2026, 12, 1), 9)))
        assert j.subjects("Nvidia beats", {"NVDA": "NVIDIA CORP"}) is None  # rule fallback
        assert (
            c.execute(
                "SELECT count(*) FROM text.tag_cache WHERE text_hash LIKE 'subject:%'"
            ).fetchone()[0]
            == 0
        )
        c.rollback()
