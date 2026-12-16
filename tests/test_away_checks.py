"""P5.3: /away parsing and the 9:15 missing-report check."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.schedule import checks, diagnose

FRI = dt.date(2026, 3, 13)
NOW = at_et(FRI, 9, 15)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/away until Monday", at_et(dt.date(2026, 3, 16), 0)),
        ("/away 2026-03-20", at_et(dt.date(2026, 3, 20), 0)),
        ("/away until tomorrow", at_et(dt.date(2026, 3, 14), 0)),
        ("/away until Friday", at_et(dt.date(2026, 3, 20), 0)),  # next Friday, not today
        ("/away 2026-01-01", None),
        ("away until monday", None),
        ("/away whenever", None),
    ],
)
def test_parse_away(text, expected):
    assert checks.parse_away(text, NOW) == expected


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.away_periods, agent.job_runs")
        yield c
        c.rollback()


@pytest.mark.db
def test_alert_when_no_report(conn):
    assert "No daily report for 2026-03-13" in checks.missing_report_alert(conn, NOW)


@pytest.mark.db
def test_no_alert_when_posted(conn):
    conn.execute(
        "INSERT INTO agent.job_runs (job_name, mode, started_at, status) VALUES"
        " ('report', 'live', %s, 'success')",
        (at_et(FRI, 8, 30),),
    )
    assert checks.missing_report_alert(conn, NOW) is None


@pytest.mark.db
def test_no_alert_when_away_or_holiday(conn):
    checks.record_away(conn, at_et(FRI, 7), at_et(dt.date(2026, 3, 16), 0), "trip")
    assert checks.missing_report_alert(conn, NOW) is None
    assert checks.is_away(conn, at_et(dt.date(2026, 3, 15), 12))
    assert not checks.is_away(conn, at_et(dt.date(2026, 3, 16), 9))
    good_friday = at_et(dt.date(2026, 4, 3), 9, 15)
    assert checks.missing_report_alert(conn, good_friday) is None


def _run(conn, job, at, status, error=None):
    conn.execute(
        "INSERT INTO agent.job_runs (job_name, mode, started_at, status, error) VALUES"
        " (%s, 'live', %s, %s, %s)",
        (job, at, status, error),
    )


OLLAMA_DOWN = "ConnectionError: Failed to connect to Ollama. Please check that Ollama is running"
OLLAMA_BROKEN = (  # Dec 16 2026, verbatim shape
    "ResponseError: error starting llama-server: llama-server binary not found (checked: C:\\"
)


@pytest.mark.db
def test_alert_names_the_cause_of_a_failed_report(conn):
    _run(conn, "ingest-morning", at_et(FRI, 6), "failed", OLLAMA_DOWN)
    _run(conn, "newsletter-poll", at_et(FRI, 8, 10), "failed", OLLAMA_DOWN)
    _run(conn, "report", at_et(FRI, 8, 30), "failed", OLLAMA_DOWN)
    probes = checks.Probes(
        ollama_up=lambda: False, last_boot=lambda: (at_et(FRI, 2, 31), "Windows Update")
    )
    alert = checks.missing_report_alert(conn, NOW, probes)
    assert "The report job failed at 08:30: ConnectionError: Failed to connect to Ollama" in alert
    assert "Also failed this morning: ingest-morning at 06:00, newsletter-poll at 08:10." in alert
    assert "Likely cause: Ollama (local embeddings) wasn't running." in alert
    assert "Ollama is still down now." in alert
    assert "The PC restarted at Fri 02:31 (Windows Update)" in alert
    assert "won't be retried automatically" in alert and "agent run report" in alert


@pytest.mark.db
def test_alert_when_the_report_never_started(conn):
    old_boot = checks.Probes(last_boot=lambda: (at_et(FRI, 9, 15) - dt.timedelta(days=3), None))
    alert = checks.missing_report_alert(conn, NOW, old_boot)
    assert "never started" in alert and "recovery job posts it late" in alert
    assert "restarted" not in alert and "Likely cause" not in alert  # old boot isn't news


@pytest.mark.db
def test_unknown_error_is_quoted_and_ollama_not_probed(conn):
    _run(conn, "report", at_et(FRI, 8, 30), "failed", "ValueError: bad packet\nTraceback ...")
    probed = []
    probes = checks.Probes(ollama_up=lambda: probed.append(1) or True)
    alert = checks.missing_report_alert(conn, NOW, probes)
    assert "failed at 08:30: ValueError: bad packet" in alert and "Traceback" not in alert
    assert "Likely cause" not in alert and probed == []


@pytest.mark.db
def test_alert_says_ollama_answers_but_cannot_embed(conn):
    _run(conn, "newsletter-poll", at_et(FRI, 8, 10), "failed", OLLAMA_BROKEN)
    _run(conn, "report", at_et(FRI, 8, 30), "failed", OLLAMA_BROKEN)
    probes = checks.Probes(
        ollama_up=lambda: True,
        ollama_embed_error=lambda: "HTTP 500: error starting llama-server",
    )
    alert = checks.missing_report_alert(conn, NOW, probes)
    assert "couldn't load the embedding model (a broken Ollama install)" in alert
    assert "Ollama answers now but still can't embed (HTTP 500: error starting" in alert
    assert "reinstall Ollama" in alert and "Ollama is up" not in alert


@pytest.mark.db
def test_alert_says_ollama_recovered(conn):
    _run(conn, "report", at_et(FRI, 8, 30), "failed", OLLAMA_DOWN)
    probes = checks.Probes(ollama_up=lambda: True, ollama_embed_error=lambda: None)
    assert "Ollama is up and embedding now." in checks.missing_report_alert(conn, NOW, probes)


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (OLLAMA_DOWN, "Ollama"),
        (OLLAMA_BROKEN, "broken Ollama install"),
        ("BudgetExceeded: monthly LLM budget reached", "budget"),
        ("anthropic.APIConnectionError: Connection error.", "Anthropic API"),
        ("psycopg.OperationalError: connection to server failed", "database"),
        ("KeyError: 'x'", None),
    ],
)
def test_known_causes(error, cause):
    got = diagnose.cause_of(error)
    assert (got is None) if cause is None else (cause in got)


XML_1074 = (
    "<Event><System><EventID Qualifiers='32768'>1074</EventID>"
    "<TimeCreated SystemTime='2026-03-13T06:31:10.4313594Z'/></System><EventData>"
    r"<Data Name='param1'>C:\WINDOWS\servicing\TrustedInstaller.exe (PC)</Data>"
    "</EventData></Event>"
)


def test_restart_reason_from_windows_event():
    booted = at_et(FRI, 2, 32)  # event at 06:31 UTC = 02:31 EDT, a minute before boot
    assert diagnose.restart_reason_from_xml(XML_1074, booted) == "Windows Update"
    assert diagnose.restart_reason_from_xml(XML_1074, at_et(FRI, 9)) is None  # too long before
    crash = XML_1074.replace(">1074<", ">6008<")
    assert diagnose.restart_reason_from_xml(crash, booted) == "after an unexpected shutdown"
    assert diagnose.restart_reason_from_xml("", booted) is None
