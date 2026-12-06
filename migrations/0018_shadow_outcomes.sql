-- P7.1: outcome checkpoints for shadow candidates (screen survivors the report didn't pick),
-- which have no recommendation row. Same shape as agent.outcomes; written by the evaluator.
CREATE TABLE agent.shadow_outcomes (
    run_id            bigint      NOT NULL,
    ticker            text        NOT NULL,
    horizon           text        NOT NULL CHECK (horizon IN ('1m', '3m', '6m', '12m', '24m')),
    benchmark         text        NOT NULL,
    ticker_return     numeric,
    benchmark_return  numeric,
    excess            numeric,
    measured_at       timestamptz NOT NULL,
    PRIMARY KEY (run_id, ticker, horizon, benchmark),
    FOREIGN KEY (run_id, ticker) REFERENCES agent.shadow_candidates (run_id, ticker)
);
GRANT SELECT, INSERT ON agent.shadow_outcomes TO evaluator;
GRANT SELECT ON core.company_profile TO evaluator;
