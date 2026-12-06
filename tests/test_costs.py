"""Spend ledger, budget guard from the ledger, weekly cost report and budget alerts."""

import datetime as dt
from types import SimpleNamespace as NS

import psycopg
import pytest

from agent import costs, runner, spend
from agent.clock import SimClock, at_et
from agent.llm import AnthropicLLM, BudgetExceeded, LLMClient, Prompt
from agent.outbox import FakeDiscord

pytestmark = pytest.mark.db
SUN = at_et(dt.date(2026, 3, 15), 20)
P = Prompt("judge", "v1", "claude-opus-5-5", "x")


class FakeAnthropic:
    """The real AnthropicLLM with a fake SDK client underneath (so the ledger hook runs)."""

    class _Messages:
        def create(self, **kw):
            return NS(
                stop_reason="end_turn",
                model=kw["model"],
                content=[NS(type="text", text="ok")],
                usage=NS(input_tokens=100_000, output_tokens=10_000),
            )

    def __init__(self):
        self.messages = self._Messages()
        self.beta = NS(messages=self._Messages())


@pytest.fixture
def ledger(migrated_dsn, role_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.llm_spend, agent.job_runs")
        c.commit()
    spend.enable(role_dsn("evaluator"))
    yield role_dsn("evaluator")
    spend.disable()


def _rows(dsn):
    with psycopg.connect(dsn) as c:
        return c.execute(
            "SELECT job_name, model, tokens_in, cost_usd FROM agent.llm_spend"
        ).fetchall()


def test_every_real_call_is_recorded_with_its_job(ledger):
    llm = LLMClient(AnthropicLLM(client=FakeAnthropic()), "judge-weekly", False, 45.0)
    llm.complete(P, "hi")
    rows = _rows(ledger)
    assert len(rows) == 1 and rows[0][0] == "judge-weekly" and rows[0][2] == 100_000
    assert float(rows[0][3]) == pytest.approx(llm.usage["cost_usd"], abs=1e-6)


def test_budget_guard_reads_the_ledger(ledger):
    spend.record("claude-opus-5-5", 1, 1, 44.99, job="earlier")
    llm = LLMClient(AnthropicLLM(client=FakeAnthropic()), "judge-weekly", False, 45.0)
    llm.complete(P, "one more call is still under the cap")
    with pytest.raises(BudgetExceeded):
        llm.complete(P, "now over")
    essential = LLMClient(AnthropicLLM(client=FakeAnthropic()), "report", True, 45.0)
    essential.complete(P, "the report always runs")


def test_summary_and_alerts(ledger):
    for days_ago, job, model, cost in (
        (1, "report", "claude-sonnet-5-5", 2.0),
        (3, "judge-weekly", "claude-opus-5-5", 20.0),
        (10, "report", "claude-sonnet-5-5", 1.0),
    ):
        spend.record(model, 1, 1, cost, at=SUN - dt.timedelta(days=days_ago), job=job)
    with psycopg.connect(ledger) as c:
        s = costs.summary(c, SUN - dt.timedelta(days=7), SUN, 45.0)
    assert s.total == pytest.approx(22.0) and s.month_to_date == pytest.approx(23.0)
    assert [j for j, _, _ in s.by_job] == ["judge-weekly", "report"]
    text = costs.render(s)
    assert "$22.00 over 2 call(s)" in text and "Month to date: $23.00 of $45 (51%)" in text
    assert costs.crossed(23.0, 45.0, set()) == [0.5]
    assert costs.crossed(40.0, 45.0, {0.5}) == [0.8]
    wm = costs.watermark(SUN, {0.5, 0.8})
    assert costs.parse_alerted(wm, SUN) == {0.5, 0.8}
    assert costs.parse_alerted(wm, at_et(dt.date(2026, 4, 1), 20)) == set()  # new month


def test_cost_report_job_alerts_once_and_summarizes_sundays(ledger, role_dsn):
    spend.record("claude-opus-5-5", 1, 1, 25.0, at=SUN - dt.timedelta(days=2), job="judge")
    fake, mails = FakeDiscord(), []
    cfg = NS(llm=NS(monthly_budget_usd=45.0))

    def rt(at):
        r = runner.Runtime(cfg, "test", SimClock(at), role_dsn, outbox_factory=lambda: fake)
        r.extra["notify"] = lambda subject, body: mails.append(subject)
        return r

    assert runner.dispatch("cost-report", rt(SUN), force=True) == "success"
    assert mails == ["LLM budget alert", "Weekly LLM cost report"]  # 56% + Sunday summary
    assert any("56% of the $45 budget (passed the 50% mark)" in t for _, t in fake.posts)
    runner.dispatch("cost-report", rt(SUN + dt.timedelta(days=1)), force=True)  # Monday
    assert mails == ["LLM budget alert", "Weekly LLM cost report"]  # no repeat, no summary
