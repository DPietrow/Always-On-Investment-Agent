-- Every real Anthropic API response is recorded here (by the client itself, whichever job,
-- command, evaluation or simulation made it), so cost reports and the monthly budget guard
-- see all real spend. Written and read by the evaluator role.
CREATE TABLE agent.llm_spend (
    spend_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL,
    job_name    text        NOT NULL,
    model       text        NOT NULL,
    tokens_in   integer     NOT NULL,
    tokens_out  integer     NOT NULL,
    cost_usd    numeric(12, 6) NOT NULL,
    batch       boolean     NOT NULL DEFAULT false
);
CREATE INDEX llm_spend_at_idx ON agent.llm_spend (at);
GRANT SELECT, INSERT ON agent.llm_spend TO evaluator;
