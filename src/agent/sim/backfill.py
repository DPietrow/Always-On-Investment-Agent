"""``agent backfill --from --to`` (P1.12): load a historical window, then replay the pipeline
with the simulated clock.

1. Fetch each source **once** for the whole window (network pacing uses real time; the job
   clock is simulated). Raw-store dedupe makes reruns add nothing.
2. Replay the job schedule over the window: each simulated ``ingest-evening`` indexes pending
   documents, clusters duplicates and computes signals *as of that moment*, so the signal
   history is point-in-time exactly as a live run would have produced it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import psycopg

from agent.clock import SimClock, at_et
from agent.inbox.cluster import cluster_documents
from agent.inbox.index import IndexStats, index_documents
from agent.inbox.signals import compute_all
from agent.inbox.sources import IngestStats, ingest
from agent.jobs import JobContext
from agent.sim import run_simulation

DEFAULT_SOURCES = ("sec-tickers", "fred", "tiingo-prices", "finnhub", "roic", "edgar")


@dataclass
class BackfillReport:
    ingested: dict[str, IngestStats] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    index: IndexStats = field(default_factory=IndexStats)
    signal_days: int = 0
    replay_failures: list[str] = field(default_factory=list)


def backfill(
    conn: psycopg.Connection,
    sources: dict[str, object],
    start: dt.date,
    end: dt.date,
    tickers: Sequence[str],
    embedder,
    universe,
    resolver=None,
) -> BackfillReport:
    report = BackfillReport()
    fetch_clock = SimClock(at_et(end, 23, 59))
    for name, source in sources.items():
        stats = IngestStats()
        result = ingest(source, JobContext(conn, fetch_clock, "simulated"), stats)
        report.ingested[name] = stats
        report.statuses[name] = result.status + (f": {result.error}" if result.error else "")
    if callable(universe):  # build after core.securities was loaded above
        universe = universe(conn)

    def evening(ctx: JobContext) -> None:
        index_documents(ctx.conn, embedder, universe, resolver, limit=100_000, stats=report.index)
        cluster_documents(ctx.conn)
        compute_all(ctx.conn, tickers, ctx.clock.now())
        ctx.conn.commit()
        report.signal_days += 1

    handlers: dict[str, Callable] = {"ingest-evening": evening}
    import agent.jobs.stubs  # noqa: F401
    from agent.jobs import REGISTRY

    registry = {**REGISTRY, **handlers}
    for e in run_simulation(conn, start, end, "baseline", registry):
        if e.result and e.result.status == "failed":
            report.replay_failures.append(f"{e.due.name}@{e.due.at}: {e.result.error}")
    return report
