"""H14 / P3.6: does Layer 2 agree with the owner? 20 simulated reports (the latest simulation,
current generator) are posted to the test #daily-report for 👍/👎, scored by Layer 2 (rubric v1,
Batch API, scores hidden from the owner), and compared. Target: >= 80% agreement.

Everything lives in the simulation database (never the live one).
"""

from __future__ import annotations

import datetime as dt
import json

import psycopg

from agent.evals import verifier_l2 as l2
from agent.evals.scoreboard import calibration
from agent.generate.packet import canonical
from agent.generate.report import split_messages
from agent.llm import load_prompt

DB = "agent_sim_test"
N = 20
TAG = "H14 · report"
TARGET = 0.80


def runs(conn: psycopg.Connection) -> list[tuple[int, dt.date, str, dict, str]]:
    return conn.execute(
        """SELECT r.run_id, r.run_date, r.report_text, p.body, p.packet_hash
           FROM agent.runs r JOIN agent.packets p USING (packet_hash)
           WHERE r.job_name = 'report' ORDER BY r.run_date LIMIT %s""",
        (N,),
    ).fetchall()


def post(conn: psycopg.Connection, outbox, channel_id: str, now: dt.datetime) -> int:
    """Post the 20 reports (first message carries the label instruction) and record them."""
    done = {
        r
        for (r,) in conn.execute(
            "SELECT run_id FROM agent.messages WHERE body LIKE %s", (f"%{TAG}%",)
        )
    }
    posted = 0
    for i, (run_id, day, text, _, _) in enumerate(runs(conn), 1):
        if run_id in done:
            continue
        head = (
            f"**{TAG} {i}/{N}** (simulated report for {day}). React 👍 if this is a good "
            "report for you, 👎 if not, on THIS message."
        )
        parts = split_messages(head + "\n\n" + text)
        ids = [outbox.post("daily_report", p) for p in parts]
        conn.execute(
            "INSERT INTO agent.messages (discord_id, channel_id, run_id, author, body, sent_at)"
            " VALUES (%s, %s, %s, 'agent', %s, %s) ON CONFLICT (discord_id) DO NOTHING",
            (ids[0], channel_id, run_id, parts[0], now),
        )
        conn.commit()
        posted += 1
    return posted


def _message(text: str, body: dict) -> str:
    return (
        f"<packet>\n{canonical(body)}\n</packet>\n\n"
        f"<report>\n(rendered as posted to Discord)\n{text}\n</report>"
    )


def score_l2(conn: psycopg.Connection, generate, now: dt.datetime) -> int:
    """Layer 2 on each of the 20 reports not scored yet. ``generate(prompt, {id: user_text})``
    returns raw outputs (Batch API in production)."""
    scored = {
        r
        for (r,) in conn.execute(
            "SELECT DISTINCT run_id FROM agent.verifier_scores WHERE layer = 2"
        )
    }
    todo = {
        str(rid): _message(text, body) for rid, _, text, body, _ in runs(conn) if rid not in scored
    }
    if not todo:
        return 0
    rubric = load_prompt("verifier_rubric")
    outputs = generate(rubric, todo)
    n = 0
    for rid, out in outputs.items():
        if not out:
            continue
        try:
            _, _, data = l2.parse_l2(out)
        except l2.L2Error:
            continue
        l2.store_l2(conn, int(rid), data, rubric.version, now)
        n += 1
    conn.commit()
    return n


def collect_labels(conn: psycopg.Connection, reactions, owner_id: str, now: dt.datetime) -> int:
    """``reactions(message_id) -> {emoji: [user ids]}``; the owner's 👍/👎 become labels."""
    added = 0
    for mid, run_id in conn.execute(
        "SELECT discord_id, run_id FROM agent.messages WHERE body LIKE %s", (f"%{TAG}%",)
    ).fetchall():
        r = reactions(mid)
        up, down = owner_id in r.get("👍", []), owner_id in r.get("👎", [])
        if up == down:
            continue  # no label (or both): skip
        conn.execute("DELETE FROM agent.human_labels WHERE run_id = %s", (run_id,))
        conn.execute(
            "INSERT INTO agent.human_labels (run_id, reaction, labeled_at) VALUES (%s, %s, %s)",
            (run_id, "up" if up else "down", now),
        )
        added += 1
    conn.commit()
    return added


def agreement(conn: psycopg.Connection, now: dt.datetime):
    return calibration(conn, now - dt.timedelta(days=3650), now + dt.timedelta(days=1))


def batch_generate(llm, clock):
    """Batch API for arbitrary user texts (custom ids are the run ids)."""
    from agent import spend

    def gen(prompt, texts: dict[str, str]) -> dict[str, str | None]:
        token = spend.CURRENT_JOB.set(llm.job_name)
        try:
            bid = llm.backend.submit_batch([(f"r{k}", prompt, v, 4000) for k, v in texts.items()])
            while llm.backend.batch_status(bid) != "ended":
                clock.sleep(30)
            res = llm.backend.batch_results(bid)
        finally:
            spend.CURRENT_JOB.reset(token)
        out = {}
        for k in texts:
            c = res.get(f"r{k}")
            out[k] = None if c is None or c.refused else c.text
            if c is not None:
                llm.usage["cost_usd"] += c.cost_usd
        return out

    return gen


def summary_json(cal) -> str:
    return json.dumps(
        {
            "n": cal.n,
            "agree": cal.agree,
            "agreement": None if cal.agreement is None else round(cal.agreement, 3),
            "l2_pass_owner_down": cal.verifier_pass_owner_down,
            "l2_fail_owner_up": cal.verifier_fail_owner_up,
        }
    )
