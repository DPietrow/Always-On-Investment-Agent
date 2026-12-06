-- P1.4 / P1.8: SEC ticker <-> CIK <-> company-name reference (company_tickers.json).
CREATE TABLE core.securities (
    ticker        text        PRIMARY KEY,
    cik           integer     NOT NULL,
    name          text        NOT NULL,
    available_at  timestamptz NOT NULL
);
CREATE INDEX securities_cik_idx ON core.securities (cik);
CREATE INDEX securities_available_idx ON core.securities (available_at);

GRANT SELECT, INSERT, UPDATE ON core.securities TO ingest_writer;
GRANT SELECT ON core.securities TO agent_reader;
