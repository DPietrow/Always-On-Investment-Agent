"""P3.1 ledger (no backdating, price at post, shadow candidates) and P3.2 control arm."""

import datetime as dt
import json

import psycopg
import pytest

from agent.clock import at_et
from agent.generate.ledger import control_picks, price_at, record_control, record_recommendations
from agent.generate.packet import Packet, packet_hash
from agent.generate.report import parse_report

pytestmark = pytest.mark.db
DAY = dt.date(2026, 3, 13)
POSTED = at_et(DAY, 8, 31)


def EX(cite, cluster):
    return {
        "cite": cite,
        "chunk_id": int(cite[1:]),
        "cluster_id": cluster,
        "header": "[h]",
        "available_at": "2026-03-01",
        "text": "t",
    }


BODY = {
    "run_date": DAY.isoformat(),
    "candidates": [
        {"ticker": "AAA", "score": 2.0, "excerpts": [EX("c1", 1), EX("c2", 2)]},
        {"ticker": "BBB", "score": 3.0, "excerpts": [EX("c3", 3)]},
        {"ticker": "CCC", "score": 3.0, "excerpts": []},
    ],
    "excluded": [{"ticker": "HOT", "reasons": ["beta 1.60 above cap 1.4"]}],
}
PACKET = Packet(BODY, packet_hash(BODY))
REPORT = parse_report(
    json.dumps(
        {
            "macro": [{"text": "m", "cites": []}],
            "items": [
                {
                    "ticker": "AAA",
                    "kind": "pick",
                    "thesis": "Durable demand.",
                    "signals": [],
                    "main_risk": "Supply.",
                    "confidence": "medium",
                    "cites": ["c1", "c2"],
                }
            ],
        }
    )
)


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs, core.prices_daily CASCADE")
        for d, close in [(dt.date(2026, 3, 12), 100.0), (DAY, 105.0)]:
            c.execute(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES ('AAA', %s, %s, 'test', %s)",
                (d, close, at_et(d, 18)),
            )
        yield c
        c.rollback()


def _run(conn, created=POSTED, mode="simulated"):
    return conn.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, created_at) VALUES ('report', %s, %s,"
        " %s) RETURNING run_id",
        (DAY, mode, created),
    ).fetchone()[0]


def test_price_at_post_uses_last_knowable_close(conn):
    assert price_at(conn, "AAA", POSTED) == (100.0, dt.date(2026, 3, 12))  # pre-market
    assert price_at(conn, "AAA", at_et(DAY, 18, 1)) == (105.0, DAY)


def test_recommendations_and_shadow_candidates(conn):
    run_id = _run(conn)
    [rec] = record_recommendations(conn, run_id, REPORT, PACKET, POSTED, "v1")
    row = conn.execute(
        "SELECT ticker, kind, price_at_post, price_date, source_clusters"
        " FROM agent.recommendations WHERE rec_id=%s",
        (rec,),
    ).fetchone()
    assert row == ("AAA", "pick", 100.0, dt.date(2026, 3, 12), [1, 2])
    shadows = dict(
        conn.execute(
            "SELECT ticker, reason_excluded FROM agent.shadow_candidates WHERE run_id=%s", (run_id,)
        ).fetchall()
    )
    assert set(shadows) == {"BBB", "CCC", "HOT"} and "beta" in shadows["HOT"]


def test_backdating_is_rejected(conn):
    run_id = _run(conn)
    with pytest.raises(psycopg.errors.RaiseException, match="backdated"):
        conn.execute(
            "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
            " VALUES (%s, 'AAA', 'pick', %s)",
            (run_id, POSTED - dt.timedelta(days=1)),
        )


def test_future_price_date_is_rejected(conn):
    run_id = _run(conn)
    with pytest.raises(psycopg.errors.RaiseException, match="after posted_at"):
        conn.execute(
            "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at,"
            " price_date) VALUES (%s, 'AAA', 'pick', %s, %s)",
            (run_id, POSTED, DAY + dt.timedelta(days=1)),
        )


def test_control_arm_is_deterministic_and_logged(conn):
    assert control_picks(PACKET, 2) == ["BBB", "CCC"]  # score desc, ticker asc on ties
    assert control_picks(PACKET, 2) == control_picks(PACKET, 2)
    run_id = record_control(conn, PACKET, POSTED, "simulated", 2)
    rows = conn.execute(
        "SELECT ticker, kind FROM agent.recommendations WHERE run_id=%s ORDER BY ticker", (run_id,)
    ).fetchall()
    assert rows == [("BBB", "control"), ("CCC", "control")]
    assert conn.execute(
        "SELECT job_name, run_date FROM agent.runs WHERE run_id=%s", (run_id,)
    ).fetchone() == ("control", DAY)
