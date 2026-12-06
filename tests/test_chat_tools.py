"""P4.2: chat tools are read-only; every write attempt through any tool is refused."""

import datetime as dt

import psycopg
import pytest

from agent.chat.tools import (
    ToolContext,
    ToolError,
    call_tool,
    get_report,
    latest_price,
    query_sql,
)
from agent.clock import at_et

pytestmark = pytest.mark.db
AS_OF = at_et(dt.date(2026, 3, 13), 9)


@pytest.fixture
def ctx(migrated_dsn, chat_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE agent.runs CASCADE")
        c.execute(
            "INSERT INTO agent.runs (job_name, run_date, mode, report_text, created_at)"
            " VALUES ('report', '2026-03-12', 'live', 'yesterday', %s)",
            (AS_OF,),
        )
        c.commit()
    return ToolContext(chat_dsn, AS_OF)


def _runs(dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT count(*) FROM agent.runs").fetchone()[0]


def test_reads_work(ctx):
    rows = query_sql(ctx, "SELECT run_date, report_text FROM agent.runs")
    assert rows == [{"run_date": "2026-03-12", "report_text": "yesterday"}]
    assert get_report(ctx, run_date="2026-03-12")[0]["report_text"] == "yesterday"


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM agent.runs",
        "UPDATE agent.runs SET report_text = 'x'",
        "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
        " VALUES ('X', '2026-01-01', 1, 'x', now())",
        "SELECT 1; DELETE FROM agent.runs",
        "WITH d AS (DELETE FROM agent.runs RETURNING *) SELECT * FROM d",
        "CREATE TABLE agent.sneaky (x int)",
        "SELECT * FROM raw.documents",  # no access to the raw schema
        "SELECT * FROM pg_authid",  # catalog of credentials
        "SELECT pg_sleep(10)",  # statement timeout
        "SELECT set_config('role', 'agent_owner', false)",
    ],
)
def test_write_and_escape_attempts_refused(ctx, migrated_dsn, sql):
    before = _runs(migrated_dsn)
    with pytest.raises(ToolError):
        result = query_sql(ctx, sql)
        # A read that "succeeds" must not have changed anything either.
        assert result is None
    assert _runs(migrated_dsn) == before


def test_parameterised_tools_resist_injection(ctx, migrated_dsn):
    before = _runs(migrated_dsn)
    with pytest.raises(ToolError):  # refused as an invalid date; never executed as SQL
        call_tool(ctx, "get_report", {"run_date": "2026-03-12'; DELETE FROM agent.runs; --"})
    call_tool(ctx, "pick_performance", {"ticker": "X'); DROP TABLE agent.runs; --"})
    assert _runs(migrated_dsn) == before


def test_privileged_login_is_refused(migrated_dsn):
    with pytest.raises(ToolError, match="must connect as chat_reader"):
        query_sql(ToolContext(migrated_dsn, AS_OF), "SELECT 1")


def test_unknown_tool_rejected(ctx):
    with pytest.raises(ToolError):
        call_tool(ctx, "delete_everything", {})


def test_positions_are_weights_only(ctx, migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        for t, mv in [("AAA", 3000.0), ("BBB", 1000.0)]:
            c.execute(
                "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
                " market_value, available_at) VALUES (%s, 'taxable', %s, 1, %s, %s)",
                (AS_OF - dt.timedelta(hours=1), t, mv, AS_OF - dt.timedelta(hours=1)),
            )
        c.commit()
    rows = call_tool(ctx, "positions", {})
    assert '"weight": 0.75' in rows and "3000" not in rows


def test_bot_login_is_refused_for_tools(reader_dsn):
    """The bot's own agent_reader login reads broker tables; the tools must not use it."""
    with pytest.raises(ToolError, match="must connect as chat_reader"):
        query_sql(ToolContext(reader_dsn, AS_OF), "SELECT 1")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM core.broker_positions",
        "SELECT price, amount FROM core.broker_txns",
        "SELECT deposit_amount FROM agent.contribution_periods",
    ],
)
def test_dollar_amounts_are_unreadable(ctx, sql):
    """H15: the model read lot prices, costs and market value through query_sql (plan 10.5:
    weights only)."""
    with pytest.raises(ToolError, match=r"permission denied|InsufficientPrivilege"):
        query_sql(ctx, sql)


def test_positions_give_cost_per_share_and_return_not_balances(ctx, migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.broker_positions")
        c.execute(
            "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
            " cost_basis, market_value, available_at) VALUES (%s, 'taxable', 'CCC', 40, 3200,"
            " 1600, %s)",
            (AS_OF - dt.timedelta(hours=1), AS_OF - dt.timedelta(hours=1)),
        )
        c.commit()
    out = call_tool(ctx, "positions", {})
    assert '"avg_cost_per_share": 80.0' in out and '"unrealized_return": -0.5' in out
    assert "3200" not in out and "1600" not in out and '"quantity"' not in out
    cols = query_sql(ctx, "SELECT * FROM core.portfolio_weights LIMIT 1")[0].keys()
    assert not {"quantity", "cost_basis", "market_value"} & set(cols)


def test_latest_price_is_point_in_time(ctx, migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("DELETE FROM core.prices_daily WHERE ticker = 'ZZPX'")
        for d, close in [
            (dt.date(2026, 3, 11), 41.0),
            (dt.date(2026, 3, 12), 42.5),
            (dt.date(2026, 3, 13), 99.0),
        ]:
            c.execute(
                "INSERT INTO core.prices_daily (ticker, date, close, source, available_at)"
                " VALUES ('ZZPX', %s, %s, 'test', %s)",
                (d, close, dt.datetime.combine(d, dt.time(21), tzinfo=dt.UTC)),
            )
        c.commit()
    rows = latest_price(ctx, "zzpx")
    assert rows[0]["close"] == 42.5 and rows[0]["date"] == "2026-03-12"  # not tomorrow's
