"""On-demand company documents for chat (owner decision 2026-12-06): one ticker's transcripts
and report sections fetched as ingest_writer, indexed, cooled down, nightly watermarks kept."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.ondemand import (
    FIRST_FETCH_DEFAULT_S,
    KNOWN_FETCH_S,
    estimate_seconds,
    fetch_company_documents,
)
from agent.inbox.sources.roic import RoicTranscripts

TRANSCRIPT = """Operator: Welcome to the Example Corp call.
Jane Doe: Capex will rise next year as we add data center capacity.
Operator: Our first question comes from Alex Analyst.
Alex Analyst: How durable is demand?
Jane Doe: Orders remain strong.
"""


def _roic_handler(calls):
    def handler(request):
        calls.append(request.url.path)
        if "/list/" in request.url.path:
            return httpx.Response(
                200, json=[{"symbol": "EXM", "year": 2026, "quarter": 3, "date": "2026-10-28"}]
            )
        return httpx.Response(
            200,
            json={
                "symbol": "EXM",
                "year": 2026,
                "quarter": 3,
                "date": "2026-10-28",
                "content": TRANSCRIPT,
            },
        )

    return handler


class Boom:
    """A source that fails: the other source's documents must still land."""

    name = "edgar"
    skipped = ()

    def fetch(self, since, clock):
        raise RuntimeError("SEC unreachable")
        yield  # pragma: no cover

    def normalize(self, conn, raw_id, payload):  # pragma: no cover
        raise AssertionError


@pytest.fixture
def setup(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE text.documents, core.securities CASCADE")
        c.execute(
            "DELETE FROM agent.job_runs WHERE job_name LIKE 'fetch-docs:%%'"
            " OR job_name = 'source:roic'"
        )
        c.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        c.execute("DELETE FROM raw.documents WHERE source = 'roic'")
        c.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        c.execute(
            "INSERT INTO core.securities (ticker, cik, name, available_at)"
            " VALUES ('EXM', 1, 'Example Corp', '2020-01-01')"
        )
        # the nightly roic watermark must survive an on-demand fetch untouched
        c.execute(
            "INSERT INTO agent.job_runs (job_name, mode, started_at, finished_at, status,"
            " watermark) VALUES ('source:roic', 'live', now(), now(), 'success', '2026-01-01')"
        )
        c.commit()
    return migrated_dsn


@pytest.mark.db
def test_fetch_ingests_indexes_and_cools_down(setup, role_dsn):
    calls, indexed = [], []
    clock = SimClock(at_et(dt.date(2026, 12, 6), 20))

    def make_sources(ticker, today):
        http = HttpClient("roic", transport=httpx.MockTransport(_roic_handler(calls)), clock=clock)
        return [RoicTranscripts([ticker], "k", http), Boom()]

    def index(conn, doc_ids):
        indexed.extend(doc_ids)

    with psycopg.connect(role_dsn("ingest_writer")) as conn:
        now = clock.now()
        assert estimate_seconds(conn, "EXM", now) == FIRST_FETCH_DEFAULT_S  # nothing stored
        out = fetch_company_documents(conn, "exm", clock, make_sources, index)
        assert out["status"] == "success" and out["ticker"] == "EXM"
        assert out["new_items"] == 1
        assert [d["type"] for d in out["documents"]] == ["transcript"]
        assert any("SEC unreachable" in n for n in out["notes"])  # reported, not fatal
        assert len(indexed) == 1  # only the new document is indexed

        assert estimate_seconds(conn, "EXM", now) == 1.0  # cooldown: no network
        assert estimate_seconds(conn, "EXM", now + dt.timedelta(days=1)) == KNOWN_FETCH_S
        conn.rollback()
        n = len(calls)
        again = fetch_company_documents(conn, "EXM", clock, make_sources, index)
        assert again["status"].startswith("already fetched")
        assert len(calls) == n  # cooldown: no network

        assert fetch_company_documents(conn, "ZZZZ", clock, make_sources, index)["status"] == (
            "unknown ticker (not in the SEC company list)"
        )
        assert fetch_company_documents(conn, "x; drop", clock, make_sources, index)["status"] == (
            "invalid ticker"
        )

    with psycopg.connect(setup) as c:
        assert c.execute(
            "SELECT watermark FROM agent.job_runs WHERE job_name = 'source:roic'"
            " ORDER BY job_run_id DESC LIMIT 1"
        ).fetchone() == ("2026-01-01",)
        assert c.execute(
            "SELECT status FROM agent.job_runs WHERE job_name = 'fetch-docs:EXM'"
        ).fetchall() == [("success",)]


@pytest.mark.db
def test_chat_tool_dispatches_to_fetcher(migrated_dsn, reader_dsn, chat_dsn):
    from agent.chat.agent import FETCH_NAME, respond
    from agent.chat.tools import ToolContext
    from agent.llm import LLMClient
    from tests.test_chat_agent import AS_OF, Scripted, text, tool

    asked = []

    def fetcher(ticker):
        asked.append(ticker)
        return {"ticker": ticker, "status": "success", "documents": []}

    class Recording(Scripted):
        def converse(self, prompt, messages, tools, max_tokens=4000):
            self.tools = [t["name"] for t in tools]
            return super().converse(prompt, messages, tools, max_tokens)

    with psycopg.connect(reader_dsn) as writer:
        ctx = ToolContext(chat_dsn, AS_OF)
        model = Recording(tool(FETCH_NAME, {"ticker": "GOOGL"}), text("Done."))
        reply = respond(
            LLMClient(model, "chat", True, 45.0), ctx, writer, [], "evaluate", fetcher=fetcher
        )
        assert asked == ["GOOGL"] and reply.text == "Done."
        assert FETCH_NAME in model.tools
        assert '"status": "success"' in model.seen[1]["content"][0]["content"]

        # without a fetcher the tool isn't offered
        model = Recording(text("ok"))
        respond(LLMClient(model, "chat", True, 45.0), ctx, writer, [], "hi")
        assert FETCH_NAME not in model.tools


@pytest.mark.db
def test_buy_candidates_tool_offered_only_with_a_runner(migrated_dsn, reader_dsn, chat_dsn):
    from agent.chat.agent import BUY_NAME, respond
    from agent.chat.tools import ToolContext
    from agent.llm import LLMClient
    from tests.test_chat_agent import AS_OF, Scripted, text, tool

    class Recording(Scripted):
        def converse(self, prompt, messages, tools, max_tokens=4000):
            self.tools = [t["name"] for t in tools]
            return super().converse(prompt, messages, tools, max_tokens)

    calls = []

    def buyer(check_only=False):
        calls.append(check_only)
        return {"status": "posted in #chat", "items": [{"ticker": "EXM", "kind": "pick"}]}

    with psycopg.connect(reader_dsn) as writer:
        ctx = ToolContext(chat_dsn, AS_OF)
        model = Recording(tool(BUY_NAME, {}), text("Posted: one pick, EXM."))
        reply = respond(
            LLMClient(model, "chat", True, 45.0), ctx, writer, [], "buy candidates now", buyer=buyer
        )
        assert calls == [False] and reply.text == "Posted: one pick, EXM."
        assert BUY_NAME in model.tools
        model = Recording(text("ok"))
        respond(LLMClient(model, "chat", True, 45.0), ctx, writer, [], "hi")
        assert BUY_NAME not in model.tools
