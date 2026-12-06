"""Replay set for the end-to-end gate check (H17): 10 synthetic packets whose stored runs show
the seeded failure the judge diagnoses (invented numbers), so the cycle can be exercised against
a known baseline. Live proposals use the real stored runs instead."""

from __future__ import annotations

import datetime as dt
import json

import psycopg
from psycopg.types.json import Jsonb

from agent import db, migrate
from agent.clock import at_et
from agent.evals.seeded import mutate, synthetic_case
from agent.evals.verifier_l1 import VERSION, verify_l1
from agent.generate.report import parse_report

DB = "agent_gate_test"
N = 10


def build(owner_dsn: str) -> None:
    db.recreate_test_database(owner_dsn)
    now = at_et(dt.date(2026, 3, 20), 9)
    with psycopg.connect(owner_dsn) as c:
        migrate.migrate(c)
        for i in range(N):
            packet, report = synthetic_case(i)
            bad = parse_report(json.dumps(mutate(report, packet, "number_swap", i)))
            c.execute(
                "INSERT INTO agent.packets (packet_hash, run_date, as_of, body, created_at)"
                " VALUES (%s, %s, %s, %s, %s)",
                (packet.hash, now.date(), now, Jsonb(packet.body), now),
            )
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, packet_hash, created_at)"
                " VALUES ('report', %s, 'simulated', %s, %s) RETURNING run_id",
                (now.date(), packet.hash, now + dt.timedelta(minutes=i)),
            ).fetchone()[0]
            for chk in verify_l1(bad, packet):
                c.execute(
                    "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
                    " evidence, verifier_version, created_at) VALUES (%s, 1, %s, %s, %s, %s, %s,"
                    " %s)",
                    (
                        rid,
                        chk.name,
                        int(chk.passed),
                        chk.passed,
                        Jsonb({"detail": chk.evidence}),
                        VERSION,
                        now,
                    ),
                )
        c.commit()
