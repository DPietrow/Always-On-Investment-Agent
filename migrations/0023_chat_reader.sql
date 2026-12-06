-- H15 (2026-12-06): the chat tools get their own login, chat_reader. Project plan 10.5: the
-- LLM sees portfolio WEIGHTS, never dollar balances. The chat tools used agent_reader, which
-- reads core.broker_positions / core.broker_txns (exact amounts the report job needs for
-- sizing in code), so the chat model's free-form SQL could read lot prices, costs and market
-- values. chat_reader has no access to the broker tables or to contribution amounts; it reads
-- portfolio weights through core.portfolio_weights.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chat_reader') THEN
        CREATE ROLE chat_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
END
$$;

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO chat_reader', current_database());
END
$$;

GRANT USAGE ON SCHEMA core, text, agent TO chat_reader;
GRANT SELECT ON
    core.prices_daily, core.fundamentals, core.macro_obs, core.insider_txns,
    core.estimates_snap, core.securities, core.company_profile, core.listings,
    core.universe_members, core.events
    TO chat_reader;
GRANT SELECT ON text.documents, text.doc_tickers, text.chunks TO chat_reader;
GRANT SELECT ON
    agent.signals, agent.runs, agent.recommendations, agent.shadow_candidates, agent.packets,
    agent.messages
    TO chat_reader;

-- Weights only: no quantities, cost totals or market values. Average cost per share and the
-- unrealized return answer "what did I pay / how is it doing" without revealing balances.
-- A plain (definer-rights) view: chat_reader reads it without any right on the table.
CREATE VIEW core.portfolio_weights AS
SELECT b.as_of,
       b.available_at,
       b.account_alias,
       b.ticker,
       round((b.market_value / NULLIF(sum(b.market_value)
             OVER (PARTITION BY b.as_of, b.account_alias), 0))::numeric, 4) AS weight,
       round((b.cost_basis / NULLIF(b.quantity, 0))::numeric, 2) AS avg_cost_per_share,
       round((b.market_value / NULLIF(b.cost_basis, 0) - 1)::numeric, 4) AS unrealized_return
FROM core.broker_positions b;

REVOKE ALL ON core.portfolio_weights FROM PUBLIC;
GRANT SELECT ON core.portfolio_weights TO chat_reader;
