-- P0.6: least-privilege roles (project plan 6.3). Roles are cluster-wide; grants are per
-- database. Passwords are set by setup (stored in Credential Manager), never here.
-- tests/test_permissions.py holds the authoritative expected matrix.

DO $$
DECLARE r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['ingest_writer', 'broker_sync', 'agent_reader', 'evaluator'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format(
                'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS',
                r);
        END IF;
    END LOOP;
END
$$;

-- Only the four job roles (and the owner) may connect.
DO $$
BEGIN
    EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format(
        'GRANT CONNECT ON DATABASE %I TO ingest_writer, broker_sync, agent_reader, evaluator',
        current_database());
END
$$;

-- ---------- ingest_writer: write raw, core (except broker), text; derive signals ----------
GRANT USAGE ON SCHEMA raw, core, text, agent TO ingest_writer;
GRANT SELECT, INSERT ON raw.documents TO ingest_writer;   -- raw is append-only
GRANT SELECT, INSERT, UPDATE ON
    core.prices_daily, core.fundamentals, core.macro_obs, core.insider_txns,
    core.estimates_snap, core.events
    TO ingest_writer;
GRANT SELECT, INSERT, UPDATE, DELETE ON text.documents, text.doc_tickers, text.chunks
    TO ingest_writer;                                     -- re-chunk / re-embed
GRANT SELECT, INSERT, UPDATE ON agent.signals TO ingest_writer;

-- ---------- broker_sync: core.broker_* only ----------
GRANT USAGE ON SCHEMA core, agent TO broker_sync;
GRANT SELECT, INSERT, UPDATE ON core.broker_positions, core.broker_txns TO broker_sync;

-- ---------- agent_reader: read facts and text, write the run's own outputs ----------
GRANT USAGE ON SCHEMA core, text, agent TO agent_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA core TO agent_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA text TO agent_reader;
GRANT SELECT ON agent.signals, agent.contribution_periods TO agent_reader;
GRANT SELECT, INSERT, UPDATE ON agent.runs TO agent_reader;
GRANT SELECT, INSERT ON
    agent.recommendations, agent.shadow_candidates, agent.messages, agent.human_labels,
    agent.memory_items, agent.away_periods
    TO agent_reader;

-- ---------- evaluator: read everything in agent; write scores, outcomes, proposals ----------
GRANT USAGE ON SCHEMA core, agent TO evaluator;
GRANT SELECT ON ALL TABLES IN SCHEMA agent TO evaluator;
GRANT SELECT ON core.prices_daily TO evaluator;          -- outcome measurement
GRANT INSERT ON agent.verifier_scores, agent.adoption TO evaluator;
GRANT INSERT, UPDATE ON agent.outcomes, agent.change_proposals TO evaluator;

-- ---------- every job role logs its own runs ----------
GRANT SELECT, INSERT, UPDATE ON agent.job_runs
    TO ingest_writer, broker_sync, agent_reader, evaluator;

-- ---------- memory items: the agent may only *propose* (owner confirms with a reaction) ----------
ALTER TABLE agent.memory_items ENABLE ROW LEVEL SECURITY;
CREATE POLICY memory_items_read ON agent.memory_items
    FOR SELECT TO agent_reader, evaluator USING (true);
CREATE POLICY memory_items_propose ON agent.memory_items
    FOR INSERT TO agent_reader
    WITH CHECK (status = 'proposed' AND confirmed_at IS NULL AND supersedes IS NULL);
