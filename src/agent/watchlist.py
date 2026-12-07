"""The effective watchlist (owner request 2026-12-07).

The config's ``universe.watchlist`` is the seed. On top of it:

* **holdings**: every ticker in the latest broker snapshot (``core.held_tickers``), so a new
  position is watched from the next job after the morning broker sync;
* **owner changes** from #chat ("watch MSFT", "stop watching GLD"): proposed by the chat model,
  active only after the owner's ✅ (``agent.watchlist_changes``; migration 0026).

effective = seed + holdings + active adds - active removals (order kept, no duplicates). A
removal wins over the seed and holdings: it is the owner's explicit choice.

Jobs resolve it when they start (``with_watchlist``). Backfills and replays keep the config
list, so history stays reproducible.
"""

from __future__ import annotations

import datetime as dt
import re

import psycopg

from agent.config import TICKER

TICKER_RE = re.compile(TICKER)
ACTIONS = ("add", "remove")
WATCH_TAG = re.compile(r"\[watch #(\d+)\]")


def _money_market(ticker: str) -> bool:
    from agent.portfolio.fidelity_csv import MONEY_MARKET

    return bool(MONEY_MARKET.match(ticker))


def held(conn: psycopg.Connection) -> list[str]:
    """Tickers held now (latest snapshot of every account); cash and money market excluded."""
    rows = conn.execute("SELECT DISTINCT ticker FROM core.held_tickers ORDER BY ticker").fetchall()
    return [t for (t,) in rows if TICKER_RE.match(t) and not _money_market(t)]


def changes(conn: psycopg.Connection) -> dict[str, str]:
    """Active owner changes: ticker -> 'add' | 'remove'."""
    return dict(
        conn.execute(
            "SELECT ticker, action FROM agent.watchlist_changes WHERE status = 'active'"
            " ORDER BY decided_at, change_id"
        ).fetchall()
    )


def entries(conn: psycopg.Connection, seed: list[str]) -> list[dict]:
    """Every watched ticker with why it is watched (config / holding / added by you)."""
    owner = changes(conn)
    why: dict[str, str] = {}
    for t in seed:
        why.setdefault(t, "config")
    for t in held(conn):
        why.setdefault(t, "holding")
    for t, action in owner.items():
        if action == "add":
            why.setdefault(t, "added by you")
    return [{"ticker": t, "why": w} for t, w in why.items() if owner.get(t) != "remove"]


def effective(conn: psycopg.Connection, seed: list[str]) -> list[str]:
    return [e["ticker"] for e in entries(conn, seed)]


def removed(conn: psycopg.Connection) -> list[str]:
    return sorted(t for t, a in changes(conn).items() if a == "remove")


def with_watchlist(cfg, conn: psycopg.Connection):
    """A copy of ``cfg`` whose ``universe.watchlist`` is the effective one. On a database
    error (an old schema, a role without access) the config list stays: fail safe. The read
    runs in its own (sub)transaction, so the caller's pending work is never committed or lost."""
    if not hasattr(cfg, "model_copy") or getattr(cfg, "universe", None) is None:
        return cfg  # a test stand-in without a universe
    try:
        with conn.transaction():
            wl = effective(conn, list(cfg.universe.watchlist))
    except psycopg.Error:
        return cfg
    universe = cfg.universe.model_copy(update={"watchlist": wl})
    return cfg.model_copy(update={"universe": universe})


# ------------------------------------------------------------------ owner changes (chat)


class WatchlistError(ValueError):
    """A change that can't be proposed (unknown ticker, nothing to change)."""


def propose(
    conn: psycopg.Connection,
    ticker: str,
    action: str,
    seed: list[str],
    source_msg_id: int | None,
    at: dt.datetime,
) -> tuple[int, str]:
    """Store a proposed change; returns (change_id, the message asking for ✅)."""
    t = str(ticker or "").strip().upper().lstrip("$")
    if action not in ACTIONS:
        raise WatchlistError(f"action must be add or remove, not {action!r}")
    if not TICKER_RE.match(t):
        raise WatchlistError(f"{ticker!r} is not a ticker")
    current = effective(conn, seed)
    if action == "add":
        if t in current:
            raise WatchlistError(f"{t} is already on the watchlist")
        row = conn.execute("SELECT name FROM core.securities WHERE ticker = %s", (t,)).fetchone()
        if row is None:
            raise WatchlistError(f"{t} is not a listed US security I know of")
        name = row[0]
    else:
        if t not in current:
            raise WatchlistError(f"{t} is not on the watchlist")
        name = None
    change_id = conn.execute(
        "SELECT agent.propose_watchlist(%s, %s, %s, %s)", (t, action, source_msg_id, at)
    ).fetchone()[0]
    return change_id, proposal_message(change_id, t, action, name, t in held(conn))


def proposal_message(
    change_id: int, ticker: str, action: str, name: str | None, is_held: bool
) -> str:
    if action == "add":
        what = f"Add {ticker}{f' ({name})' if name else ''} to your watchlist"
        effect = "it gets full news, filings and earnings coverage from the next evening ingest"
    else:
        what = f"Stop watching {ticker}"
        effect = (
            "you still hold it, so it stays in your portfolio checks, but it gets no watchlist "
            "news coverage"
            if is_held
            else "it drops out of the watchlist news and events"
        )
    return f"{what}? ({effect}.) React ✅ to confirm or ❌ to cancel. [watch #{change_id}]"


def change_from_message(text: str) -> int | None:
    m = WATCH_TAG.search(text or "")
    return int(m[1]) if m else None


def confirm(conn: psycopg.Connection, change_id: int, at: dt.datetime) -> bool:
    return bool(
        conn.execute("SELECT agent.confirm_watchlist(%s, %s)", (change_id, at)).fetchone()[0]
    )


def decline(conn: psycopg.Connection, change_id: int, at: dt.datetime) -> bool:
    return bool(
        conn.execute("SELECT agent.decline_watchlist(%s, %s)", (change_id, at)).fetchone()[0]
    )


def ack(conn: psycopg.Connection, change_id: int, confirmed: bool) -> str | None:
    row = conn.execute(
        "SELECT ticker, action FROM agent.watchlist_changes WHERE change_id = %s", (change_id,)
    ).fetchone()
    if row is None:
        return None
    t, action = row
    if not confirmed:
        return f"❌ Cancelled: the watchlist stays as it was for {t}."
    if action == "add":
        return f"✅ Done: {t} is on your watchlist."
    return f"✅ Done: {t} is off your watchlist."
