"""The discovery universe: config tickers (benchmarks + watchlist) plus the top holdings of each
tracked sector ETF from its latest N-PORT filing visible at ``as_of`` (point-in-time).

Price, news and filings sources and the candidate screen use the expanded list; transcripts
(roic.ai) stay on the watchlist.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence

import psycopg


def discovery_tickers(
    conn: psycopg.Connection, as_of: dt.datetime | None = None, top_n: int | None = None
) -> list[str]:
    rows = conn.execute(
        """WITH latest AS (
               SELECT DISTINCT ON (etf) etf, reporting_period FROM core.universe_members
               WHERE (%s::timestamptz IS NULL OR available_at <= %s)
               ORDER BY etf, reporting_period DESC)
           SELECT DISTINCT m.ticker FROM core.universe_members m JOIN latest USING (etf,
               reporting_period)
           WHERE (%s::int IS NULL OR m.rank <= %s) ORDER BY 1""",
        (as_of, as_of, top_n, top_n),
    ).fetchall()
    return [t for (t,) in rows]


def expand(
    conn: psycopg.Connection,
    base: Sequence[str],
    as_of: dt.datetime | None = None,
    top_n: int | None = None,
) -> list[str]:
    """``base`` first (order kept), then discovery names not already in it."""
    seen = list(dict.fromkeys(base))
    have = set(seen)
    return seen + [t for t in discovery_tickers(conn, as_of, top_n) if t not in have]
