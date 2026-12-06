"""P6.5: contribution periods (project plan 1, "Contribution window").

* Periods: one per expected date (15th and month end, shifted to the previous trading day),
  each with a 7-trading-day window. ``buy-candidates`` runs the evening before.
* After each sync (``cash-check``): a deposit (CONTRIBUTION >= $500 in the window) or a cash
  increase >= $500 since the previous snapshot funds the open period once -> "Cash arrived"
  plus a re-check of the buy candidates that moved > 5% or have new filings or news.
* A window that ends with no deposit -> ``skipped`` (no reminders); funded windows -> ``closed``.
"""

from __future__ import annotations

import datetime as dt

import psycopg

from agent.portfolio import CASH_TICKER
from agent.schedule import calendar as cal

MIN_DEPOSIT = 500.0
MOVE_RECHECK = 0.05


def ensure_periods(conn: psycopg.Connection, today: dt.date) -> int:
    added = 0
    for d in cal.contribution_dates_between(
        today - dt.timedelta(days=20), today + dt.timedelta(days=40)
    ):
        row = conn.execute(
            "INSERT INTO agent.contribution_periods (expected_date, window_end, status)"
            " VALUES (%s, %s, 'open') ON CONFLICT (expected_date) DO NOTHING RETURNING 1",
            (d, cal.contribution_window_end(d)),
        ).fetchone()
        added += row is not None
    return added


def open_period(conn: psycopg.Connection, today: dt.date):
    """The period whose window contains ``today`` (status open), if any."""
    return conn.execute(
        "SELECT period_id, expected_date, window_end FROM agent.contribution_periods"
        " WHERE status = 'open' AND expected_date <= %s AND window_end >= %s"
        " ORDER BY expected_date LIMIT 1",
        (today, today),
    ).fetchone()


def _cash_increase(conn, alias: str, now: dt.datetime) -> float:
    rows = conn.execute(
        """SELECT market_value FROM core.broker_positions WHERE account_alias = %s
           AND ticker = %s AND available_at <= %s ORDER BY as_of DESC LIMIT 2""",
        (alias, CASH_TICKER, now),
    ).fetchall()
    return float(rows[0][0]) - float(rows[1][0]) if len(rows) == 2 else 0.0


def _deposit(conn, alias: str, start: dt.date, end: dt.date) -> float:
    row = conn.execute(
        """SELECT coalesce(sum(amount), 0) FROM core.broker_txns WHERE account_alias = %s
           AND action = 'CONTRIBUTION' AND trade_date BETWEEN %s AND %s AND amount > 0""",
        (alias, start, end),
    ).fetchone()
    return float(row[0])


def cash_check(conn: psycopg.Connection, alias: str, now: dt.datetime) -> dict | None:
    """Run after a sync. Returns the funded period ({period_id, expected_date, amount}) the first
    time cash arrives in an open window, else None. Also closes finished windows."""
    today = now.date()
    ensure_periods(conn, today)
    close_finished(conn, today)
    p = open_period(conn, today)
    if p is None:
        conn.commit()
        return None
    pid, expected, end = p
    # deposits a few days early count for the period (the window opens on the expected date)
    deposit = _deposit(conn, alias, expected - dt.timedelta(days=3), min(today, end))
    amount = max(deposit, _cash_increase(conn, alias, now))
    if amount < MIN_DEPOSIT:
        conn.commit()
        return None
    conn.execute(
        "UPDATE agent.contribution_periods SET status = 'funded', deposit_amount = %s,"
        " deposit_at = %s WHERE period_id = %s AND status = 'open'",
        (amount, now, pid),
    )
    conn.commit()
    return {"period_id": pid, "expected_date": expected, "amount": amount}


def close_finished(conn: psycopg.Connection, today: dt.date) -> None:
    conn.execute(
        "UPDATE agent.contribution_periods SET status = CASE status WHEN 'open' THEN 'skipped'"
        " ELSE 'closed' END WHERE status IN ('open', 'funded') AND window_end < %s",
        (today,),
    )


def recheck(conn: psycopg.Connection, expected: dt.date, now: dt.datetime) -> list[str]:
    """Buy candidates of this period that moved > 5% since posting or have new filings/news."""
    rows = conn.execute(
        """SELECT DISTINCT ON (r.ticker) r.ticker, r.price_at_post, r.posted_at
           FROM agent.recommendations r JOIN agent.runs u USING (run_id)
           WHERE u.job_name = 'buy-candidates' AND u.run_date = %s
           ORDER BY r.ticker, r.posted_at DESC""",
        (cal.buy_candidates_day(expected),),
    ).fetchall()
    out = []
    for ticker, price0, posted in rows:
        why = []
        last = conn.execute(
            "SELECT close FROM core.prices_daily WHERE ticker = %s AND available_at <= %s"
            " ORDER BY date DESC LIMIT 1",
            (ticker, now),
        ).fetchone()
        if last and price0:
            move = float(last[0]) / float(price0) - 1
            if abs(move) > MOVE_RECHECK:
                why.append(f"moved {move:+.1%} since it was posted")
        n_docs = conn.execute(
            """SELECT count(*) FROM text.documents d JOIN text.doc_tickers t USING (doc_id)
               WHERE t.ticker = %s AND t.relevance >= 0.5
                 AND d.available_at > %s AND d.available_at <= %s
               AND d.doc_type <> 'newsletter'""",
            (ticker, posted, now),
        ).fetchone()[0]
        if n_docs:
            why.append(f"{n_docs} new filing/news item(s)")
        if why:
            out.append(f"- {ticker}: " + "; ".join(why))
    return out


def cash_arrived_message(period: dict, recheck_lines: list[str], names: int) -> str:
    head = (
        f"💵 **Cash arrived** for the {period['expected_date']:%Y-%m-%d} contribution "
        f"window. Room for {names} position(s) at the minimum size."
    )
    if not recheck_lines:
        return head + " The buy candidates haven't moved much and have no new filings or news."
    return head + " Re-check before buying:\n" + "\n".join(recheck_lines)
