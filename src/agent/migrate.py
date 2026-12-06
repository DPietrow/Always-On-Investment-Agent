"""Numbered SQL migrations recorded in ``public.schema_migrations``.

Files in ``migrations/`` named ``NNNN_description.sql`` are applied in order, each in its own
transaction. An applied file whose contents later change is an error (write a new migration
instead). Running again is a no-op.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

from agent.clock import Clock, SystemClock
from agent.db import try_advisory_lock

NAME_RE = re.compile(r"^\d{4}_[a-z0-9_]+\.sql$")
LOCK_NAME = "agent-migrate"


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def migrations_dir() -> Path:
    override = os.environ.get("AGENT_MIGRATIONS_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "migrations"


def discover(directory: Path | None = None) -> list[Migration]:
    directory = directory or migrations_dir()
    if not directory.is_dir():
        raise MigrationError(f"migrations directory not found: {directory}")
    found = []
    for path in sorted(directory.glob("*.sql")):
        if not NAME_RE.match(path.name):
            raise MigrationError(f"bad migration file name: {path.name}")
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        found.append(Migration(path.name, text))
    numbers = [m.name[:4] for m in found]
    if len(numbers) != len(set(numbers)):
        raise MigrationError("duplicate migration numbers")
    return found


_BOOTSTRAP = """
CREATE TABLE IF NOT EXISTS public.schema_migrations (
    filename    text        PRIMARY KEY,
    checksum    text        NOT NULL,
    applied_at  timestamptz NOT NULL
)
"""


def applied(conn: psycopg.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT filename, checksum FROM public.schema_migrations").fetchall()
    return dict(rows)


def migrate(
    conn: psycopg.Connection,
    directory: Path | None = None,
    clock: Clock | None = None,
) -> list[str]:
    """Apply pending migrations. Returns the names applied (empty when up to date)."""
    clock = clock or SystemClock()
    pending = discover(directory)
    with try_advisory_lock(conn, LOCK_NAME) as got_lock:
        if not got_lock:
            raise MigrationError("another migration run holds the lock")
        with conn.transaction():
            conn.execute(_BOOTSTRAP)
        done = applied(conn)
        unknown = set(done) - {m.name for m in pending}
        if unknown:
            raise MigrationError(f"database has migrations missing from disk: {sorted(unknown)}")
        newly: list[str] = []
        for m in pending:
            if m.name in done:
                if done[m.name] != m.checksum:
                    raise MigrationError(f"{m.name} changed after it was applied")
                continue
            with conn.transaction():
                conn.execute(m.sql)
                conn.execute(
                    "INSERT INTO public.schema_migrations (filename, checksum, applied_at)"
                    " VALUES (%s, %s, %s)",
                    (m.name, m.checksum, clock.now()),
                )
            newly.append(m.name)
        return newly
