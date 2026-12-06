-- Discovery universe: the largest holdings of each tracked sector ETF, from SEC N-PORT filings.
-- Point-in-time: a member counts from its filing's availability, so a simulated date only sees
-- holdings reports filed before it.
CREATE TABLE core.universe_members (
    etf               text        NOT NULL,
    ticker            text        NOT NULL,
    weight            numeric,
    rank              integer     NOT NULL,
    reporting_period  date        NOT NULL,
    available_at      timestamptz NOT NULL,
    PRIMARY KEY (etf, reporting_period, ticker)
);
CREATE INDEX universe_members_available_idx ON core.universe_members (available_at);
GRANT SELECT, INSERT, UPDATE ON core.universe_members TO ingest_writer;
GRANT SELECT ON core.universe_members TO agent_reader;
