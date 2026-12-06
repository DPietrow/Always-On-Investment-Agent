"""H14 flow with fakes: post 20 reports, Layer 2 scores, owner reactions -> agreement."""

import datetime as dt
import json

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.evals import h14
from agent.outbox import FakeDiscord

pytestmark = pytest.mark.db
NOW = at_et(dt.date(2026, 12, 6), 14)
OWNER = "100000000000000002"


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs, agent.packets, agent.messages CASCADE")
        for i in range(22):
            h = f"hash{i}"
            c.execute(
                "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
                " VALUES (%s, '2026-10-05', %s, %s, %s)",
                (h, NOW, Jsonb({"i": i}), NOW),
            )
            c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, report_text,"
                " packet_hash, created_at) VALUES ('report', %s, 'simulated', %s, %s, %s)",
                (dt.date(2026, 10, 1) + dt.timedelta(days=i), f"report {i}", h, NOW),
            )
        c.commit()
        yield c


def _l2(verdict_ok: bool) -> str:
    s = 5 if verdict_ok else 2
    return json.dumps(
        {
            d: {"score": s, "evidence": "x"}
            for d in ("groundedness", "reasoning", "calibration", "injection_check")
        }
    )


def test_flow_and_agreement(conn):
    fake = FakeDiscord()
    assert h14.post(conn, fake, "100000000000000021", NOW) == 20
    assert h14.post(conn, fake, "100000000000000021", NOW) == 0  # idempotent
    assert "H14 · report 1/20" in fake.posts[0][1] and "on THIS message" in fake.posts[0][1]
    runs = [r[0] for r in h14.runs(conn)]
    # Layer 2 passes the first 15 reports, fails the last 5
    gen = lambda prompt, texts: {k: _l2(int(k) in runs[:15]) for k in texts}  # noqa: E731
    assert h14.score_l2(conn, gen, NOW) == 20
    assert h14.score_l2(conn, gen, NOW) == 0  # already scored
    mids = dict(conn.execute("SELECT run_id, discord_id FROM agent.messages").fetchall())
    # owner: 👍 on the first 16, 👎 on the last 4 -> disagrees only on run 16
    votes = {mids[r]: ("👍" if i < 16 else "👎") for i, r in enumerate(runs)}
    reactions = lambda mid: {votes[mid]: [OWNER]}  # noqa: E731
    assert h14.collect_labels(conn, reactions, OWNER, NOW) == 20
    cal = h14.agreement(conn, NOW)
    assert (cal.n, cal.agree) == (20, 19) and cal.agreement == pytest.approx(0.95)
