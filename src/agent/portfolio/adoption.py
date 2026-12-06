"""P6.6: adoption labels (project plan 10.4), written by the evaluator.

| owner bought a recommended ticker within 10 trading days of the post | adopted |
| no buy, and cash was available in that window                       | passed  |
| no buy, and no cash (no deposit, cash below the minimum position)   | no_cash |
| bought something never recommended                                  | off_list |
| sold a previously recommended holding                               | exited  |

Labels are a relevance signal only; they never change how correctness is measured. Running it
again adds nothing (each recommendation and each transaction is labelled once).
"""

from __future__ import annotations

import datetime as dt
import re
from collections import Counter

import psycopg
from psycopg import sql

from agent.clock import ET
from agent.portfolio import CASH_TICKER
from agent.schedule import calendar as cal

WINDOW_TRADING_DAYS = 10


def _labelled_recs(conn) -> set[int]:
    return {
        r
        for (r,) in conn.execute(
            "SELECT rec_id FROM agent.adoption WHERE rec_id IS NOT NULL"
            " AND label IN ('adopted', 'passed', 'no_cash')"
        )
    }


def _labelled_txns(conn) -> set[str]:
    return {
        t
        for (t,) in conn.execute(
            "SELECT matched_txn_id FROM agent.adoption WHERE matched_txn_id IS NOT NULL"
        )
    }


def _cash_available(conn, alias: str, start: dt.date, end: dt.date, min_usd: float) -> bool:
    dep = conn.execute(
        "SELECT 1 FROM core.broker_txns WHERE account_alias = %s AND action = 'CONTRIBUTION'"
        " AND amount >= %s AND trade_date BETWEEN %s AND %s LIMIT 1",
        (alias, min_usd, start, end),
    ).fetchone()
    if dep:
        return True
    cash = conn.execute(
        "SELECT max(market_value) FROM core.broker_positions WHERE account_alias = %s"
        " AND ticker = %s AND (as_of AT TIME ZONE 'America/New_York')::date BETWEEN %s AND %s",
        (alias, CASH_TICKER, start, end),
    ).fetchone()[0]
    return cash is not None and float(cash) >= min_usd


def label_all(
    conn: psycopg.Connection, alias: str, now: dt.datetime, min_position_usd: float
) -> Counter:
    out: Counter = Counter()
    done_recs, done_txns = _labelled_recs(conn), _labelled_txns(conn)
    today = now.astimezone(ET).date()
    recs = conn.execute(
        "SELECT rec_id, ticker, posted_at FROM agent.recommendations WHERE kind = 'pick'"
        " ORDER BY posted_at"
    ).fetchall()
    for rec_id, ticker, posted in recs:
        if rec_id in done_recs:
            continue
        start = posted.astimezone(ET).date()
        first_session = start if cal.is_trading_day(start) else cal.next_trading_day(start)
        end = cal.add_trading_days(first_session, WINDOW_TRADING_DAYS)
        buy = conn.execute(
            "SELECT txn_id FROM core.broker_txns WHERE account_alias = %s AND ticker = %s"
            " AND action = 'BUY' AND trade_date BETWEEN %s AND %s ORDER BY trade_date LIMIT 1",
            (alias, ticker, start, end),
        ).fetchone()
        if buy and buy[0] not in done_txns:
            label, txn = "adopted", buy[0]
            done_txns.add(txn)
        elif end >= today:
            continue  # window still open: decide later
        else:
            txn = None
            label = (
                "passed"
                if _cash_available(conn, alias, start, end, min_position_usd)
                else "no_cash"
            )
        conn.execute(
            "INSERT INTO agent.adoption (rec_id, label, matched_txn_id, labeled_at)"
            " VALUES (%s, %s, %s, %s)",
            (rec_id, label, txn, now),
        )
        out[label] += 1
    first = recs[0][2].astimezone(ET).date() if recs else None
    if first is None:
        conn.commit()
        return out
    for txn_id, ticker, action, day in conn.execute(
        "SELECT txn_id, ticker, action, trade_date FROM core.broker_txns WHERE account_alias = %s"
        " AND action IN ('BUY', 'SELL') AND ticker IS NOT NULL AND ticker <> %s"
        " AND trade_date >= %s ORDER BY trade_date",
        (alias, CASH_TICKER, first),
    ).fetchall():
        if txn_id in done_txns:
            continue
        prior = conn.execute(
            "SELECT rec_id FROM agent.recommendations WHERE ticker = %s"
            " AND (posted_at AT TIME ZONE 'America/New_York')::date <= %s"
            " ORDER BY posted_at DESC LIMIT 1",
            (ticker, day),
        ).fetchone()
        if action == "BUY" and prior is None:
            label, rec = "off_list", None
        elif action == "SELL" and prior is not None:
            label, rec = "exited", prior[0]
        else:
            # a buy of a recommended name outside its window, or a sale of an unrecommended one
            continue
        conn.execute(
            "INSERT INTO agent.adoption (rec_id, label, matched_txn_id, labeled_at)"
            " VALUES (%s, %s, %s, %s)",
            (rec, label, txn_id, now),
        )
        done_txns.add(txn_id)
        out[label] += 1
    conn.commit()
    return out


# ------------------------------------------------------------------ account-number scan

FIDELITY_ACCOUNT = re.compile(r"\b[XYZ]\d{8}\b")
FIDELITY_ACCOUNT_PG = r"\y[XYZ][0-9]{8}\y"  # the same pattern in PostgreSQL regex syntax


def scan_for_account_numbers(conn: psycopg.Connection, needles: list[str]) -> dict[str, int]:
    """Count rows in every text/json column of every table that contain a Fidelity-format
    account number or one of ``needles``. Returns {"schema.table.column": hits} (no values)."""
    cols = conn.execute(
        """SELECT table_schema, table_name, column_name FROM information_schema.columns
           WHERE table_schema IN ('raw', 'core', 'text', 'agent')
             AND data_type IN ('text', 'jsonb', 'json', 'character varying')
           ORDER BY 1, 2, 3"""
    ).fetchall()
    pattern = FIDELITY_ACCOUNT_PG
    if needles:
        pattern = "(" + pattern + "|" + "|".join(re.escape(n) for n in needles) + ")"
    hits = {}
    for s, t, c in cols:
        n = conn.execute(
            sql.SQL("SELECT count(*) FROM {}.{} WHERE {}::text ~ %s").format(
                sql.Identifier(s), sql.Identifier(t), sql.Identifier(c)
            ),
            (pattern,),
        ).fetchone()[0]
        if n:
            hits[f"{s}.{t}.{c}"] = n
    return hits
