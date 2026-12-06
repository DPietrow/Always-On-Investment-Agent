-- P7.4: a change proposal is approved only by the owner's ✅ in #proposals, through these narrow
-- functions called by the bot's reaction handler (never exposed to the model). agent_reader may
-- EXECUTE them but still has no access to agent.change_proposals itself.

-- Approve only a proposal that is still open AND passed the replay regression rule.
CREATE FUNCTION agent.approve_proposal(p_id bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.change_proposals SET status = 'approved', decided_at = p_at
     WHERE proposal_id = p_id AND status = 'proposed'
       AND (replay_results -> 'verdict' ->> 'passed')::boolean IS TRUE;
    RETURN FOUND;
END
$$;

-- The approved prompt text and its base hash, for the local commit (approved proposals only).
CREATE FUNCTION agent.approved_proposal_text(p_id bigint)
RETURNS TABLE (new_text text, base_sha256 text, new_version text)
LANGUAGE sql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
    SELECT replay_results ->> 'new_text', replay_results ->> 'base_sha256',
           replay_results ->> 'new_version'
      FROM agent.change_proposals WHERE proposal_id = p_id AND status = 'approved';
$$;

REVOKE ALL ON FUNCTION agent.approve_proposal(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.approved_proposal_text(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.approve_proposal(bigint, timestamptz) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.approved_proposal_text(bigint) TO agent_reader;
