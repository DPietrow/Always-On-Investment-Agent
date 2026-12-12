"""The chat's schedule block (owner report 2026-12-12: it didn't know buy candidates were
coming on December 14th)."""

import datetime as dt

import psycopg
import pytest

from agent.chat.schedule_info import next_report_day, schedule_context
from agent.clock import at_et
from agent.schedule import calendar as cal

SAT = dt.date(2026, 12, 12)


def test_buy_target_is_the_open_window_or_the_next_one():
    assert cal.buy_target(SAT) == dt.date(2026, 12, 15)
    assert cal.buy_target(dt.date(2026, 12, 15)) == dt.date(2026, 12, 15)
    assert cal.buy_target(dt.date(2026, 12, 23)) == dt.date(2026, 12, 15)  # last window day
    assert cal.buy_target(dt.date(2026, 12, 24)) == dt.date(2026, 12, 31)


def test_next_report_day():
    assert next_report_day(at_et(SAT, 0, 6)) == dt.date(2026, 12, 14)
    assert next_report_day(at_et(dt.date(2026, 12, 14), 8, 0)) == dt.date(2026, 12, 14)
    assert next_report_day(at_et(dt.date(2026, 12, 14), 9, 0)) == dt.date(2026, 12, 15)


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs CASCADE")
        c.commit()
        yield c


def _buy_run(conn, day):
    return conn.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, model, packet_hash,"
        " report_text, created_at) VALUES ('buy-candidates', %s, 'live', 'v9', 'm', 'h', 'x', %s)"
        " RETURNING run_id",
        (day, at_et(day, 19, 31)),
    ).fetchone()[0]


@pytest.mark.db
def test_saturday_before_a_contribution(conn):
    text = schedule_context(conn, at_et(SAT, 0, 6))
    assert "Now: 2026-12-12 (Saturday) 00:06 ET." in text
    assert "next on 2026-12-14 (Monday)" in text
    assert "Next contribution: expected 2026-12-15 (Tuesday), window through 2026-12-23" in text
    assert "buy-candidates analysis is 2026-12-14 (Monday) at 7:30 PM ET" in text
    assert "(coming)" in text and "open now" not in text


@pytest.mark.db
def test_open_window_shows_the_posted_run_and_the_next_period(conn):
    run_id = _buy_run(conn, dt.date(2026, 12, 14))
    text = schedule_context(conn, at_et(dt.date(2026, 12, 16), 12))
    assert "Contribution window open now: expected 2026-12-15 (Tuesday)" in text
    assert (
        f"ran 2026-12-14 (Monday) at 7:30 PM ET, posted in the daily-report channel (run {run_id})"
        in text
    )
    assert "Next contribution: expected 2026-12-31 (Thursday)" in text
    assert "2026-12-30 (Wednesday) at 7:30 PM ET" in text


@pytest.mark.db
def test_missed_scheduled_run_is_flagged(conn):
    text = schedule_context(conn, at_et(dt.date(2026, 12, 14), 23))
    assert "(not posted yet)" in text
