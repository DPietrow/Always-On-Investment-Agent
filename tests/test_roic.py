"""P1.6: transcript parsing and recorded-response ingest (synthetic transcripts)."""

import datetime as dt

import httpx
import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.inbox.http import HttpClient
from agent.inbox.sources import IngestStats, ingest
from agent.inbox.sources.roic import RoicTranscripts, parse_turns
from agent.inbox.sources.timing import end_of_day
from agent.jobs import JobContext

TRANSCRIPT = """Operator: Good afternoon and welcome to the Example Corp call.
Jane Doe: Thank you. Joining me is our CFO.
John Roe: Revenue grew 12%, driven by data center demand.
We expect capex to rise next year.
Jane Doe: We will now take questions.
Operator: Our first question comes from Alex Analyst.
Alex Analyst: How durable is demand?
John Roe: Orders remain strong through next year.
Operator: That concludes today's call.
"""


def test_parse_turns_sections_and_roles():
    turns = parse_turns(TRANSCRIPT)
    assert [t.speaker for t in turns] == [
        "Operator",
        "Jane Doe",
        "John Roe",
        "Jane Doe",
        "Operator",
        "Alex Analyst",
        "John Roe",
        "Operator",
    ]
    assert [t.section for t in turns][:4] == ["prepared"] * 4
    assert [t.section for t in turns][4:] == ["qa"] * 4
    assert turns[0].role == "operator"
    assert turns[2].role == "company" and turns[5].role == "analyst" and turns[6].role == "company"
    assert "capex to rise" in turns[2].text  # continuation line joined


def test_no_operator_handover_means_all_prepared():
    turns = parse_turns("Jane Doe: Hello.\nJohn Roe: Results were fine.\n")
    assert {t.section for t in turns} == {"prepared"}


@pytest.mark.db
def test_ingest_transcripts_once(migrated_dsn):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.url.params["apikey"] == "test-key"
        if request.url.path.endswith("/list/FUND"):
            return httpx.Response(404, json={"error": "unknown"})
        if "/list/" in request.url.path:
            return httpx.Response(
                200, json=[{"symbol": "EXM", "year": 2026, "quarter": 1, "date": "2026-04-28"}]
            )
        return httpx.Response(
            200,
            json={
                "symbol": "EXM",
                "year": 2026,
                "quarter": 1,
                "date": "2026-04-28",
                "content": TRANSCRIPT,
            },
        )

    with psycopg.connect(migrated_dsn) as conn:
        conn.execute("TRUNCATE text.documents CASCADE")
        conn.execute("DELETE FROM agent.job_runs WHERE job_name = 'source:roic'")
        conn.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        conn.execute("DELETE FROM raw.documents WHERE source = 'roic'")
        conn.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        conn.commit()
        clock = SimClock(at_et(dt.date(2026, 4, 29), 18))
        ctx = JobContext(conn, clock, "simulated")

        def src():
            http = HttpClient("roic", transport=httpx.MockTransport(handler), clock=clock)
            return RoicTranscripts(["EXM", "FUND"], "test-key", http)

        first = src()
        assert ingest(first, ctx).status == "success"
        assert first.skipped == ["FUND"]
        doc = conn.execute("SELECT doc_type, available_at, title FROM text.documents").fetchone()
        assert doc[0] == "transcript" and doc[1] == end_of_day(dt.date(2026, 4, 28))
        n_calls = len(calls)
        stats = IngestStats()
        ingest(src(), ctx, stats)
        assert stats.fetched == 0  # already stored: the transcript is not requested again
        assert all("/transcript/" not in p for p in calls[n_calls:])


@pytest.mark.db
def test_expanded_run_asks_only_due_tickers(migrated_dsn):
    """Live runs cover the discovery universe but skip a ticker whose newest transcript is
    recent (the next call is ~a quarter away)."""
    listed = []

    def handler(request):
        p = request.url.path
        if "/list/" in p:
            t = p.rsplit("/", 1)[-1]
            listed.append(t)
            if t != "EXM":
                return httpx.Response(200, json=[])
            return httpx.Response(
                200, json=[{"symbol": "EXM", "year": 2026, "quarter": 1, "date": "2026-04-28"}]
            )
        return httpx.Response(
            200,
            json={
                "symbol": "EXM",
                "year": 2026,
                "quarter": 1,
                "date": "2026-04-28",
                "content": TRANSCRIPT,
            },
        )

    with psycopg.connect(migrated_dsn) as conn:
        conn.execute("TRUNCATE text.documents CASCADE")
        conn.execute("DELETE FROM agent.job_runs WHERE job_name = 'source:roic'")
        conn.execute("ALTER TABLE raw.documents DISABLE TRIGGER documents_immutable")
        conn.execute("DELETE FROM raw.documents WHERE source = 'roic'")
        conn.execute("ALTER TABLE raw.documents ENABLE TRIGGER documents_immutable")
        conn.commit()

        def run(day):
            clock = SimClock(at_et(day, 18))
            http = HttpClient("roic", transport=httpx.MockTransport(handler), clock=clock)
            src = RoicTranscripts(["EXM", "NEW"], "k", http, expand=True)
            assert ingest(src, JobContext(conn, clock, "live")).status == "success"

        run(dt.date(2026, 4, 29))  # nothing stored yet: both asked
        assert {"EXM", "NEW"} <= set(listed)
        listed.clear()
        run(dt.date(2026, 5, 10))  # EXM's call was 12 days ago: not due
        assert "EXM" not in listed and "NEW" in listed
        listed.clear()
        run(dt.date(2026, 7, 20))  # 83 days on: the next call is close
        assert "EXM" in listed
