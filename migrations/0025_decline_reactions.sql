-- Owner request 2026-12-07: ❌ declines what ✅ would approve, and declined items are no longer
-- counted as "waiting for ✅".
-- * memory items gain a 'declined' status (a proposal the owner turned down; never active)
-- * narrow functions for the bot's reaction handler, like confirm_memory / approve_proposal:
--   agent_reader may EXECUTE them but still can't UPDATE either table.

ALTER TABLE agent.memory_items DROP CONSTRAINT memory_items_status_check;
ALTER TABLE agent.memory_items ADD CONSTRAINT memory_items_status_check
    CHECK (status IN ('proposed', 'active', 'retired', 'declined'));

CREATE FUNCTION agent.decline_memory(p_item bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.memory_items SET status = 'declined', expires_at = p_at
     WHERE item_id = p_item AND status = 'proposed';
    RETURN FOUND;
END
$$;

CREATE FUNCTION agent.reject_proposal(p_id bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.change_proposals SET status = 'rejected', decided_at = p_at
     WHERE proposal_id = p_id AND status = 'proposed';
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION agent.decline_memory(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.reject_proposal(bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.decline_memory(bigint, timestamptz) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.reject_proposal(bigint, timestamptz) TO agent_reader;
