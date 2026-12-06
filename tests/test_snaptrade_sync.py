"""P6.1: SnapTrade sync with a recorded-shape fake (synthetic values only)."""

import datetime as dt

import psycopg
import pytest

from agent.clock import SimClock, at_et
from agent.portfolio import CASH_TICKER, scrub
from agent.portfolio.snaptrade import BrokerError, sync, txn_key

NOW = at_et(dt.date(2026, 3, 13), 19)
SECRET_NUMBER = "Z99887766"


class FakeAPI:
    def __init__(self, n_txns=3, accounts=None):
        self.n = n_txns
        self._accounts = accounts or [
            {"id": "acct-ira", "display_name": "ROTH IRA", "masked_account_number": "****1111"},
            {
                "id": "acct-tax",
                "display_name": "Individual",
                "masked_account_number": SECRET_NUMBER,
                "institution_account_id": SECRET_NUMBER,
            },
        ]
        self.calls = []

    def accounts(self):
        return self._accounts

    def positions(self, account_id):
        self.calls.append(("positions", account_id))
        return [
            {
                "instrument": {"symbol": "EXM", "description": "EXAMPLE CORP"},
                "units": 10,
                "price": 50.0,
                "cost_basis": 40.0,
            },
            {"instrument": {"symbol": "VOO"}, "units": 2.5, "price": 400.0, "cost_basis": 380.0},
            # core money market: already counted in the balance's cash, so skipped
            {"instrument": {"symbol": "SPAXX"}, "units": "1234.5", "price": "1"},
        ]

    def balances(self, account_id):
        return {"cash": [{"amount": "1234.50", "currency": "USD"}], "net_value": {"amount": "1"}}

    def transactions(self, account_id, offset, limit):
        data = [
            {
                "transaction_id": f"t{i}",
                "date": "2026-03-1" + str(i % 9),
                "type": "buy",
                "instrument": {"symbol": "EXM"},
                "units": 1,
                "price": 50,
                "amount": -50,
                "description": f"YOU BOUGHT EXM ACCT {SECRET_NUMBER}",
            }
            for i in range(self.n)
        ][offset : offset + 2]  # pages of two
        return {"data": data, "pagination": {"offset": offset, "limit": 2, "total": self.n}}


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE core.broker_positions, core.broker_txns CASCADE")
        c.commit()
        yield c


@pytest.mark.db
def test_only_taxable_account_synced(conn):
    api = FakeAPI()
    stats = sync(conn, api, "INDIVIDUAL", "taxable", SimClock(NOW))
    assert {c[1] for c in api.calls} == {"acct-tax"} and stats.ignored_accounts == 1
    rows = dict(conn.execute("SELECT ticker, market_value FROM core.broker_positions").fetchall())
    assert rows == {"EXM": 500, "VOO": 1000, CASH_TICKER: 1234.5}
    basis = conn.execute(
        "SELECT cost_basis FROM core.broker_positions WHERE ticker='EXM'"
    ).fetchone()[0]
    assert basis == 400  # per-share basis x units


@pytest.mark.db
def test_transactions_paged_and_idempotent(conn):
    api = FakeAPI(n_txns=5)
    assert sync(conn, api, "Individual", "taxable", SimClock(NOW)).new_txns == 5
    again = sync(conn, api, "Individual", "taxable", SimClock(NOW + dt.timedelta(hours=1)))
    assert again.new_txns == 0 and again.seen_txns == 5
    ids = [r[0] for r in conn.execute("SELECT txn_id FROM core.broker_txns")]
    assert txn_key("t0") in ids and "t0" not in ids


@pytest.mark.db
def test_no_account_identifiers_stored(conn):
    sync(conn, FakeAPI(), "Individual", "taxable", SimClock(NOW))
    dump = " ".join(
        str(r)
        for t in ("core.broker_positions", "core.broker_txns")
        for r in conn.execute(f"SELECT * FROM {t}").fetchall()  # noqa: S608 - fixed names
    )
    assert SECRET_NUMBER not in dump and "acct-tax" not in dump and "YOU BOUGHT" not in dump


def test_missing_or_ambiguous_account_fails_closed():
    with pytest.raises(BrokerError):
        sync(
            None,
            FakeAPI(accounts=[{"id": "x", "display_name": "ROTH IRA"}]),
            "Individual",
            "taxable",
            SimClock(NOW),
        )
    dup = [{"id": "a", "display_name": "Individual"}, {"id": "b", "display_name": "individual"}]
    with pytest.raises(BrokerError):
        sync(None, FakeAPI(accounts=dup), "Individual", "taxable", SimClock(NOW))


def test_scrub_account_like_numbers():
    assert scrub("TRANSFERRED TO VS 123-456789-1") == "TRANSFERRED TO VS <acct>"
    assert scrub(f"acct {SECRET_NUMBER} ok") == "acct <acct> ok"
    assert scrub("BOUGHT 25 SHARES AT 101.50") == "BOUGHT 25 SHARES AT 101.50"
