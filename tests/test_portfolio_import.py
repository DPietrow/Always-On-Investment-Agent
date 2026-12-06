"""P6.2: CSV history import cutoff (no double counting) and broker-vs-CSV comparison."""

import datetime as dt

import psycopg
import pytest

from agent.clock import at_et
from agent.portfolio import CASH_TICKER
from agent.portfolio.fidelity_csv import Position, Txn
from agent.portfolio.importer import compare, import_history

NOW = at_et(dt.date(2026, 3, 13), 20)


def _t(day, key):
    return Txn(key, day, "BUY", "EXM", 1.0, 50.0, -50.0)


@pytest.mark.db
def test_csv_only_fills_history_before_snaptrade(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.broker_txns CASCADE")
        txns = [_t(dt.date(2026, 1, 5), "fidelity:a"), _t(dt.date(2026, 3, 2), "fidelity:b")]
        assert import_history(c, txns, "taxable", NOW) == 2  # no SnapTrade data: all
        c.execute("TRUNCATE core.broker_txns CASCADE")
        c.execute(
            "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action,"
            " available_at) VALUES ('snaptrade:x', 'taxable', '2026-02-01', 'BUY', %s)",
            (NOW,),
        )
        assert import_history(c, txns, "taxable", NOW) == 1  # only the January row
        assert import_history(c, txns, "taxable", NOW) == 0  # idempotent


def test_compare_positions():
    csv = [
        Position("EXM", 10, 500, 400),
        Position("VOO", 2.5, 1000, 950),
        Position(CASH_TICKER, 99, 99, 99),
    ]
    assert compare({"EXM": 10, "VOO": 2.5, CASH_TICKER: 1}, csv, CASH_TICKER) == []
    issues = compare({"EXM": 11, "QQQ": 1}, csv, CASH_TICKER)
    assert issues == ["QQQ: only in broker data", "VOO: only in CSV", "EXM: quantity differs"]
