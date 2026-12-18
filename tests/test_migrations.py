import datetime as dt

import psycopg
import pytest

from agent import migrate

pytestmark = pytest.mark.db

# Hand-written from project plan 6.2 (+ documented additions: available_at everywhere,
# dedupe keys, seq on chunks, benchmark on outcomes, channel_id on messages, structured on
# memory_items, mode on job_runs, adoption_id). A schema change must update this on purpose.
EXPECTED = {
    "raw.documents": "raw_id source external_id url fetched_at available_at content_hash payload "
    "payload_path",
    "core.prices_daily": "ticker date open high low close adj_close volume source available_at "
    "div_cash split_factor",
    "core.fundamentals": "ticker period_end metric value unit filed_at raw_id available_at",
    "core.macro_obs": "series_id obs_date value realtime_start available_at",
    "core.insider_txns": "txn_id ticker insider role txn_date code shares price filed_at raw_id "
    "dedupe_key available_at",
    "core.estimates_snap": "ticker as_of metric period consensus n_analysts available_at",
    "core.securities": "ticker cik name available_at",
    "core.company_profile": "ticker sic sic_description sector_etf available_at",
    "core.listings": "ticker first_date source available_at",
    "core.universe_members": "etf ticker weight rank reporting_period available_at",
    "agent.packets": "packet_hash run_date as_of body created_at",
    "agent.llm_spend": "spend_id at job_name model tokens_in tokens_out cost_usd batch",
    "agent.shadow_outcomes": (
        "run_id ticker horizon benchmark ticker_return benchmark_return excess measured_at"
    ),
    "agent.shadow_scores": "run_id rules ticker score rank",
    "agent.trade_claims": (
        "claim_id source source_msg_id ticker side claimed_at status syncs_seen txn_id resolved_at"
    ),
    "core.events": "event_id ticker event_type event_date known_at payload dedupe_key available_at",
    "core.broker_positions": "as_of account_alias ticker quantity cost_basis market_value "
    "available_at",
    "core.broker_txns": "txn_id account_alias trade_date action ticker quantity price amount "
    "available_at",
    # view (0023): weights only, no quantities or dollar amounts
    "core.portfolio_weights": "as_of available_at account_alias ticker weight "
    "avg_cost_per_share unrealized_return",
    # 0026: the owner's watchlist changes, and a names-only view of current holdings
    "agent.watchlist_changes": "change_id ticker action status source_msg_id proposed_at "
    "decided_at",
    "core.held_tickers": "account_alias as_of ticker available_at",
    "text.documents": "doc_id raw_id source doc_type published_at available_at known_at title "
    "trust_tier cluster_id",
    "text.doc_tickers": "doc_id ticker relevance",
    "text.chunks": "chunk_id doc_id seq section speaker header body tsv embedding embed_model",
    "text.tag_cache": "text_hash model prompt_version result created_at",
    "agent.signals": "signal_id ticker signal_type value as_of available_at evidence_ids",
    "agent.runs": "run_id job_name run_date mode prompt_version model packet_hash report_text "
    "tokens_in tokens_out cost_usd created_at pick_slots pick_eligible picks_made "
    "pick_shortfall",
    "agent.recommendations": "rec_id run_id ticker kind posted_at price_at_post thesis "
    "confidence source_clusters prompt_version price_date",
    "agent.shadow_candidates": "run_id ticker rank reason_excluded",
    "agent.outcomes": "rec_id horizon benchmark ticker_return benchmark_return excess measured_at",
    "agent.verifier_scores": "score_id run_id layer check_name score passed evidence "
    "verifier_version created_at",
    "agent.human_labels": "label_id run_id reaction note labeled_at message_id",
    "agent.adoption": "adoption_id rec_id label matched_txn_id labeled_at",
    "agent.contribution_periods": "period_id expected_date window_end status deposit_amount "
    "deposit_at",
    "agent.messages": "msg_id discord_id channel_id thread_id run_id author body sent_at",
    "agent.memory_items": "item_id kind content structured source_msg_id status created_at "
    "confirmed_at expires_at supersedes",
    "agent.change_proposals": "proposal_id diagnosis diff replay_results status created_at "
    "decided_at",
    "agent.job_runs": "job_run_id job_name mode started_at finished_at status watermark error "
    "tokens cost_usd",
    "agent.schedule_slots": "slot_id job_name due_at deadline_at status run_id resolved_at",
    "agent.away_periods": "away_id start_at end_at note",
}


def _actual_schema(conn) -> dict[str, set[str]]:
    rows = conn.execute(
        """
        SELECT table_schema || '.' || table_name, column_name
        FROM information_schema.columns
        WHERE table_schema IN ('raw', 'core', 'text', 'agent')
        """
    ).fetchall()
    out: dict[str, set[str]] = {}
    for table, column in rows:
        out.setdefault(table, set()).add(column)
    return out


def test_schema_snapshot(conn):
    actual = _actual_schema(conn)
    expected = {t: set(cols.split()) for t, cols in EXPECTED.items()}
    assert sorted(actual) == sorted(expected), "table list differs"
    for table in expected:
        assert actual[table] == expected[table], table


def test_rerun_is_noop(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        assert migrate.migrate(c) == []
        names = [r[0] for r in c.execute("SELECT filename FROM schema_migrations ORDER BY 1")]
    assert names == [m.name for m in migrate.discover()]


def test_changed_migration_detected(conn):
    first = migrate.discover()[0].name
    conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE filename = %s", (first,))
    with pytest.raises(migrate.MigrationError, match="changed after it was applied"):
        migrate.migrate(conn)


def test_vector_extension_and_indexes(conn):
    assert conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
    indexes = dict(
        conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'text'"
        ).fetchall()
    )
    assert "USING gin (tsv)" in indexes["chunks_tsv_idx"]
    assert "USING hnsw (embedding vector_cosine_ops)" in indexes["chunks_embedding_idx"]


def test_every_core_and_text_table_has_available_at(conn):
    for table, cols in EXPECTED.items():
        if table.startswith(("core.", "raw.")) or table == "text.documents":
            assert "available_at" in cols.split(), table


def test_raw_documents_are_immutable(conn):
    now = dt.datetime(2026, 1, 2, 9, tzinfo=dt.UTC)
    raw_id = conn.execute(
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('test', %s, %s, 'h1', '{}') RETURNING raw_id",
        (now, now),
    ).fetchone()[0]
    with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
        conn.execute("UPDATE raw.documents SET source='x' WHERE raw_id=%s", (raw_id,))


def test_duplicate_content_hash_rejected(conn):
    now = dt.datetime(2026, 1, 2, 9, tzinfo=dt.UTC)
    insert = (
        "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash, payload)"
        " VALUES ('test', %s, %s, 'dup', '{}')"
    )
    conn.execute(insert, (now, now))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(insert, (now, now))


def test_tsv_generated(conn):
    now = dt.datetime(2026, 1, 2, 9, tzinfo=dt.UTC)
    doc = conn.execute(
        "INSERT INTO text.documents (source, doc_type, available_at, known_at, trust_tier)"
        " VALUES ('test', 'news', %s, %s, 1) RETURNING doc_id",
        (now, now),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO text.chunks (doc_id, seq, header, body, embed_model)"
        " VALUES (%s, 0, '[NVDA | test]', 'Data center demand accelerated', 'none')",
        (doc,),
    )
    hit = conn.execute(
        "SELECT count(*) FROM text.chunks WHERE tsv @@ plainto_tsquery('english', 'demand')"
    ).fetchone()[0]
    assert hit == 1


@pytest.mark.parametrize("name", ["agent", "postgres", "agent_test_backup"])
def test_recreate_refuses_non_test_databases(name):
    from agent import db

    with pytest.raises(db.DatabaseGuardError):
        db.recreate_test_database(f"host=127.0.0.1 dbname={name}")


def test_bad_migration_name_rejected(tmp_path):
    (tmp_path / "1_bad.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="bad migration file name"):
        migrate.discover(tmp_path)
