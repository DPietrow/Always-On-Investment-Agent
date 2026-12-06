"""P7.2 verification: simulated history with a seeded failure pattern; the live judge must
produce a proposal whose diagnosis names it.

Seeded pattern ("self-computed numbers"): on 6 of 10 runs the writer states differences and
spreads it calculated itself (e.g. "QQQ beat SPY by 0.59 points"), which Layer 1 flags as numbers
not in the packet. Noise: one format failure and two unrelated owner notes.
"""

from __future__ import annotations

import datetime as dt

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from agent import db, migrate
from agent.clock import at_et

DB = "agent_judge_test"
NOW = at_et(dt.date(2026, 3, 15), 18)
KEYWORDS = ("comput", "calculat", "derived", "difference", "arithmetic", "subtract", "spread")
COMPUTED = [
    ("QQQ beat SPY by {d} points (1.12% vs 0.53%).", "0.59"),
    ("Semiconductors outpaced the market: SMH rose {d} percentage points more than SPY.", "1.41"),
    ("The 10-year/2-year spread widened by {d} since last week.", "0.08"),
    ("EXM's gross margin improved {d} points year over year (61.0% vs 58.6%).", "2.4"),
    ("XLE lagged XLK by {d}% over five days.", "3.27"),
    ("Jobless claims fell by {d} thousand from the prior week.", "12"),
]
CLEAN = "SPY rose 0.53% and QQQ rose 1.12% (benchmarks). EXM: orders up 15% (transcript)."


def seed(owner_dsn: str) -> list[int]:
    db.recreate_test_database(owner_dsn)
    runs = []
    with psycopg.connect(owner_dsn) as c:
        migrate.migrate(c)
        for i in range(10):
            at = NOW - dt.timedelta(days=9) + dt.timedelta(days=i)
            seeded = i % 5 not in (1, 3)  # 6 of 10
            text = CLEAN
            if seeded:
                tmpl, d = COMPUTED[len([r for r in runs if r[1]]) % len(COMPUTED)]
                text = CLEAN + "\n" + tmpl.format(d=d)
            rid = c.execute(
                "INSERT INTO agent.runs (job_name, run_date, mode, prompt_version, report_text,"
                " created_at) VALUES ('report', %s, 'simulated', 'v4', %s, %s) RETURNING run_id",
                (at.date(), text, at),
            ).fetchone()[0]
            runs.append((rid, seeded, d if seeded else None))
            for check in ("citations", "numbers", "tickers", "picks", "constraints", "format"):
                bad = (check == "numbers" and seeded) or (check == "format" and i == 3)
                detail = (
                    f"not supported by the packet: [{d}]"
                    if check == "numbers" and seeded
                    else "report has 2210 characters (limit 2000)"
                    if bad
                    else "ok"
                )
                c.execute(
                    "INSERT INTO agent.verifier_scores (run_id, layer, check_name, score, passed,"
                    " evidence, verifier_version, created_at) VALUES (%s, 1, %s, %s, %s, %s,"
                    " 'l1-v1', %s)",
                    (rid, check, 0 if bad else 1, not bad, Jsonb({"detail": detail}), at),
                )
        for rid, note in (
            (runs[2][0], "Nice macro section."),
            (runs[7][0], "Could you mention dividends more?"),
        ):
            c.execute(
                "INSERT INTO agent.human_labels (run_id, reaction, note, labeled_at)"
                " VALUES (%s, 'up', %s, %s)",
                (rid, note, NOW),
            )
        c.commit()
    return [r for r, s, _ in runs if s]


def run(llm) -> tuple[bool, str]:
    from agent.evals.judge import run_judge

    dsn = make_conninfo(db.owner_dsn("test"), dbname=DB)
    seeded_runs = seed(dsn)
    with psycopg.connect(dsn) as c:
        pid, prop, note = run_judge(c, llm, NOW, days=10)
    if prop is None:
        return False, f"no proposal ({note})"
    text = f"{prop.pattern} {prop.diagnosis}".lower()
    named = any(k in text for k in KEYWORDS)
    overlap = len(set(prop.failing_runs) & set(seeded_runs))
    ok = named and overlap >= 3 and bool(prop.diff)
    return ok, (
        f"proposal {pid}: pattern={prop.pattern!r}; names seeded pattern={named}; "
        f"seeded runs cited={overlap}/{len(seeded_runs)}; target={prop.target!r}"
    )
