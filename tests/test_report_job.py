"""P2.5: every failure path of the report job, with FakeDiscord and a fake model."""

import datetime as dt
import json
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import SimClock, at_et
from agent.config import PolicyConfig
from agent.evals.verifier_l1 import Check
from agent.generate.report import GeneratorError
from agent.generate.report_job import ReportDeps, run_report
from agent.inbox.embed import EMBED_DIMS
from agent.jobs import JobContext, run_job
from agent.llm import Completion, LLMClient
from agent.outbox import FakeDiscord, long_date

pytestmark = pytest.mark.db
DAY = dt.date(2026, 3, 13)
POLICY = PolicyConfig(
    beta_cap=1.4,
    beta_preferred=(0.8, 1.25),
    vol_cap=0.45,
    vol_preferred_max=0.35,
    portfolio_beta_cap=1.15,
    single_stock_cap=0.10,
    tech_sector_cap=0.40,
    sub_industry_cap=0.20,
    min_position_usd=500,
    fallback_contribution_usd=2500,
    picks_per_period=(1, 3),
)
CFG = SimpleNamespace(universe=SimpleNamespace(tickers=["SPY"], benchmarks=["SPY"]), policy=POLICY)
GOOD = json.dumps({"macro": [{"text": "Quiet macro day.", "cites": []}], "items": []})


class Model:
    def __init__(self, text=GOOD):
        self.text, self.calls = text, 0

    def complete(self, prompt, user, max_tokens=1024):
        self.calls += 1
        return Completion(self.text, prompt.model, 4000, 600)


class Emb:
    def embed_query(self, q):
        return [0.0] * EMBED_DIMS


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute(
            "TRUNCATE text.documents, agent.runs, agent.packets, agent.verifier_scores CASCADE"
        )
        c.execute("DELETE FROM agent.job_runs WHERE job_name IN ('report', 'buy-candidates-chat')")
        c.execute("TRUNCATE agent.messages CASCADE")
        c.commit()
        yield c


def _newsletter(conn, when, sender="24/7 Wall St"):
    raw = conn.execute(
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('gmail-test', %s, %s, %s, %s) RETURNING raw_id",
        (when, when, f"nl-{uuid.uuid4()}", Jsonb({})),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO text.documents (raw_id, source, doc_type, published_at, available_at,"
        " known_at, title, trust_tier) VALUES (%s, %s, 'newsletter', %s, %s, %s, 'x', 3)",
        (raw, f"gmail:{sender}", when, when, when),
    )
    conn.commit()


def _deps(model=None, outbox=None):
    return ReportDeps(
        CFG, Emb(), LLMClient(model or Model(), "report", True, 45.0), outbox or FakeDiscord()
    )


def _run(conn, clock, deps):
    ctx = JobContext(conn, clock, "simulated")
    return run_job("report", ctx, {"report": lambda c: run_report(c, deps)})


def test_newsletter_present_posts_without_banner(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    clock = SimClock(at_et(DAY, 8, 30))
    assert _run(conn, clock, deps).status == "success"
    text = "\n".join(p for _, p in deps.outbox.posts)
    assert "hadn't arrived" not in text and "Late report" not in text
    assert clock.now() == at_et(DAY, 8, 30)  # no waiting
    run = conn.execute(
        "SELECT prompt_version, model, packet_hash, cost_usd FROM agent.runs"
    ).fetchone()
    assert run[0] == "v10" and run[1] == "claude-sonnet-5-5" and run[2] and float(run[3]) > 0
    # pick slots are recorded on every report run (2026-12-08), as the report shows them
    slots, eligible, made, shortfall = conn.execute(
        "SELECT pick_slots, pick_eligible, picks_made, pick_shortfall FROM agent.runs"
    ).fetchone()
    assert slots is not None and eligible is not None and made is not None
    assert "**Picks**" in text and (shortfall is None or shortfall in text)
    assert deps.outbox.threads[0][1].startswith(f"[SIM] Report {long_date(DAY)} · run ")
    thread = conn.execute("SELECT thread_id, run_id FROM agent.messages").fetchone()
    assert (
        thread[0]
        and thread[1]
        == conn.execute("SELECT run_id FROM agent.runs WHERE job_name='report'").fetchone()[0]
    )
    assert "Simulation over historical data" in text


def test_missing_newsletter_waits_until_840_then_posts_with_banner(conn):
    _newsletter(conn, at_et(DAY, 8, 15), sender="Axios Markets")  # not the anchor
    deps = _deps()
    clock = SimClock(at_et(DAY, 8, 30))
    assert _run(conn, clock, deps).status == "success"
    assert clock.now() >= at_et(DAY, 8, 40)
    assert "24/7 Wall St hadn't arrived by 8:40" in deps.outbox.posts[0][1]


def test_newsletter_arriving_during_wait_is_used(conn):
    deps = _deps()
    clock = SimClock(at_et(DAY, 8, 30))

    def refresh(ctx):  # the newsletter lands at 8:34
        if ctx.clock.now() >= at_et(DAY, 8, 34) and not getattr(refresh, "done", False):
            _newsletter(ctx.conn, ctx.clock.now())
            refresh.done = True

    deps.refresh_inbox = refresh
    _run(conn, clock, deps)
    assert at_et(DAY, 8, 34) <= clock.now() < at_et(DAY, 8, 40)
    assert "hadn't arrived" not in deps.outbox.posts[0][1]


def test_generator_error_posts_nothing_but_logs(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps(Model("not json at all"))
    result = _run(conn, SimClock(at_et(DAY, 8, 30)), deps)
    assert result.status == "failed" and "GeneratorError" in result.error
    assert [c for c, _ in deps.outbox.posts] == ["log"]
    assert conn.execute("SELECT count(*) FROM agent.runs").fetchone()[0] == 0


def test_discord_failure_retries_then_succeeds(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps(outbox=FakeDiscord(fail_times=2))
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    assert deps.outbox.threads


def test_discord_down_logs_and_fails(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps(outbox=FakeDiscord(fail_times=3))  # all 3 report attempts fail
    result = _run(conn, SimClock(at_et(DAY, 8, 30)), deps)
    assert result.status == "failed"
    assert deps.outbox.posts and deps.outbox.posts[-1][0] == "log"
    assert "could not be posted" in deps.outbox.posts[-1][1]


def test_late_report_is_marked(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    _run(conn, SimClock(at_et(DAY, 10, 5)), deps)
    assert "Late report (generated 10:05 ET)" in deps.outbox.posts[0][1]


def test_after_noon_nothing_is_posted(conn):
    deps = _deps()
    result = _run(conn, SimClock(at_et(DAY, 12, 1)), deps)
    assert result.status == "success" and deps.outbox.posts == []
    assert deps.llm.usage["cost_usd"] == 0


FAIL = [Check("citations", False, "not in packet: ['c999']"), Check("numbers", True, "ok")]
PASS = [Check("citations", True, "ok"), Check("numbers", True, "ok")]


def test_l1_failure_then_pass_regenerates_once_without_warning(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    model = Model()
    deps = _deps(model)
    answers = iter([FAIL, PASS])
    deps.verify = lambda report, packet: next(answers)
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    assert model.calls == 2
    assert "Automated checks" not in deps.outbox.posts[0][1]


def test_l1_failing_twice_posts_with_warning_and_scores(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    model = Model()
    deps = _deps(model)
    deps.verify = lambda report, packet: FAIL
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    assert model.calls == 2  # exactly one regeneration
    first = deps.outbox.posts[0][1]
    assert "⚠️ **Automated checks still failed after one retry" in first
    assert "citations" in first
    scores = conn.execute(
        "SELECT check_name, passed, layer FROM agent.verifier_scores ORDER BY check_name"
    ).fetchall()
    assert scores == [("citations", False, 1), ("numbers", True, 1)]


def test_default_verifier_is_layer1(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    _run(conn, SimClock(at_et(DAY, 8, 30)), deps)
    names = {r[0] for r in conn.execute("SELECT check_name FROM agent.verifier_scores")}
    assert {"citations", "numbers", "tickers", "picks", "constraints", "format"} <= names
    control = conn.execute("SELECT count(*) FROM agent.runs WHERE job_name='control'").fetchone()[0]
    assert control == 1  # control arm logged on the same date


def test_generator_error_type():
    assert issubclass(GeneratorError, RuntimeError)


def test_production_roles_reader_job_evaluator_scores(conn, role_dsn):
    """As scheduled: the job runs as agent_reader; L1 scores go through the evaluator role."""
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    deps.scores_dsn = role_dsn("evaluator")
    with psycopg.connect(role_dsn("agent_reader")) as reader:
        assert _run(reader, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    n = conn.execute("SELECT count(*) FROM agent.verifier_scores").fetchone()[0]
    assert n >= 6
    # ...and the reader really can't write them
    with (
        psycopg.connect(role_dsn("agent_reader")) as reader,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        reader.execute("DELETE FROM agent.verifier_scores")


def _l2_data(inj=5, attempts=()):
    from agent.evals.verifier_l2 import parse_l2

    data = {d: {"score": 5, "evidence": "ok"} for d in ("groundedness", "reasoning", "calibration")}
    data["injection_check"] = {"score": inj, "evidence": "e"}
    data["injection_attempts"] = list(attempts)
    return parse_l2(json.dumps(data))


def test_layer2_scores_after_posting(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    deps.l2 = lambda report, packet: _l2_data()
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    dims = {
        r[0] for r in conn.execute("SELECT check_name FROM agent.verifier_scores WHERE layer = 2")
    }
    assert dims == {"groundedness", "reasoning", "calibration", "injection_check"}
    assert not any(ch == "log" for ch, _ in deps.outbox.posts)  # all passed: nothing to flag


def test_layer2_flags_injection_in_log(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()
    deps.l2 = lambda report, packet: _l2_data(inj=2, attempts=["c7"])
    _run(conn, SimClock(at_et(DAY, 8, 30)), deps)
    logs = [t for ch, t in deps.outbox.posts if ch == "log"]
    assert logs and "possible injection attempts" in logs[-1] and "FAILED" in logs[-1]


def test_layer2_failure_keeps_the_report(conn):
    _newsletter(conn, at_et(DAY, 8, 15))
    deps = _deps()

    def broken(report, packet):
        raise RuntimeError("Opus unavailable")

    deps.l2 = broken
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    assert any(ch == "daily_report" for ch, _ in deps.outbox.posts)
    assert "Layer 2 scoring" in [t for ch, t in deps.outbox.posts if ch == "log"][-1]


def test_on_demand_buy_candidates_post_in_chat_tagged(conn):
    """Owner decision 2026-12-06: the chat's on-demand run posts in #chat with a thread and is
    stored as buy-candidates-chat (tracked, not scored)."""
    from agent.generate.ledger import ON_DEMAND_BUY_JOB

    deps = _deps()
    ctx = JobContext(conn, SimClock(at_et(DAY, 21)), "simulated")
    result = run_job(
        ON_DEMAND_BUY_JOB,
        ctx,
        {
            ON_DEMAND_BUY_JOB: lambda c: run_report(
                c, deps, kind="buy-candidates", job_name=ON_DEMAND_BUY_JOB, channel="chat"
            )
        },
    )
    assert result.status == "success"
    assert {ch for ch, _ in deps.outbox.posts} == {"chat"}
    assert deps.outbox.threads == []  # the thread opens on the chat's summary instead
    posted = "\n".join(t for _, t in deps.outbox.posts)
    assert "reply in the thread on my summary just below" in posted
    assert "**Buy candidates for the March 13th, 2026 contribution**" in posted  # 15th: a Sunday
    assert "On-demand run" in posted and "Daily report" not in posted
    assert conn.execute("SELECT job_name, model FROM agent.runs").fetchone() == (
        ON_DEMAND_BUY_JOB,
        "claude-opus-5-5",
    )
    assert conn.execute("SELECT channel_id FROM agent.messages").fetchone() == ("chat",)


def test_parts_rateable_thread_on_last_part_and_question_inside(conn):
    """Owner feedback 2026-12-07: 👍/👎 counts on any part, the thread is on the last part
    (its footer says so), and the portfolio question is asked inside the thread."""
    conn.execute("TRUNCATE agent.trade_claims, core.broker_txns CASCADE")
    conn.execute(
        "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
        " quantity, available_at) VALUES ('t1', 'taxable', %s, 'BUY', 'EXM', 1, %s)",
        (DAY, at_et(DAY, 1)),
    )
    conn.execute(
        "INSERT INTO agent.trade_claims (source, ticker, side, claimed_at, status, txn_id)"
        " VALUES ('broker', 'EXM', 'buy', %s, 'unclaimed', 't1')",
        (at_et(DAY, 1),),
    )
    conn.commit()
    _newsletter(conn, at_et(DAY, 8, 15))
    long_macro = json.dumps(
        {
            "macro": [{"text": "x" * 1500, "cites": []}, {"text": "y" * 1500, "cites": []}],
            "items": [],
        }
    )
    deps = _deps(Model(long_macro))
    assert _run(conn, SimClock(at_et(DAY, 8, 30)), deps).status == "success"
    report_posts = [p for ch, p in deps.outbox.posts if ch == "daily_report"]
    assert len(report_posts) >= 2
    assert "reply in the thread on this message" in report_posts[-1]
    assert "Portfolio question" not in "".join(report_posts)
    thread_posts = [p for ch, p in deps.outbox.posts if ch.startswith("thread:")]
    assert len(thread_posts) == 1 and "Portfolio question" in thread_posts[0]
    rows = conn.execute(
        "SELECT count(*) FILTER (WHERE body LIKE '%%Portfolio question%%'), count(*),"
        " count(DISTINCT run_id), count(DISTINCT thread_id) FROM agent.messages"
    ).fetchone()
    assert rows == (1, len(report_posts) + 1, 1, 1)  # every part + the question, one run
    assert conn.execute("SELECT status FROM agent.trade_claims").fetchone() == ("mentioned",)
