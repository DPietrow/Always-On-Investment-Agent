-- P0.5: raw store and structured facts (project plan 6.2).
-- Every row records when it became knowable (available_at); timestamps are always supplied
-- by the application clock, never by database defaults, so simulations stay consistent.

CREATE TABLE raw.documents (
    raw_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source        text        NOT NULL,
    external_id   text,
    url           text,
    fetched_at    timestamptz NOT NULL,
    available_at  timestamptz NOT NULL,
    content_hash  text        NOT NULL UNIQUE,
    payload       jsonb,
    payload_path  text,
    CONSTRAINT documents_payload_present CHECK (payload IS NOT NULL OR payload_path IS NOT NULL)
);
CREATE INDEX documents_source_available_idx ON raw.documents (source, available_at);
CREATE INDEX documents_available_idx ON raw.documents (available_at);

-- Raw data is immutable (design principle 8).
CREATE FUNCTION raw.forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'raw.% is immutable', TG_TABLE_NAME;
END
$$;
CREATE TRIGGER documents_immutable
    BEFORE UPDATE OR DELETE ON raw.documents
    FOR EACH ROW EXECUTE FUNCTION raw.forbid_change();

CREATE TABLE core.prices_daily (
    ticker        text        NOT NULL,
    date          date        NOT NULL,
    open          numeric,
    high          numeric,
    low           numeric,
    close         numeric,
    adj_close     numeric,
    volume        bigint,
    source        text        NOT NULL,
    available_at  timestamptz NOT NULL,
    PRIMARY KEY (ticker, date)
);
CREATE INDEX prices_daily_available_idx ON core.prices_daily (available_at);

CREATE TABLE core.fundamentals (
    ticker        text        NOT NULL,
    period_end    date        NOT NULL,
    metric        text        NOT NULL,
    value         numeric,
    unit          text,
    filed_at      timestamptz NOT NULL,
    raw_id        bigint REFERENCES raw.documents (raw_id),
    available_at  timestamptz NOT NULL,
    PRIMARY KEY (ticker, period_end, metric, filed_at)
);
CREATE INDEX fundamentals_ticker_period_idx ON core.fundamentals (ticker, period_end);
CREATE INDEX fundamentals_available_idx ON core.fundamentals (available_at);

CREATE TABLE core.macro_obs (
    series_id       text        NOT NULL,
    obs_date        date        NOT NULL,
    value           numeric,
    realtime_start  date        NOT NULL,
    available_at    timestamptz NOT NULL,
    PRIMARY KEY (series_id, obs_date, realtime_start)
);
CREATE INDEX macro_obs_available_idx ON core.macro_obs (available_at);

CREATE TABLE core.insider_txns (
    txn_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker        text        NOT NULL,
    insider       text        NOT NULL,
    role          text,
    txn_date      date        NOT NULL,
    code          text        NOT NULL,
    shares        numeric,
    price         numeric,
    filed_at      timestamptz NOT NULL,
    raw_id        bigint REFERENCES raw.documents (raw_id),
    dedupe_key    text        NOT NULL UNIQUE,
    available_at  timestamptz NOT NULL
);
CREATE INDEX insider_txns_ticker_date_idx ON core.insider_txns (ticker, txn_date);
CREATE INDEX insider_txns_available_idx ON core.insider_txns (available_at);

-- One snapshot per ticker/day/metric, never overwritten. After the 2026-12-06 revision this
-- holds recommendation trends, earnings surprises and basic metrics (value in `consensus`).
CREATE TABLE core.estimates_snap (
    ticker        text        NOT NULL,
    as_of         date        NOT NULL,
    metric        text        NOT NULL,
    period        text        NOT NULL,
    consensus     numeric,
    n_analysts    integer,
    available_at  timestamptz NOT NULL,
    PRIMARY KEY (ticker, as_of, metric, period)
);
CREATE INDEX estimates_snap_available_idx ON core.estimates_snap (available_at);

CREATE TABLE core.events (
    event_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker        text,
    event_type    text        NOT NULL,
    event_date    date        NOT NULL,
    known_at      timestamptz NOT NULL,
    payload       jsonb,
    dedupe_key    text        NOT NULL UNIQUE,
    available_at  timestamptz NOT NULL
);
CREATE INDEX events_ticker_date_idx ON core.events (ticker, event_date);
CREATE INDEX events_available_idx ON core.events (available_at);

CREATE TABLE core.broker_positions (
    as_of          timestamptz NOT NULL,
    account_alias  text        NOT NULL,
    ticker         text        NOT NULL,
    quantity       numeric     NOT NULL,
    cost_basis     numeric,
    market_value   numeric,
    available_at   timestamptz NOT NULL,
    PRIMARY KEY (as_of, account_alias, ticker)
);
CREATE INDEX broker_positions_ticker_asof_idx ON core.broker_positions (ticker, as_of);
CREATE INDEX broker_positions_available_idx ON core.broker_positions (available_at);

CREATE TABLE core.broker_txns (
    txn_id         text        PRIMARY KEY,
    account_alias  text        NOT NULL,
    trade_date     date        NOT NULL,
    action         text        NOT NULL,
    ticker         text,
    quantity       numeric,
    price          numeric,
    amount         numeric,
    available_at   timestamptz NOT NULL
);
CREATE INDEX broker_txns_ticker_date_idx ON core.broker_txns (ticker, trade_date);
CREATE INDEX broker_txns_available_idx ON core.broker_txns (available_at);
