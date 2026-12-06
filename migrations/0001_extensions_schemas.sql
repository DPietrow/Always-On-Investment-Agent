-- P0.5: extension and schemas (project plan 6.1).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS raw;    -- immutable fetched payloads
CREATE SCHEMA IF NOT EXISTS core;   -- structured facts
CREATE SCHEMA IF NOT EXISTS text;   -- documents, ticker links, chunks (vectors + full-text)
CREATE SCHEMA IF NOT EXISTS agent;  -- signals, runs, ledger, scores, memory, messages, schedule

-- Nobody but the owner creates objects anywhere.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
