"""Source framework (P1.1): payloads, the raw store, and watermark-driven ingestion.

A :class:`Source` yields :class:`Payload` objects newer than a watermark. ``ingest`` stores
each payload in ``raw.documents`` once (content-hash dedupe), lets the source normalize it
into structured rows in the same transaction, and returns the new watermark. It runs inside
``agent.jobs.run_job`` as job ``source:<name>``, so it holds a per-source advisory lock, is
logged in ``agent.job_runs``, and its watermark is recorded **only** when the whole run
succeeded (a failed run is rolled back and leaves the previous watermark in place).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from agent.clock import Clock
from agent.jobs import JobContext, JobResult, run_job


@dataclass(frozen=True)
class Payload:
    source: str
    external_id: str | None
    available_at: dt.datetime
    body: Any  # JSON-serialisable
    url: str | None = None
    watermark: str | None = None  # sortable; the run's new watermark is the max seen
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.available_at is None or self.available_at.tzinfo is None:
            raise ValueError(f"{self.source}: payload needs a timezone-aware available_at")

    @property
    def content_hash(self) -> str:
        canonical = json.dumps(
            {"source": self.source, "external_id": self.external_id, "body": self.body},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Source(Protocol):
    name: str

    def fetch(self, since: str | None, clock: Clock) -> Iterable[Payload]:
        """Yield payloads newer than ``since`` (the last successful watermark)."""
        ...

    def normalize(self, conn: psycopg.Connection, raw_id: int, payload: Payload) -> None:
        """Write structured rows for a newly stored payload (same transaction)."""
        ...


@dataclass
class IngestStats:
    fetched: int = 0
    stored: int = 0
    duplicates: int = 0


def store_raw(conn: psycopg.Connection, payload: Payload, fetched_at: dt.datetime) -> int | None:
    """Insert into raw.documents; returns the new raw_id, or None if already stored."""
    row = conn.execute(
        """
        INSERT INTO raw.documents
            (source, external_id, url, fetched_at, available_at, content_hash, payload)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (content_hash) DO NOTHING
        RETURNING raw_id
        """,
        (
            payload.source,
            payload.external_id,
            payload.url,
            fetched_at,
            payload.available_at,
            payload.content_hash,
            Jsonb(payload.body),
        ),
    ).fetchone()
    return row[0] if row else None


def raw_id_for_hash(conn: psycopg.Connection, content_hash: str) -> int:
    return conn.execute(
        "SELECT raw_id FROM raw.documents WHERE content_hash = %s", (content_hash,)
    ).fetchone()[0]


def last_watermark(conn: psycopg.Connection, job_name: str) -> str | None:
    row = conn.execute(
        """
        SELECT watermark FROM agent.job_runs
        WHERE job_name = %s AND status = 'success' AND watermark IS NOT NULL
        ORDER BY started_at DESC, job_run_id DESC LIMIT 1
        """,
        (job_name,),
    ).fetchone()
    return row[0] if row else None


def job_name(source: Source) -> str:
    return f"source:{source.name}"


def ingest_handler(
    source: Source, stats: IngestStats | None = None
) -> Callable[[JobContext], str | None]:
    stats = stats if stats is not None else IngestStats()

    def handler(ctx: JobContext) -> str | None:
        conn = ctx.conn
        since = last_watermark(conn, job_name(source))
        newest = since
        if hasattr(source, "bind"):
            source.bind(conn)  # lets a source read existing state (e.g. last stored date)
        with conn.transaction():
            for payload in source.fetch(since, ctx.clock):
                stats.fetched += 1
                raw_id = store_raw(conn, payload, ctx.clock.now())
                if raw_id is None:
                    stats.duplicates += 1
                    if hasattr(source, "relink"):
                        existing = raw_id_for_hash(conn, payload.content_hash)
                        source.relink(conn, existing, payload)
                else:
                    stats.stored += 1
                    source.normalize(conn, raw_id, payload)
                if payload.watermark is not None and (newest is None or payload.watermark > newest):
                    newest = payload.watermark
        return newest

    return handler


def ingest(source: Source, ctx: JobContext, stats: IngestStats | None = None) -> JobResult:
    """Run one source as job ``source:<name>`` (lock, logging, watermark-on-success)."""
    name = job_name(source)
    return run_job(name, ctx, {name: ingest_handler(source, stats)})
