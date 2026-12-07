-- Owner bug report 2026-12-06: the broker sync asked in #chat about an unconfirmed trade claim,
-- but the question was never stored in agent.messages, so the chat model didn't see it when the
-- owner answered, and it had no way to close a claim.
-- * broker_sync records its #chat questions in agent.messages (chat history).
-- * claims gain a 'retracted' status: the owner says the trade didn't happen.

ALTER TABLE agent.trade_claims DROP CONSTRAINT trade_claims_status_check;
ALTER TABLE agent.trade_claims ADD CONSTRAINT trade_claims_status_check
    CHECK (status IN ('open', 'confirmed', 'asked', 'unclaimed', 'mentioned', 'retracted'));

GRANT INSERT ON agent.messages TO broker_sync;
