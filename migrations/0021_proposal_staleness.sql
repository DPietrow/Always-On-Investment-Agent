-- P7.4: before approving, the bot checks that the proposal was made against the current prompt.
-- A stale proposal is superseded (the judge proposes again against the current version).
CREATE FUNCTION agent.open_proposal_base(p_id bigint) RETURNS text
LANGUAGE sql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
    SELECT replay_results ->> 'base_sha256' FROM agent.change_proposals
     WHERE proposal_id = p_id AND status = 'proposed';
$$;

CREATE FUNCTION agent.supersede_proposal(p_id bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.change_proposals SET status = 'superseded', decided_at = p_at
     WHERE proposal_id = p_id AND status = 'proposed';
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION agent.open_proposal_base(bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.supersede_proposal(bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.open_proposal_base(bigint) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.supersede_proposal(bigint, timestamptz) TO agent_reader;
