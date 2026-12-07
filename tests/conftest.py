"""Shared fixtures. Database tests run against the *test* database only.

Locally that is ``agent_test`` on the configured PostgreSQL (owner credentials from Credential
Manager); in CI it is the throwaway service container named by ``AGENT_TEST_DSN``. The test
database is dropped and recreated once per session. If no database is reachable, DB tests
fail loudly rather than skip.
"""

from __future__ import annotations

import psycopg
import pytest

from agent import db, migrate


@pytest.fixture(scope="session")
def test_dsn() -> str:
    return db.owner_dsn("test")


@pytest.fixture(scope="session")
def migrated_dsn(test_dsn: str) -> str:
    db.recreate_test_database(test_dsn)
    with psycopg.connect(test_dsn) as conn:
        migrate.migrate(conn)
    return test_dsn


@pytest.fixture(scope="session")
def reader_dsn(migrated_dsn: str) -> str:
    """A genuine agent_reader login (never owner + SET ROLE, which a query could undo)."""
    import os

    from psycopg.conninfo import make_conninfo

    if os.environ.get("AGENT_TEST_DSN"):  # CI: throwaway container, CI-only password
        with psycopg.connect(migrated_dsn, autocommit=True) as c:
            c.execute("ALTER ROLE agent_reader WITH PASSWORD 'ci-only-agent_reader'")
        return make_conninfo(migrated_dsn, user="agent_reader", password="ci-only-agent_reader")
    return make_conninfo(db.role_dsn("agent_reader", "test"), dbname=db.dbname_of(migrated_dsn))


@pytest.fixture(scope="session")
def chat_dsn(migrated_dsn: str) -> str:
    """A genuine chat_reader login: the chat tools' role (no broker tables)."""
    import os

    from psycopg.conninfo import make_conninfo

    if os.environ.get("AGENT_TEST_DSN"):  # CI: throwaway container, CI-only password
        with psycopg.connect(migrated_dsn, autocommit=True) as c:
            c.execute("ALTER ROLE chat_reader WITH PASSWORD 'ci-only-chat_reader'")
        return make_conninfo(migrated_dsn, user="chat_reader", password="ci-only-chat_reader")
    return make_conninfo(db.role_dsn("chat_reader", "test"), dbname=db.dbname_of(migrated_dsn))


@pytest.fixture
def conn(migrated_dsn: str):
    """A connection whose work is rolled back after the test."""
    with psycopg.connect(migrated_dsn) as c:
        yield c
        c.rollback()


@pytest.fixture(scope="session")
def role_dsn(migrated_dsn: str):
    """``role_dsn(role)`` -> a genuine login for a job role on the test database."""
    import os

    from psycopg.conninfo import make_conninfo

    def get(role: str) -> str:
        if os.environ.get("AGENT_TEST_DSN"):  # CI: throwaway container, CI-only passwords
            with psycopg.connect(migrated_dsn, autocommit=True) as c:
                c.execute(f"ALTER ROLE {role} WITH PASSWORD 'ci-only-{role}'")
            return make_conninfo(migrated_dsn, user=role, password=f"ci-only-{role}")
        return make_conninfo(db.role_dsn(role, "test"), dbname=db.dbname_of(migrated_dsn))

    return get
