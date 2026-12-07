-- Owner request 2026-12-07: the watchlist follows the taxable account's holdings, and the owner
-- adds or removes tickers from #chat ("watch MSFT", "stop watching GLD"), confirmed with ✅.
-- Effective watchlist = config watchlist + current holdings + confirmed adds - confirmed
-- removals (agent/watchlist.py), resolved when each job starts.
-- * agent.watchlist_changes: the owner's add/remove decisions. The chat only proposes them;
--   ✅ makes one active (an earlier active change for the ticker is superseded), ❌ declines it.
--   All writes go through the functions below: the job roles can only read the table.
-- * core.held_tickers: tickers in each account's latest broker snapshot. Names only (no
--   quantities or amounts), so the ingest jobs can follow holdings without broker access.

CREATE TABLE agent.watchlist_changes (
    change_id     bigserial PRIMARY KEY,
    ticker        text NOT NULL CHECK (ticker ~ '^[A-Z][A-Z0-9.\-]{0,9}$'),
    action        text NOT NULL CHECK (action IN ('add', 'remove')),
    status        text NOT NULL DEFAULT 'proposed'
                  CHECK (status IN ('proposed', 'active', 'declined', 'superseded')),
    source_msg_id bigint REFERENCES agent.messages (msg_id),
    proposed_at   timestamptz NOT NULL,
    decided_at    timestamptz,
    CHECK ((status = 'proposed') = (decided_at IS NULL))
);
CREATE UNIQUE INDEX watchlist_changes_one_active ON agent.watchlist_changes (ticker)
    WHERE status = 'active';

CREATE FUNCTION agent.propose_watchlist(
    p_ticker text, p_action text, p_msg bigint, p_at timestamptz
) RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
    INSERT INTO agent.watchlist_changes (ticker, action, source_msg_id, proposed_at)
    VALUES (p_ticker, p_action, p_msg, p_at) RETURNING change_id;
$$;

CREATE FUNCTION agent.confirm_watchlist(p_id bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
DECLARE t text;
BEGIN
    SELECT ticker INTO t FROM agent.watchlist_changes
     WHERE change_id = p_id AND status = 'proposed' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    UPDATE agent.watchlist_changes SET status = 'superseded'
     WHERE ticker = t AND status = 'active';
    UPDATE agent.watchlist_changes SET status = 'active', decided_at = p_at
     WHERE change_id = p_id;
    RETURN true;
END
$$;

CREATE FUNCTION agent.decline_watchlist(p_id bigint, p_at timestamptz) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = agent, pg_temp AS $$
BEGIN
    UPDATE agent.watchlist_changes SET status = 'declined', decided_at = p_at
     WHERE change_id = p_id AND status = 'proposed';
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION agent.propose_watchlist(text, text, bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.confirm_watchlist(bigint, timestamptz) FROM PUBLIC;
REVOKE ALL ON FUNCTION agent.decline_watchlist(bigint, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION agent.propose_watchlist(text, text, bigint, timestamptz)
    TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.confirm_watchlist(bigint, timestamptz) TO agent_reader;
GRANT EXECUTE ON FUNCTION agent.decline_watchlist(bigint, timestamptz) TO agent_reader;

GRANT SELECT ON agent.watchlist_changes TO ingest_writer, agent_reader, evaluator;

-- A plain (definer-rights) view, like core.portfolio_weights: readers need no broker rights.
CREATE VIEW core.held_tickers AS
SELECT b.account_alias, b.as_of, b.ticker, b.available_at
FROM core.broker_positions b
WHERE b.quantity > 0
  AND b.as_of = (SELECT max(m.as_of) FROM core.broker_positions m
                  WHERE m.account_alias = b.account_alias);

REVOKE ALL ON core.held_tickers FROM PUBLIC;
GRANT SELECT ON core.held_tickers TO ingest_writer, agent_reader;
