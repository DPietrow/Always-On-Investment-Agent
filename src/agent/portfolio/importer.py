"""CSV fallback import and broker-vs-CSV position reconciliation (P6.2 / Phase 6 exit)."""

from __future__ import annotations

import datetime as dt

import psycopg

from agent.portfolio.fidelity_csv import Position, Txn


def import_history(conn: psycopg.Connection, txns: list[Txn], alias: str, now: dt.datetime) -> int:
    """Store CSV transactions dated *before* the earliest SnapTrade transaction (the CSV is the
    history load and the fallback; the two sources use different ids, so overlapping dates would
    double count). With no SnapTrade data, everything is imported. Returns rows added."""
    cutoff = conn.execute(
        "SELECT min(trade_date) FROM core.broker_txns WHERE account_alias = %s"
        " AND txn_id LIKE 'snaptrade:%%'",
        (alias,),
    ).fetchone()[0]
    added = 0
    for t in txns:
        if cutoff is not None and t.trade_date >= cutoff:
            continue
        row = conn.execute(
            "INSERT INTO core.broker_txns (txn_id, account_alias, trade_date, action, ticker,"
            " quantity, price, amount, available_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (txn_id) DO NOTHING RETURNING txn_id",
            (t.key, alias, t.trade_date, t.action, t.ticker, t.quantity, t.price, t.amount, now),
        ).fetchone()
        added += row is not None
    conn.commit()
    return added


def latest_positions(conn: psycopg.Connection, alias: str) -> dict[str, float]:
    return {
        t: float(q)
        for t, q in conn.execute(
            """SELECT ticker, quantity FROM core.broker_positions WHERE account_alias = %s
           AND as_of = (SELECT max(as_of) FROM core.broker_positions WHERE account_alias = %s)""",
            (alias, alias),
        )
    }


def compare(
    broker: dict[str, float], csv_positions: list[Position], cash_ticker: str, tol: float = 1e-3
) -> list[str]:
    """Ticker + quantity mismatches between a broker snapshot and a same-day CSV export
    (cash is compared separately: settlement timing makes it differ legitimately)."""
    csv_q = {p.ticker: p.quantity for p in csv_positions if p.ticker != cash_ticker}
    sec = {t: q for t, q in broker.items() if t != cash_ticker}
    issues = [f"{t}: only in broker data" for t in sorted(set(sec) - set(csv_q))]
    issues += [f"{t}: only in CSV" for t in sorted(set(csv_q) - set(sec))]
    issues += [
        f"{t}: quantity differs"
        for t in sorted(set(sec) & set(csv_q))
        if abs(sec[t] - csv_q[t]) > tol * max(1.0, abs(csv_q[t]))
    ]
    return issues
