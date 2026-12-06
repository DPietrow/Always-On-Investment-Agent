-- P1.8: cache of LLM disambiguation results for ticker tagging, keyed by a hash of the
-- snippet + candidates, so the same ambiguous text is never sent twice.
CREATE TABLE text.tag_cache (
    text_hash       text        PRIMARY KEY,
    model           text        NOT NULL,
    prompt_version  text        NOT NULL,
    result          jsonb       NOT NULL,
    created_at      timestamptz NOT NULL
);

GRANT SELECT, INSERT, UPDATE, DELETE ON text.tag_cache TO ingest_writer;
GRANT SELECT ON text.tag_cache TO agent_reader;
