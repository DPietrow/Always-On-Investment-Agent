"""Recovery after the PC was off or asleep (P5.2, project plan 7.4).

Order: (1) wait for Postgres/network, (2) catch up ingestion (watermarks make one run cover the
whole gap), (3) memory consolidation, maintenance, backup, (4) time-sensitive jobs, (5) fold
missed report slots (never backfilled) and post the welcome-back digest, (6) run today's report
if its window is still open. A short outage (report slot still open) gives only a late report.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field

import psycopg
import structlog

from agent.clock import Clock
from agent.schedule import digest, slots

log = structlog.get_logger()

# Run once each (in this order) if any of their slots were missed.
CATCH_UP_ORDER = (
    "ingest-evening",
    "ingest-morning",
    "newsletter-poll",
    "sync-portfolio",
    "memory-consolidate",
    "maintenance",
    "backup-offsite",
    "calibrate-monthly",
    "cash-check",
    "buy-candidates",
    "judge-weekly",
)
FOLD = {"report"}  # missed reports are folded into the digest, never reconstructed
SKIP = {"missing-report-check"}  # meaningless after the fact


@dataclass
class Plan:
    run: list[str] = field(default_factory=list)
    fold: list[tuple[str, dt.datetime]] = field(default_factory=list)
    skip: list[tuple[str, dt.datetime]] = field(default_factory=list)
    missed_by_job: dict[str, list[dt.datetime]] = field(default_factory=dict)
    open_now: list[tuple[str, dt.datetime]] = field(default_factory=list)  # report last
    digest_since: dt.datetime | None = None


def plan(
    missed: list[tuple[str, dt.datetime, dt.datetime]],
    open_slots: list[tuple[str, dt.datetime, dt.datetime]],
) -> Plan:
    p = Plan()
    for name, due, _ in missed:
        if name in FOLD:
            p.fold.append((name, due))
        elif name in SKIP or name not in CATCH_UP_ORDER:
            p.skip.append((name, due))
        else:
            p.missed_by_job.setdefault(name, []).append(due)
    p.run = [n for n in CATCH_UP_ORDER if n in p.missed_by_job]
    if p.fold:
        p.digest_since = min(due for _, due in p.fold)
    opened = []
    for n, d, _ in open_slots:
        if n in p.missed_by_job:  # the catch-up run covers this slot too
            p.missed_by_job[n].append(d)
        else:
            opened.append((n, d))
    p.open_now = sorted(opened, key=lambda x: (x[0] == "report", x[1]))
    return p


def wait_ready(
    check: Callable[[], bool],
    clock: Clock,
    timeout: dt.timedelta,
    every: dt.timedelta = dt.timedelta(seconds=15),
) -> bool:
    """Step 1: poll ``check`` (Postgres + network) until it passes or ``timeout`` elapses."""
    deadline = clock.now() + timeout
    while True:
        try:
            if check():
                return True
        except Exception as e:
            log.info("recover.not_ready", error=type(e).__name__)
        if clock.now() >= deadline:
            return False
        clock.sleep(every.total_seconds())


@dataclass
class Outcome:
    ran: list[tuple[str, str]] = field(default_factory=list)  # (job, status)
    folded: int = 0
    skipped: int = 0
    digest_posted: bool = False


def recover(
    conn: psycopg.Connection,
    clock: Clock,
    run: Callable[[str], str],
    post_digest: Callable[[str], None],
    reader: psycopg.Connection | None = None,
    owner_items: psycopg.Connection | None = None,
) -> Outcome:
    """Execute the plan. ``run(job) -> status`` ('success'/'failed'/'skipped' as run_job);
    ``reader`` is the read-only connection used to build the digest (defaults to ``conn``)."""
    now = clock.now()
    p = plan(slots.missed(conn, now), slots.overdue_open(conn, now))
    out = Outcome()
    for name in p.run:
        status = run(name)
        out.ran.append((name, status))
        for due in p.missed_by_job[name]:
            slots.mark(conn, name, due, "done" if status == "success" else "missed", clock.now())
        conn.commit()
    for name, due in p.skip:
        slots.mark(conn, name, due, "skipped", clock.now())
        out.skipped += 1
    for name, due in p.fold:
        slots.mark(conn, name, due, "folded", clock.now())
        out.folded += 1
    conn.commit()
    if p.digest_since is not None:
        post_digest(digest.build(reader or conn, p.digest_since, clock.now(), owner_items))
        out.digest_posted = True
    for name, due in p.open_now:
        status = run(name)
        out.ran.append((name, status))
        slots.mark(conn, name, due, "done" if status == "success" else "pending", clock.now())
        conn.commit()
    return out
