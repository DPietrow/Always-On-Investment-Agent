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


@pytest.fixture
def conn(migrated_dsn: str):
    """A connection whose work is rolled back after the test."""
    with psycopg.connect(migrated_dsn) as c:
        yield c
        c.rollback()
