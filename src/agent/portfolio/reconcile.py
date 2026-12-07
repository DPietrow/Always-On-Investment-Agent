"""P6.3: chat trade claims vs broker data (project plan 10.2).

* A chat claim confirmed by a later sync -> ``confirmed`` (linked to the broker transaction).
* A claim not seen after two syncs -> ``asked``: the agent asks the owner in chat.
* A recent broker trade nobody mentioned -> ``unclaimed``: the next report asks about it.
"""

from __future__ import annotations

import datetime as dt
import re

import psycopg

from agent.portfolio.fidelity_csv import MONEY_MARKET

ASK_AFTER_SYNCS = 2
MATCH_DAYS_BEFORE = 5  # a claim may be made a few days after the trade date
UNCLAIMED_LOOKBACK = dt.timedelta(days=7)  # only recent trades (never the whole history)
SIDE_ACTIONS = {"buy": ("BUY",), "sell": ("SELL",)}
TICKER = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")


def record_claim(
    conn: psycopg.Connection, ticker: str, side: str, source_msg_id: int | None, now: dt.datetime
) -> int:
    t = ticker.strip().upper().lstrip("$")
    if not TICKER.match(t) or side not in SIDE_ACTIONS:
        raise ValueError("claim needs a ticker and side buy/sell")
    return conn.execute(
        "INSERT INTO agent.trade_claims (source, source_msg_id, ticker, side, claimed_at, status)"
        " VALUES ('chat', %s, %s, %s, %s, 'open') RETURNING claim_id",
        (source_msg_id, t, side, now),
    ).fetchone()[0]


def chat_claims(conn: psycopg.Connection, now: dt.datetime, days: int = 60) -> list[dict]:
    """The owner's trade claims from chat (recent or still unresolved), for the chat model."""
    return [
        {"claim_id": c, "ticker": t, "side": s, "claimed_at": a.isoformat(), "status": st}
        for c, t, s, a, st in conn.execute(
            "SELECT claim_id, ticker, side, claimed_at, status FROM agent.trade_claims"
            " WHERE source = 'chat' AND (status IN ('open', 'asked') OR claimed_at >= %s)"
            " ORDER BY claim_id DESC LIMIT 20",
            (now - dt.timedelta(days=days),),
        )
    ]


def retract_claim(conn: psycopg.Connection, claim_id: int, now: dt.datetime) -> bool:
    """The owner says a claimed trade didn't happen. Only unresolved chat claims can be
    retracted; a claim the broker confirmed stays confirmed."""
    row = conn.execute(
        "UPDATE agent.trade_claims SET status = 'retracted', resolved_at = %s"
        " WHERE claim_id = %s AND source = 'chat' AND status IN ('open', 'asked')"
        " RETURNING claim_id",
        (now, claim_id),
    ).fetchone()
    return row is not None


def _match(conn, ticker: str, side: str, since: dt.date) -> str | None:
    row = conn.execute(
        """SELECT b.txn_id FROM core.broker_txns b
           WHERE b.ticker = %s AND b.action = ANY(%s) AND b.trade_date >= %s
             AND NOT EXISTS (SELECT 1 FROM agent.trade_claims c WHERE c.txn_id = b.txn_id)
           ORDER BY b.trade_date LIMIT 1""",
        (ticker, list(SIDE_ACTIONS[side]), since),
    ).fetchone()
    return row[0] if row else None


def after_sync(conn: psycopg.Connection, now: dt.datetime) -> list[str]:
    """Run after every broker sync. Returns chat questions for claims still unseen."""
    questions = []
    for cid, ticker, side, claimed_at, seen in conn.execute(
        "SELECT claim_id, ticker, side, claimed_at, syncs_seen FROM agent.trade_claims"
        " WHERE status = 'open' ORDER BY claim_id"
    ).fetchall():
        since = claimed_at.date() - dt.timedelta(days=MATCH_DAYS_BEFORE)
        txn = _match(conn, ticker, side, since)
        if txn:
            conn.execute(
                "UPDATE agent.trade_claims SET status = 'confirmed', txn_id = %s,"
                " resolved_at = %s, syncs_seen = syncs_seen + 1 WHERE claim_id = %s",
                (txn, now, cid),
            )
            continue
        seen += 1
        status = "asked" if seen >= ASK_AFTER_SYNCS else "open"
        conn.execute(
            "UPDATE agent.trade_claims SET syncs_seen = %s, status = %s,"
            " resolved_at = CASE WHEN %s = 'asked' THEN %s END WHERE claim_id = %s",
            (seen, status, status, now, cid),
        )
        if status == "asked":
            questions.append(
                f"You mentioned that you {'bought' if side == 'buy' else 'sold'} {ticker} on "
                f"{claimed_at:%Y-%m-%d}, but the last {seen} broker syncs don't show it. Did the "
                "order go through (or was it in another account, which I don't sync)? "
                f"[claim #{cid}]"
            )
    for txn_id, ticker, action in conn.execute(
        """SELECT b.txn_id, b.ticker, b.action FROM core.broker_txns b
           WHERE b.action IN ('BUY', 'SELL') AND b.ticker IS NOT NULL AND b.trade_date >= %s
             AND NOT EXISTS (SELECT 1 FROM agent.trade_claims c WHERE c.txn_id = b.txn_id)
           ORDER BY b.trade_date""",
        ((now - UNCLAIMED_LOOKBACK).date(),),
    ).fetchall():
        if MONEY_MARKET.match(ticker):  # the cash sweep moves on its own: nothing to ask
            continue
        conn.execute(
            "INSERT INTO agent.trade_claims (source, ticker, side, claimed_at, status, txn_id)"
            " VALUES ('broker', %s, %s, %s, 'unclaimed', %s)",
            (ticker, "buy" if action == "BUY" else "sell", now, txn_id),
        )
    conn.commit()
    return questions


def report_questions(conn: psycopg.Connection) -> tuple[list[int], str | None]:
    """Unclaimed broker trades for the next report: (claim ids, one question line)."""
    rows = conn.execute(
        """SELECT c.claim_id, c.ticker, c.side, b.trade_date FROM agent.trade_claims c
           JOIN core.broker_txns b USING (txn_id)
           WHERE c.status = 'unclaimed' ORDER BY b.trade_date, c.ticker"""
    ).fetchall()
    ids = [r[0] for r in rows]
    rows = [r for r in rows if not MONEY_MARKET.match(r[1] or "")]  # cash sweep, not a decision
    if not rows:
        return ids, None  # only sweep moves: settled without asking
    counts: dict[tuple, int] = {}
    for _, t, side, d in rows:  # several fills of one order read as one line
        counts[(side, t, d)] = counts.get((side, t, d), 0) + 1
    items = ", ".join(
        f"{'bought' if side == 'buy' else 'sold'} {t} "
        f"({d:%Y-%m-%d}{f', {n} orders' if n > 1 else ''})"
        for (side, t, d), n in counts.items()
    )
    return ids, (
        f"**Portfolio question:** the broker shows you {items}, which you didn't mention in "
        "chat. What was the reasoning? (Reply here; it helps me learn your style.)"
    )


def mark_mentioned(conn: psycopg.Connection, ids: list[int], now: dt.datetime) -> None:
    if ids:
        conn.execute(
            "UPDATE agent.trade_claims SET status = 'mentioned', resolved_at = %s"
            " WHERE claim_id = ANY(%s) AND status = 'unclaimed'",
            (now, ids),
        )
