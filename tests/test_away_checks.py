"""P5.3: /away parsing and the 9:15 missing-report check."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.schedule import checks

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
