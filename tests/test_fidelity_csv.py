"""P6.2: Fidelity CSV parsers on synthetic files shaped like real exports (no real data)."""

import datetime as dt

import pytest

from agent.portfolio import CASH_TICKER
from agent.portfolio.fidelity_csv import CsvFormatError, parse_history, parse_positions

ACCT = "X12345678"
POSITIONS = (
    "﻿Account number,Account name,Symbol,Description,Quantity,Last price,Last price change,"
    "Current value,Today's gain/loss dollar,Today's gain/loss percent,Total gain/loss dollar,"
    "Total gain/loss percent,Percent of account,Cost basis total,Average cost basis,Type\n"
    f"{ACCT},Individual,SPAXX**,HELD IN MONEY MARKET,,,,$1000.00,,,,,10%,,,Cash,\n"
    f"{ACCT},Individual,EXM,EXAMPLE CORP,10.5,$50.00,-$1.00,$525.00,-$10.50,-1.9%,$25.00,5%,"
    "50%,$500.00,$47.62,Cash,\n"
    f'{ACCT},Individual,VOO,VANGUARD S&P 500,1,$400.00,$1.00,"$4,000.00",$1.00,0.1%,'
    '"$1,000.00",33%,40%,"$3,000.00",$3000.00,Cash,\n'
    f"{ACCT},Individual,Pending Activity,,,,,$-50.00,,,,,,,,,\n"
    "Y87654321,ROTH IRA,QQQ,INVESCO QQQ,3,$500.00,,$1500.00,,,,,100%,$1200.00,$400.00,Cash,\n"
    "\n"
    '"The data and information in this spreadsheet is provided to you solely for your use,"\n'
    "\n"
    '"Date downloaded Mar-13-2026 9:00 p.m ET"\n'
)
HISTORY = (
    "\n\n"
    "Run Date,Action,Symbol,Description,Type,Price ($),Quantity,Commission ($),Fees ($),"
    "Accrued Interest ($),Amount ($),Cash Balance ($),Settlement Date\n"
    "03/12/2026,YOU BOUGHT EXAMPLE CORP (EXM) (Cash),EXM,EXAMPLE CORP,Cash,50,2,,,,-100,900,"
    "03/13/2026\n"
    "03/12/2026,YOU BOUGHT EXAMPLE CORP (EXM) (Cash),EXM,EXAMPLE CORP,Cash,50,2,,,,-100,800,"
    "03/13/2026\n"
    "03/10/2026,DIRECT DEPOSIT EXAMPLE PAYROLL (Cash), ,No Description,Cash,,0.000,,,,2500,"
    "1000,\n"
    "03/09/2026,TRANSFERRED TO VS 123-456789-1 (Cash), ,No Description,Cash,,0.000,,,,-100,"
    "0,\n"
    "03/05/2026,YOU SOLD VANGUARD (VOO) (Cash),VOO,VANGUARD,Cash,410,-1,,0.02,,409.98,100,\n"
    "03/04/2026,REINVESTMENT FIDELITY GOVERNMENT MONEY MARKET (SPAXX) (Cash),SPAXX,"
    "FIDELITY GOVERNMENT,Cash,1,1.23,,,,-1.23,0,\n"
    "\n"
    '"The data and information in this spreadsheet is provided to you solely for your use,"\n'
    '"Date downloaded 03/13/2026 9:00 pm"\n'
)


def test_positions_taxable_only_cash_folded():
    pos = {p.ticker: p for p in parse_positions(POSITIONS, "INDIVIDUAL")}
    assert set(pos) == {"EXM", "VOO", CASH_TICKER}  # IRA row ignored
    assert pos["EXM"].quantity == 10.5 and pos["EXM"].cost_basis == 500
    assert pos["VOO"].market_value == 4000 and pos["VOO"].cost_basis == 3000
    assert pos[CASH_TICKER].market_value == 950  # money market + pending activity
    assert ACCT not in repr(pos)


def test_history_actions_and_stable_unique_keys():
    txns = parse_history(HISTORY)
    assert [t.action for t in txns] == [
        "BUY",
        "BUY",
        "CONTRIBUTION",
        "WITHDRAWAL",
        "SELL",
        "REINVEST",
    ]
    assert len({t.key for t in txns}) == 6  # two identical buys stay two rows
    assert [t.key for t in parse_history(HISTORY)] == [t.key for t in txns]  # stable
    assert txns[0].trade_date == dt.date(2026, 3, 12) and txns[0].amount == -100
    assert txns[4].quantity == -1 and txns[5].ticker == CASH_TICKER
    assert "123-456789" not in repr(txns) and "EXAMPLE PAYROLL" not in repr(txns)


def test_wrong_files_rejected():
    with pytest.raises(CsvFormatError):
        parse_positions(HISTORY, "Individual")
    with pytest.raises(CsvFormatError):
        parse_history(POSITIONS)
