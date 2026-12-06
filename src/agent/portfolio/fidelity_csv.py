"""P6.2: Fidelity CSV exports (fallback for SnapTrade and the history load).

* Positions (Portfolio Positions -> Download): one row per holding per account, footer
  disclaimer lines, trailing empty fields. Only rows whose ``Account name`` matches the taxable
  account (case-insensitive) are kept; the account number column is never read into the result.
* History (History -> Download, 90 days per file): leading blank lines, a header starting with
  ``Run Date``, footer disclaimers. The file is per account (its *filename* embeds the account
  number, so callers must never store or log file names).

Descriptions are dropped; actions are reduced to a code (BUY, SELL, DIVIDEND, REINVEST,
CONTRIBUTION, WITHDRAWAL, TRANSFER, INTEREST, OTHER).
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import re
from dataclasses import dataclass
from pathlib import Path

from agent.portfolio import CASH_TICKER

MONEY_MARKET = re.compile(r"^(SPAXX|FDRXX|FZFXX|SPRXX|FCASH|CORE)\**$", re.I)
ACTIONS = (
    ("YOU BOUGHT", "BUY"),
    ("YOU SOLD", "SELL"),
    ("REINVESTMENT", "REINVEST"),
    ("DIVIDEND RECEIVED", "DIVIDEND"),
    ("INTEREST EARNED", "INTEREST"),
    ("DIRECT DEPOSIT", "CONTRIBUTION"),
    ("ELECTRONIC FUNDS TRANSFER RECEIVED", "CONTRIBUTION"),
    ("TRANSFERRED FROM", "CONTRIBUTION"),
    ("TRANSFERRED TO", "WITHDRAWAL"),
    ("ELECTRONIC FUNDS TRANSFER PAID", "WITHDRAWAL"),
)


class CsvFormatError(ValueError):
    pass


@dataclass(frozen=True)
class Position:
    ticker: str
    quantity: float
    market_value: float | None
    cost_basis: float | None


@dataclass(frozen=True)
class Txn:
    key: str
    trade_date: dt.date
    action: str
    ticker: str | None
    quantity: float | None
    price: float | None
    amount: float | None


def _money(v: str | None) -> float | None:
    if v is None:
        return None
    s = v.strip().replace("$", "").replace(",", "").replace("+", "")
    if s in ("", "--", "n/a"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text.lstrip("﻿"))))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def parse_positions(text: str, account_name: str) -> list[Position]:
    rows = _rows(text)
    hdr_i = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Account number"), None)
    if hdr_i is None:
        raise CsvFormatError("not a Fidelity positions export (no 'Account number' header)")
    hdr = [h.strip() for h in rows[hdr_i]]
    col = {
        name: hdr.index(name)
        for name in ("Account name", "Symbol", "Quantity", "Current value", "Cost basis total")
        if name in hdr
    }
    if {"Account name", "Symbol", "Current value"} - set(col):
        raise CsvFormatError("positions export is missing expected columns")
    want = account_name.strip().casefold()
    out: dict[str, Position] = {}
    for r in rows[hdr_i + 1 :]:
        if len(r) < len(hdr) - 1 or not r[col["Symbol"]].strip():
            continue  # blank lines and footer disclaimers
        if r[col["Account name"]].strip().casefold() != want:
            continue
        sym = r[col["Symbol"]].strip().upper()
        value = _money(r[col["Current value"]])
        if MONEY_MARKET.match(sym) or sym.startswith("PENDING"):
            prev = out.get(CASH_TICKER)
            total = (prev.market_value if prev else 0.0) + (value or 0.0)
            out[CASH_TICKER] = Position(CASH_TICKER, total, total, total)
            continue
        qty = _money(r[col["Quantity"]]) if "Quantity" in col else None
        if qty is None:
            continue
        basis = _money(r[col["Cost basis total"]]) if "Cost basis total" in col else None
        out[sym.rstrip("*")] = Position(sym.rstrip("*"), qty, value, basis)
    return list(out.values())


def _action(text: str) -> str:
    t = text.upper()
    for prefix, code in ACTIONS:
        if t.startswith(prefix):
            return code
    return "OTHER"


def parse_history(text: str) -> list[Txn]:
    rows = _rows(text)
    hdr_i = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Run Date"), None)
    if hdr_i is None:
        raise CsvFormatError("not a Fidelity history export (no 'Run Date' header)")
    hdr = [h.strip() for h in rows[hdr_i]]
    idx = {h: i for i, h in enumerate(hdr)}
    need = {"Run Date", "Action", "Symbol", "Quantity", "Price ($)", "Amount ($)"}
    if need - set(idx):
        raise CsvFormatError("history export is missing expected columns")
    out, seen = [], {}
    for r in rows[hdr_i + 1 :]:
        if len(r) < len(hdr) or not re.match(r"\d\d/\d\d/\d{4}$", r[0].strip()):
            continue
        mm, dd, yyyy = r[0].strip().split("/")
        day = dt.date(int(yyyy), int(mm), int(dd))
        action = _action(r[idx["Action"]])
        sym = r[idx["Symbol"]].strip().upper().rstrip("*") or None
        if sym and MONEY_MARKET.match(sym):
            sym = CASH_TICKER
        qty, price, amount = (_money(r[idx[c]]) for c in ("Quantity", "Price ($)", "Amount ($)"))
        # Stable key from the economic content only (never the description or account).
        base = f"{day}|{action}|{sym}|{qty}|{price}|{amount}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        key = "fidelity:" + hashlib.sha256(f"{base}|{n}".encode()).hexdigest()[:32]
        out.append(Txn(key, day, action, sym, qty, price, amount))
    return out


def load_positions(path: Path, account_name: str) -> list[Position]:
    return parse_positions(_read(path), account_name)


def load_history(path: Path) -> list[Txn]:
    return parse_history(_read(path))
