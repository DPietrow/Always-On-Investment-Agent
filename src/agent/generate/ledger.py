"""Recommendation ledger (P3.1) and the rules-only control arm (P3.2).

* A recommendation is logged at the time it was actually posted, at the price knowable then:
  the latest close with ``available_at <= posted_at``. A database trigger rejects backdating.
* Packet candidates that were not picked are logged as shadow candidates (with the reason),
  so outcomes can be measured for everything the model saw.
* Simulated runs are written only to test databases and carry ``runs.mode = 'simulated'``;
  every statistic filters on ``mode = 'live'``.
* The control arm takes the top-N candidates by screen score from the same packet, without
  the LLM, and is logged on the same dates as job ``control``.
"""

from __future__ import annotations

import datetime as dt

import psycopg

from agent.generate.packet import Packet
from agent.generate.report import Report

# The owner's on-demand buy-candidates runs from chat (owner decision 2026-12-06): their picks
# are recorded and their outcomes measured, but the scoreboard and the kill criterion leave
# them out. Runs the owner starts when the market looks good would bias the fixed sample.
ON_DEMAND_BUY_JOB = "buy-candidates-chat"


def price_at(
    conn: psycopg.Connection, ticker: str, when: dt.datetime
) -> tuple[float | None, dt.date | None]:
    row = conn.execute(
        "SELECT close, date FROM core.prices_daily WHERE ticker = %s AND available_at <= %s"
        " ORDER BY date DESC LIMIT 1",
        (ticker, when),
    ).fetchone()
    return (float(row[0]), row[1]) if row else (None, None)


def record_recommendations(
    conn: psycopg.Connection,
    run_id: int,
    report: Report,
    packet: Packet,
    posted_at: dt.datetime,
    prompt_version: str,
) -> list[int]:
    excerpts = {e["cite"]: e for c in packet.body["candidates"] for e in c["excerpts"]}
    rec_ids = []
    for item in report.items:
        price, pdate = price_at(conn, item.ticker, posted_at)
        clusters = sorted({excerpts[c]["cluster_id"] for c in item.cites if c in excerpts})
        rec_ids.append(
            conn.execute(
                """INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at,
                   price_at_post, price_date, thesis, confidence, source_clusters,
                   prompt_version)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING rec_id""",
                (
                    run_id,
                    item.ticker,
                    item.kind,
                    posted_at,
                    price,
                    pdate,
                    item.thesis,
                    item.confidence,
                    clusters,
                    prompt_version,
                ),
            ).fetchone()[0]
        )
    picked = {i.ticker for i in report.items}
    for rank, c in enumerate(packet.body["candidates"], 1):
        if c["ticker"] not in picked:
            conn.execute(
                "INSERT INTO agent.shadow_candidates (run_id, ticker, rank, reason_excluded)"
                " VALUES (%s, %s, %s, 'not selected by the model') ON CONFLICT DO NOTHING",
                (run_id, c["ticker"], rank),
            )
    for ex in packet.body["excluded"]:
        conn.execute(
            "INSERT INTO agent.shadow_candidates (run_id, ticker, rank, reason_excluded)"
            " VALUES (%s, %s, NULL, %s) ON CONFLICT DO NOTHING",
            (run_id, ex["ticker"], "; ".join(ex["reasons"])[:500]),
        )
    return rec_ids


def control_picks(packet: Packet, n: int) -> list[str]:
    """Rules-only arm: top-n packet candidates by screen score (ties by ticker)."""
    ranked = sorted(packet.body["candidates"], key=lambda c: (-c["score"], c["ticker"]))
    return [c["ticker"] for c in ranked[:n]]


def record_control(
    conn: psycopg.Connection, packet: Packet, posted_at: dt.datetime, mode: str, n: int
) -> int:
    run_id = conn.execute(
        """INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, model, packet_hash,
               created_at) VALUES ('control', %s, %s, 'rules-v1', NULL, %s, %s) RETURNING run_id""",
        (packet.body["run_date"], mode, packet.hash, posted_at),
    ).fetchone()[0]
    for t in control_picks(packet, n):
        price, pdate = price_at(conn, t, posted_at)
        conn.execute(
            """INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at, price_at_post,
                   price_date, thesis, prompt_version)
               VALUES (%s, %s, 'control', %s, %s, %s, 'rules-only screen', 'rules-v1')""",
            (run_id, t, posted_at, price, pdate),
        )
    return run_id
