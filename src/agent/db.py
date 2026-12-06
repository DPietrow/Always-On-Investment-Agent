"""Database connection helpers and advisory locks.

Connection strings are built at runtime from config.yaml and Credential Manager (project plan
6.4); nothing is stored in the repo. ``AGENT_TEST_DSN`` overrides the *test* database only
(used by CI's throwaway service container).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agent.config import AppConfig, load_config
from agent.secrets import get_secret

Target = Literal["test", "live"]
APP_NAME = "investment-agent"


class DatabaseGuardError(RuntimeError):
    """Refused a destructive operation on a database that is not the test database."""


def owner_dsn(target: Target, cfg: AppConfig | None = None) -> str:
    """DSN for the owner (admin) role on the test or live database."""
    if target == "test" and os.environ.get("AGENT_TEST_DSN"):
        return os.environ["AGENT_TEST_DSN"]
    cfg = cfg or load_config()
    dbname = cfg.database.test_db if target == "test" else cfg.database.live_db
    return make_conninfo(
        host=cfg.database.host,
        port=cfg.database.port,
        user=cfg.database.owner_user,
        password=get_secret("pg-owner"),
        dbname=dbname,
        application_name=APP_NAME,
    )


def role_dsn(role: str, target: Target, cfg: AppConfig | None = None) -> str:
    """DSN for a least-privilege job role; its password lives at investment-agent/pg-<role>."""
    cfg = cfg or load_config()
    dbname = cfg.database.test_db if target == "test" else cfg.database.live_db
    return make_conninfo(
        host=cfg.database.host,
        port=cfg.database.port,
        user=role,
        password=get_secret(f"pg-{role}"),
        dbname=dbname,
        application_name=APP_NAME,
    )


def dbname_of(dsn: str) -> str:
    return conninfo_to_dict(dsn)["dbname"]


def maintenance_dsn(dsn: str) -> str:
    """Same server and credentials, connected to the ``postgres`` maintenance database."""
    return make_conninfo(dsn, dbname="postgres")


def database_exists(dsn: str) -> bool:
    with psycopg.connect(maintenance_dsn(dsn), autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (dbname_of(dsn),)
        ).fetchone()
    return row is not None


def ensure_database(dsn: str) -> bool:
    """Create the database named in ``dsn`` if it does not exist. Returns True if created."""
    if database_exists(dsn):
        return False
    with psycopg.connect(maintenance_dsn(dsn), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname_of(dsn))))
    return True


def recreate_test_database(dsn: str) -> None:
    """Drop and recreate the test database. Refuses anything not named ``*_test``."""
    name = dbname_of(dsn)
    if not name.endswith("_test"):
        raise DatabaseGuardError(f"refusing to drop non-test database {name!r}")
    with psycopg.connect(maintenance_dsn(dsn), autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def advisory_lock_key(name: str) -> int:
    """Stable signed 64-bit key for ``pg_advisory_lock`` derived from a job name."""
    digest = hashlib.blake2b(name.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


@contextmanager
def try_advisory_lock(conn: psycopg.Connection, name: str) -> Iterator[bool]:
    """Session-level advisory lock; yields False (without waiting) if another session holds it."""
    key = advisory_lock_key(name)
    acquired = bool(conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0])
    try:
        yield acquired
    finally:
        if acquired:
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
