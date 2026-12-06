-- P1.12 fix: when a ticker started trading (Tiingo metadata). Lets the gap check tell
-- "not listed yet" apart from "data missing".
CREATE TABLE core.listings (
    ticker        text        PRIMARY KEY,
    first_date    date        NOT NULL,
    source        text        NOT NULL,
    available_at  timestamptz NOT NULL
);

GRANT SELECT, INSERT, UPDATE ON core.listings TO ingest_writer;
GRANT SELECT ON core.listings TO agent_reader;
