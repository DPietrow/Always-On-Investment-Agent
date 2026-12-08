"""The owner's 👍/👎 ratings of reports (owner requests 2026-12-08).

A report posts in several Discord messages ("parts") and the owner may react on any of them.
Each thumb on each part is tracked: adding one stores ``up``/``down`` with the part's message
id, taking it off stores ``up_removed``/``down_removed``. A report's rating is the most recent
thumb still on any of its parts, or no rating once every thumb is off. So 👍 on all four parts
is one 👍, a later 👎 on any part outranks them, and removing your only 👍 un-rates the report.

Chat feedback (``record_feedback``) has no message id: each such row stands on its own.
"""

from __future__ import annotations

import datetime as dt

import psycopg

KINDS = ("up", "down")
REMOVED = "_removed"

# The latest event per (report, part, thumb); a report's rating is its newest standing thumb.
_RATINGS = """
WITH ev AS (
    SELECT run_id, label_id, labeled_at, reaction,
           coalesce(message_id, 'label:' || label_id) AS part,
           replace(reaction, '_removed', '') AS kind
    FROM agent.human_labels WHERE labeled_at < %(end)s
), latest AS (
    SELECT DISTINCT ON (run_id, part, kind) run_id, label_id, labeled_at, reaction FROM ev
    ORDER BY run_id, part, kind, labeled_at DESC, label_id DESC
)
SELECT DISTINCT ON (run_id) run_id, reaction, labeled_at FROM latest
WHERE reaction IN ('up', 'down')
ORDER BY run_id, labeled_at DESC, label_id DESC
"""


def standing(conn: psycopg.Connection, message_id: str) -> set[str]:
    """The thumbs currently on one report part, as recorded."""
    rows = conn.execute(
        """SELECT DISTINCT ON (replace(reaction, '_removed', '')) reaction
           FROM agent.human_labels WHERE message_id = %s
           ORDER BY replace(reaction, '_removed', ''), labeled_at DESC, label_id DESC""",
        (message_id,),
    ).fetchall()
    return {r for (r,) in rows if r in KINDS}


def record(
    conn: psycopg.Connection,
    run_id: int,
    message_id: str,
    kind: str,
    present: bool,
    at: dt.datetime,
) -> bool:
    """Record a thumb added to (``present``) or taken off one part. False when that is
    already the recorded state (a repeat, or a startup catch-up that finds nothing new)."""
    if kind not in KINDS or (kind in standing(conn, message_id)) == present:
        return False
    conn.execute(
        "INSERT INTO agent.human_labels (run_id, reaction, message_id, labeled_at)"
        " VALUES (%s, %s, %s, %s)",
        (run_id, kind if present else kind + REMOVED, message_id, at),
    )
    return True


def report_ratings(
    conn: psycopg.Connection, start: dt.datetime, end: dt.datetime
) -> dict[int, str]:
    """run_id -> 'up'/'down': each report's rating as of ``end``, for ratings given since
    ``start``. Unrated reports (no thumbs, or all taken off) are absent."""
    rows = conn.execute(_RATINGS, {"end": end}).fetchall()
    return {run_id: reaction for run_id, reaction, at in rows if at >= start}
