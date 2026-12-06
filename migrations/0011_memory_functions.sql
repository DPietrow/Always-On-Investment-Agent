-- P4.4: memory items change state only through these narrow functions, called by the bot's
-- reaction handler (owner ✅) and never exposed to the model. agent_reader may EXECUTE them
-- but still has no UPDATE on agent.memory_items.

CREATE FUNCTION agent.confirm_memory(p_item bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
DECLARE old_id bigint;
BEGIN
    UPDATE agent.memory_items SET status = 'active', confirmed_at = p_at
     WHERE item_id = p_item AND status = 'proposed'
    RETURNING supersedes INTO old_id;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF old_id IS NOT NULL THEN  -- the replaced item is retired, never edited or deleted
        UPDATE agent.memory_items SET status = 'retired', expires_at = p_at
         WHERE item_id = old_id AND status = 'active';
    END IF;
    RETURN true;
END
$$;

CREATE FUNCTION agent.retire_memory(p_item bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.memory_items SET status = 'retired', expires_at = p_at
     WHERE item_id = p_item AND status = 'active';
    RETURN FOUND;
END
$$;

-- A proposal that replaces an existing item (history kept via supersedes).
CREATE FUNCTION agent.propose_superseding(p_old bigint, p_kind text, p_content text,
                                          p_structured jsonb, p_source bigint,
                                          p_at timestamptz) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
DECLARE new_id bigint;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM agent.memory_items WHERE item_id = p_old AND status = 'active')
    THEN
        RAISE EXCEPTION 'memory item % is not active', p_old;
    END IF;
    INSERT INTO agent.memory_items (kind, content, structured, source_msg_id, status,
                                    created_at, supersedes)
    VALUES (p_kind, p_content, p_structured, p_source, 'proposed', p_at, p_old)
    RETURNING item_id INTO new_id;
    RETURN new_id;
END
$$;

REVOKE ALL ON FUNCTION agent.confirm_memory(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.retire_memory(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.propose_superseding(bigint, text, text, jsonb, bigint, timestamptz)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.confirm_memory(bigint, timestamptz) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.retire_memory(bigint, timestamptz) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.propose_superseding(bigint, text, text, jsonb, bigint,
                                                    timestamptz) TO agent_reader;
