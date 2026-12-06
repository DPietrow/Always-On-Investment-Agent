-- P6.3: reconciliation of chat trade claims with broker data (project plan 10.2).
--   open       the owner said they traded; waiting for a broker sync to show it
--   confirmed  a matching broker transaction was seen (txn_id set)
--   asked      not seen after two syncs: the agent asked the owner in chat
--   unclaimed  a broker trade with no chat claim: the next report asks about it
--   mentioned  an unclaimed trade the report has asked about
CREATE TABLE agent.trade_claims (
    claim_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source         text        NOT NULL CHECK (source IN ('chat', 'broker')),
    source_msg_id  bigint REFERENCES agent.messages (msg_id),
    ticker         text        NOT NULL,
    side           text        NOT NULL CHECK (side IN ('buy', 'sell')),
    claimed_at     timestamptz NOT NULL,
    status         text        NOT NULL
                   CHECK (status IN ('open', 'confirmed', 'asked', 'unclaimed', 'mentioned')),
    syncs_seen     integer     NOT NULL DEFAULT 0,
    txn_id         text UNIQUE REFERENCES core.broker_txns (txn_id),
    resolved_at    timestamptz
);
CREATE INDEX trade_claims_status_idx ON agent.trade_claims (status);

-- chat (agent_reader) records claims and marks unclaimed trades as mentioned in a report
GRANT SELECT, INSERT ON agent.trade_claims TO agent_reader;
GRANT UPDATE (status, resolved_at) ON agent.trade_claims TO agent_reader;
-- the sync job (broker_sync) confirms, counts syncs, asks, and records unclaimed trades
GRANT SELECT, INSERT, UPDATE ON agent.trade_claims TO broker_sync;
-- the evaluator reads every agent table (adoption labels, judge)
GRANT SELECT ON agent.trade_claims TO evaluator;
