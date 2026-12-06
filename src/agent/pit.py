"""Point-in-time reads (project plan 16.1).

Every read of facts filters on ``available_at <= as_of(clock)`` so a simulated or replayed run
sees exactly what a live run would have seen at that moment.
"""

from __future__ import annotations

import datetime as dt

from psycopg import sql

from agent.clock import Clock


def as_of(clock: Clock) -> dt.datetime:
    """The cut-off for point-in-time queries: the clock's current time."""
    return clock.now()


def visible(column: str = "available_at", table: str | None = None) -> sql.Composed:
    """SQL fragment ``[table.]column <= %(as_of)s``; pass ``{"as_of": as_of(clock)}``."""
    ident = sql.Identifier(table, column) if table else sql.Identifier(column)
    return sql.SQL("{} <= %(as_of)s").format(ident)
