-- P2.1: daily packets (hashed, stored, replayable) and company profiles (SIC -> sector ETF).

CREATE TABLE agent.packets (
    packet_hash  text        PRIMARY KEY,
    run_date     date        NOT NULL,
    as_of        timestamptz NOT NULL,
    body         jsonb       NOT NULL,
    created_at   timestamptz NOT NULL
);
CREATE INDEX packets_run_date_idx ON agent.packets (run_date);

CREATE TABLE core.company_profile (
    ticker           text        PRIMARY KEY,
    sic              integer,
    sic_description  text,
    sector_etf       text,
    available_at     timestamptz NOT NULL
);
CREATE INDEX company_profile_available_idx ON core.company_profile (available_at);

GRANT SELECT, INSERT ON agent.packets TO agent_reader;
GRANT SELECT ON agent.packets TO evaluator;
GRANT SELECT, INSERT, UPDATE ON core.company_profile TO ingest_writer;
GRANT SELECT ON core.company_profile TO agent_reader;
