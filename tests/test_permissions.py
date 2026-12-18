"""P0.6 permission matrix: every role x every table x {SELECT, INSERT, UPDATE, DELETE}.

EXPECTED is the specification (project plan 6.3 plus documented additions); anything not
listed must be denied. Real attempts run via SET ROLE inside rolled-back transactions.
"""

import datetime as dt

import psycopg
import pytest
from psycopg import sql

pytestmark = pytest.mark.db

ROLES = [
    "ingest_writer",
    "broker_sync",
    "agent_reader",
    "evaluator",
    "scheduler",
    "backup",
    "chat_reader",
]
PRIVS = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
CORE = [
    "core.prices_daily",
    "core.fundamentals",
    "core.macro_obs",
    "core.insider_txns",
    "core.estimates_snap",
    "core.securities",
    "core.company_profile",
    "core.listings",
    "core.universe_members",
    "core.events",
    "core.broker_positions",
    "core.broker_txns",
]
TEXT = ["text.documents", "text.doc_tickers", "text.chunks", "text.tag_cache"]
AGENT = [
    "agent.signals",
    "agent.runs",
    "agent.recommendations",
    "agent.shadow_candidates",
    "agent.outcomes",
    "agent.verifier_scores",
    "agent.human_labels",
    "agent.adoption",
    "agent.contribution_periods",
    "agent.messages",
    "agent.memory_items",
    "agent.change_proposals",
    "agent.job_runs",
    "agent.schedule_slots",
    "agent.away_periods",
    "agent.packets",
    "agent.trade_claims",
    "agent.shadow_outcomes",
    "agent.shadow_scores",
    "agent.llm_spend",
    "agent.watchlist_changes",
]
ALL_TABLES = ["raw.documents", *CORE, *TEXT, *AGENT]

R, RI, RIU, RIUD = (
    {"SELECT"},
    {"SELECT", "INSERT"},
    {"SELECT", "INSERT", "UPDATE"},
    {"SELECT", "INSERT", "UPDATE", "DELETE"},
)
JOB_LOG = {"agent.job_runs": RIU}

EXPECTED: dict[str, dict[str, set[str]]] = {
    "ingest_writer": {
        "raw.documents": RI,
        **{t: RIU for t in CORE if "broker" not in t},
        **{t: RIUD for t in TEXT},
        "agent.signals": RIU,
        "agent.watchlist_changes": R,  # follows the owner's watchlist (migration 0026)
        **JOB_LOG,
    },
    "broker_sync": {
        "core.broker_positions": RIU,
        "core.broker_txns": RIU,
        "agent.trade_claims": RIU,
        "agent.contribution_periods": RIU,
        "agent.messages": {"INSERT"},  # records its #chat questions (migration 0024)
        **JOB_LOG,
    },
    "agent_reader": {
        **{t: R for t in CORE},
        **{t: R for t in TEXT},
        "agent.signals": R,
        "agent.contribution_periods": R,
        "agent.runs": RIU,
        "agent.recommendations": RI,
        "agent.shadow_candidates": RI,
        "agent.messages": RI,
        "agent.human_labels": RI,
        "agent.memory_items": RI,
        "agent.away_periods": RI,
        "agent.packets": RI,
        "agent.trade_claims": RI,  # + UPDATE (status, resolved_at) only: see below
        "agent.watchlist_changes": R,  # writes only through the 0026 functions (✅ / ❌)
        **JOB_LOG,
    },
    "evaluator": {
        "core.prices_daily": R,
        "core.broker_txns": R,  # P6.6 adoption labels
        "core.broker_positions": R,
        "core.company_profile": R,  # P7.1 sector benchmark per pick
        **{t: R for t in AGENT},
        "agent.verifier_scores": RI,
        "agent.adoption": RI,
        "agent.outcomes": RIU,
        "agent.shadow_outcomes": RI,
        "agent.shadow_scores": RI,  # screen rules in shadow (migration 0029)
        "core.securities": R,
        "core.universe_members": R,
        "agent.llm_spend": RI,
        "agent.change_proposals": RIU,
        **JOB_LOG,
    },
    "scheduler": {
        "agent.schedule_slots": RIU,
        "agent.away_periods": R,
        "agent.runs": R,
        **JOB_LOG,
    },
    "backup": {},  # reads only through SET ROLE pg_read_all_data (NOINHERIT)
    # H15 (migration 0023): the chat tools' login. Weights only (plan 10.5): no broker tables
    # and no contribution amounts; portfolio weights come from the core.portfolio_weights view.
    "chat_reader": {
        **{t: R for t in CORE if "broker" not in t},
        "text.documents": R,
        "text.doc_tickers": R,
        "text.chunks": R,
        "agent.signals": R,
        "agent.runs": R,
        "agent.recommendations": R,
        "agent.shadow_candidates": R,
        "agent.packets": R,
        "agent.messages": R,
    },
}
SCHEMA_USAGE = {
    "ingest_writer": {"raw", "core", "text", "agent"},
    "broker_sync": {"core", "agent"},
    "agent_reader": {"core", "text", "agent"},
    "evaluator": {"core", "agent"},
    "scheduler": {"agent"},
    "backup": set(),
    "chat_reader": {"core", "text", "agent"},
}


def test_spec_covers_every_table(conn):
    tables = {
        f"{s}.{t}"
        for s, t in conn.execute(
            "SELECT schemaname, tablename FROM pg_tables"
            " WHERE schemaname IN ('raw','core','text','agent')"
        ).fetchall()
    }
    assert tables == set(ALL_TABLES), "new table? add it to ALL_TABLES and EXPECTED"


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("table", ALL_TABLES)
def test_table_privilege_matrix(conn, role, table):
    expected = EXPECTED[role].get(table, set())
    for priv in PRIVS:
        has = conn.execute(
            "SELECT has_table_privilege(%s, %s, %s)", (role, table, priv)
        ).fetchone()[0]
        assert has == (priv in expected), f"{role} {priv} {table}: got {has}"


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("schema", ["raw", "core", "text", "agent", "public"])
def test_schema_privileges(conn, role, schema):
    usage = conn.execute("SELECT has_schema_privilege(%s, %s, 'USAGE')", (role, schema)).fetchone()[
        0
    ]
    create = conn.execute(
        "SELECT has_schema_privilege(%s, %s, 'CREATE')", (role, schema)
    ).fetchone()[0]
    assert create is False, f"{role} must not CREATE in {schema}"
    if schema != "public":
        assert usage == (schema in SCHEMA_USAGE[role])


@pytest.mark.parametrize("role", ROLES)
def test_roles_are_unprivileged(conn, role):
    row = conn.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolbypassrls FROM pg_roles WHERE rolname=%s",
        (role,),
    ).fetchone()
    assert row == (False, False, False, False)


@pytest.mark.parametrize("role", ROLES)
def test_no_access_to_migration_ledger(conn, role):
    assert not conn.execute(
        "SELECT has_table_privilege(%s, 'public.schema_migrations', 'SELECT')", (role,)
    ).fetchone()[0]


# ---------- real attempts ----------

NOW = dt.datetime(2026, 3, 2, 18, tzinfo=dt.UTC)


def _as(conn, role):
    conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))


def _denied(conn, role, statement, params=()):
    with conn.transaction():
        _as(conn, role)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(statement, params)
        conn.execute("RESET ROLE")


def _allowed(conn, role, statement, params=()):
    with conn.transaction():
        _as(conn, role)
        conn.execute(statement, params)
        conn.execute("RESET ROLE")


PRICE = (
    "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
    " VALUES ('TEST', '2026-03-02', 1, 'test', %s)"
)


def test_agent_reader_cannot_insert_core(conn):
    _denied(conn, "agent_reader", PRICE, (NOW,))


def test_ingest_writer_cannot_read_recommendations_or_outcomes(conn):
    _denied(conn, "ingest_writer", "SELECT * FROM agent.recommendations")
    _denied(conn, "ingest_writer", "SELECT * FROM agent.outcomes")


def test_ingest_writer_writes_core_and_raw_but_cannot_change_raw(conn):
    _allowed(conn, "ingest_writer", PRICE, (NOW,))
    _allowed(
        conn,
        "ingest_writer",
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('t', %s, %s, 'perm-test', '{}')",
        (NOW, NOW),
    )
    _denied(conn, "ingest_writer", "UPDATE raw.documents SET source = 'x'")
    _denied(conn, "ingest_writer", "DELETE FROM raw.documents")


def test_broker_sync_only_touches_broker_tables(conn):
    _allowed(
        conn,
        "broker_sync",
        "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity, available_at)"
        " VALUES (%s, 'taxable', 'TEST', 1, %s)",
        (NOW, NOW),
    )
    _denied(conn, "broker_sync", PRICE, (NOW,))
    _denied(conn, "broker_sync", "SELECT * FROM core.prices_daily")
    _denied(conn, "broker_sync", "SELECT * FROM agent.memory_items")


def test_ingest_writer_cannot_write_broker_tables(conn):
    _denied(
        conn,
        "ingest_writer",
        "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, available_at)"
        " VALUES ('x', 'taxable', '2026-03-02', 'BUY', %s)",
        (NOW,),
    )


def _run_id(conn) -> int:
    return conn.execute(
        "INSERT INTO agent.runs (job_name, run_date, mode, created_at)"
        " VALUES ('report', '2026-03-02', 'simulated', %s) RETURNING run_id",
        (NOW,),
    ).fetchone()[0]


def test_evaluator_scores_but_cannot_write_recommendations(conn):
    run_id = _run_id(conn)
    _allowed(
        conn,
        "evaluator",
        "INSERT INTO agent.verifier_scores (run_id, layer, check_name, passed, verifier_version,"
        " created_at) VALUES (%s, 1, 'citations', true, 'v0', %s)",
        (run_id, NOW),
    )
    _denied(
        conn,
        "evaluator",
        "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
        " VALUES (%s, 'TEST', 'pick', %s)",
        (run_id, NOW),
    )
    _denied(conn, "evaluator", PRICE, (NOW,))


def test_agent_reader_cannot_change_or_delete_recommendations(conn):
    run_id = _run_id(conn)
    _allowed(
        conn,
        "agent_reader",
        "INSERT INTO agent.recommendations (run_id, ticker, kind, posted_at)"
        " VALUES (%s, 'TEST', 'pick', %s)",
        (run_id, NOW),
    )
    _denied(conn, "agent_reader", "UPDATE agent.recommendations SET posted_at = posted_at")
    _denied(conn, "agent_reader", "DELETE FROM agent.recommendations")


MEMORY = (
    "INSERT INTO agent.memory_items (kind, content, status, created_at, confirmed_at)"
    " VALUES ('constraint', 'no defense stocks', %s, %s, %s)"
)


def test_agent_reader_may_only_propose_memory(conn):
    _allowed(conn, "agent_reader", MEMORY, ("proposed", NOW, None))
    _denied(conn, "agent_reader", MEMORY, ("active", NOW, NOW))
    _denied(conn, "agent_reader", "UPDATE agent.memory_items SET status = 'active'")
    _denied(conn, "agent_reader", "DELETE FROM agent.memory_items")


@pytest.mark.parametrize("role", ROLES)
def test_no_role_can_create_tables(conn, role):
    _denied(conn, role, "CREATE TABLE core.sneaky (x int)")


def test_only_backup_reads_all_data(conn):
    members = {
        r
        for (r,) in conn.execute(
            "SELECT m.rolname FROM pg_auth_members a JOIN pg_roles g ON g.oid = a.roleid"
            " JOIN pg_roles m ON m.oid = a.member WHERE g.rolname = 'pg_read_all_data'"
            " AND NOT m.rolsuper"
        )
    }
    assert members <= {"backup", "agent_owner"}
    assert "backup" in members


def test_reader_updates_only_claim_status(conn):
    cols = {
        c: conn.execute(
            "SELECT has_column_privilege('agent_reader', 'agent.trade_claims', %s, 'UPDATE')",
            (c,),
        ).fetchone()[0]
        for c in ("status", "resolved_at", "ticker", "side", "txn_id", "source")
    }
    assert cols == {
        "status": True,
        "resolved_at": True,
        "ticker": False,
        "side": False,
        "txn_id": False,
        "source": False,
    }
