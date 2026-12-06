"""P6.1: read-only SnapTrade sync (Personal API key) of the taxable account.

Stores a positions snapshot (plus cash as ``$CASH``) in ``core.broker_positions`` and new
transactions in ``core.broker_txns``. Never stored: account ids, masked account numbers,
institution ids, transaction descriptions. Transaction ids are hashed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from typing import Protocol

import psycopg

from agent.clock import Clock
from agent.portfolio import CASH_TICKER
from agent.portfolio.fidelity_csv import MONEY_MARKET

PAGE = 1000


class BrokerError(RuntimeError):
    pass


class BrokerAPI(Protocol):
    def accounts(self) -> list[dict]: ...
    def positions(self, account_id: str) -> list[dict]: ...
    def balances(self, account_id: str) -> dict: ...
    def transactions(self, account_id: str, offset: int, limit: int) -> dict: ...


class SnapTradeAPI:
    """Thin wrapper over the official SDK (read-only endpoints only)."""

    def __init__(self, consumer_key: str, client_id: str) -> None:
        from snaptrade_client import SnapTrade, SnapTradeAuth

        self._st = SnapTrade(
            auth=SnapTradeAuth.personal_api_key(consumer_key=consumer_key, client_id=client_id)
        )

    @classmethod
    def from_secrets(cls) -> SnapTradeAPI:
        from agent.secrets import get_secret

        return cls(get_secret("snaptrade-consumer-key"), get_secret("snaptrade-client-id"))

    def accounts(self) -> list[dict]:
        return list(self._st.account_information.list_all_user_accounts().body["results"])

    def positions(self, account_id: str) -> list[dict]:
        body = self._st.account_information.get_all_account_positions(account_id=account_id).body
        return list(body["results"])

    def balances(self, account_id: str) -> dict:
        return dict(
            self._st.account_information.get_account_balances_v2(account_id=account_id).body
        )

    def transactions(self, account_id: str, offset: int, limit: int) -> dict:
        return dict(
            self._st.account_information.get_account_transactions(
                account_id=account_id, offset=offset, limit=limit
            ).body
        )


@dataclass
class SyncStats:
    positions: int = 0
    new_txns: int = 0
    seen_txns: int = 0
    ignored_accounts: int = 0
    cash: float | None = None
    tickers: list[str] = field(default_factory=list)


def _num(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, list):  # balances v2: cash is a list of {"amount", "currency"}
        usd = [x for x in v if isinstance(x, dict) and x.get("currency") in (None, "USD")]
        return sum(float(x.get("amount") or 0) for x in usd) if usd else None
    if isinstance(v, dict):  # money objects: {"amount": .., "currency": ..}
        v = v.get("amount")
    return None if v is None else float(v)


def _symbol(instr) -> str | None:
    if isinstance(instr, dict):
        sym = instr.get("symbol") or instr.get("raw_symbol")
        if isinstance(sym, dict):
            sym = sym.get("symbol") or sym.get("raw_symbol")
        return str(sym).upper().rstrip("*") if sym else None
    return None


def taxable_account(api: BrokerAPI, account_name: str) -> tuple[str, int]:
    """Return (opaque id kept in memory only, number of other accounts ignored)."""
    accounts = api.accounts()
    want = account_name.strip().casefold()
    match = [
        a
        for a in accounts
        if str(a.get("display_name") or a.get("name") or "").strip().casefold() == want
    ]
    if len(match) != 1:
        raise BrokerError(
            f"expected exactly one account named {account_name!r}, found {len(match)}"
        )
    return str(match[0]["id"]), len(accounts) - 1


def txn_key(transaction_id: str) -> str:
    return "snaptrade:" + hashlib.sha256(transaction_id.encode()).hexdigest()[:32]


def sync(
    conn: psycopg.Connection, api: BrokerAPI, account_name: str, alias: str, clock: Clock
) -> SyncStats:
    stats = SyncStats()
    acct, stats.ignored_accounts = taxable_account(api, account_name)
    now = clock.now()
    rows = []
    for p in api.positions(acct):
        ticker = _symbol(p.get("instrument") or p.get("symbol"))
        units, price = _num(p.get("units")), _num(p.get("price"))
        if not ticker or units is None:
            continue
        if MONEY_MARKET.match(ticker):
            continue  # the core money-market position is already the balance's cash
        avg = _num(p.get("cost_basis") or p.get("average_purchase_price"))
        rows.append(
            (
                now,
                alias,
                ticker,
                units,
                None if avg is None else round(avg * units, 2),
                None if price is None else round(price * units, 2),
                now,
            )
        )
        stats.tickers.append(ticker)
    cash = _num(api.balances(acct).get("cash"))
    if cash is not None:
        rows.append((now, alias, CASH_TICKER, cash, cash, cash, now))
        stats.cash = cash
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO core.broker_positions (as_of, account_alias, ticker, quantity,"
            " cost_basis, market_value, available_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            rows,
        )
    stats.positions = len(rows)
    offset = 0
    while True:
        page = api.transactions(acct, offset, PAGE)
        data = page.get("data") or []
        for t in data:
            stats.seen_txns += 1
            tid = t.get("transaction_id") or t.get("id")
            if not tid:
                continue
            day = str(t.get("date") or t.get("trade_date"))[:10]
            added = conn.execute(
                "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
                " quantity, price, amount, available_at) VALUES (%s, %s, %s, %s, %s, %s, %s,"
                " %s, %s) ON CONFLICT (txn_id) DO NOTHING RETURNING txn_id",
                (
                    txn_key(str(tid)),
                    alias,
                    dt.date.fromisoformat(day),
                    str(t.get("type") or "UNKNOWN").upper(),
                    _symbol(t.get("instrument")),
                    _num(t.get("units")),
                    _num(t.get("price")),
                    _num(t.get("amount")),
                    now,
                ),
            ).fetchone()
            stats.new_txns += added is not None
        total = (page.get("pagination") or {}).get("total", 0)
        offset += len(data)
        if not data or offset >= total:
            break
    conn.commit()
    return stats
