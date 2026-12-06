-- P6.6: adoption labels compare recommendations with what the owner actually did, so the
-- evaluator (which writes agent.adoption) reads the taxable account's transactions and
-- snapshots. Read-only; amounts never reach an LLM.
GRANT SELECT ON core.broker_txns, core.broker_positions TO evaluator;
