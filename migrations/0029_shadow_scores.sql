-- Screen scoring v2 in shadow (owner request 2026-12-18, docs/proposals/2026-12-screen-scoring.md):
-- every eligible stock's score under the rules in use (v1) and the proposed ones, per daily
-- report. Never read by the screen or the reports: for comparing the rules only.
CREATE TABLE agent.shadow_scores (
    run_id  bigint  NOT NULL REFERENCES agent.runs (run_id),
    rules   text    NOT NULL,
    ticker  text    NOT NULL,
    score   numeric NOT NULL,
    rank    integer,  -- NULL: another share class of the company ranks higher
    PRIMARY KEY (run_id, rules, ticker)
);
GRANT SELECT, INSERT ON agent.shadow_scores TO evaluator;
-- To rebuild a run's universe. The evaluator already reads core.broker_positions, so the
-- names-only holdings view shows it nothing new.
GRANT SELECT ON core.securities, core.universe_members, core.held_tickers TO evaluator;
