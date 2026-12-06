"""Duplicate clustering (P1.10): documents whose mean chunk embeddings have cosine similarity
above 0.9 and that were published within a week of each other share a ``cluster_id``; each
cluster counts as one source when counting independent evidence.
"""

from __future__ import annotations

import psycopg

THRESHOLD = 0.9
WINDOW_DAYS = 7


def cluster_documents(
    conn: psycopg.Connection, threshold: float = THRESHOLD, window_days: int = WINDOW_DAYS
) -> int:
    """Assign cluster ids to unclustered documents that have chunks. Returns docs assigned."""
    pending = conn.execute(
        """
        SELECT d.doc_id FROM text.documents d
        WHERE d.cluster_id IS NULL
          AND EXISTS (SELECT 1 FROM text.chunks c WHERE c.doc_id = d.doc_id
                      AND c.embedding IS NOT NULL)
        ORDER BY d.available_at, d.doc_id
        """
    ).fetchall()
    for (doc_id,) in pending:
        match = conn.execute(
            """
            WITH me AS (
                SELECT d.doc_id, d.available_at, avg(c.embedding) AS v
                FROM text.documents d JOIN text.chunks c USING (doc_id)
                WHERE d.doc_id = %(doc)s GROUP BY d.doc_id, d.available_at
            ), others AS (
                SELECT d.doc_id, d.cluster_id, avg(c.embedding) AS v
                FROM text.documents d JOIN text.chunks c USING (doc_id), me
                WHERE d.cluster_id IS NOT NULL AND d.doc_id <> me.doc_id
                  AND d.available_at BETWEEN me.available_at - make_interval(days => %(w)s)
                                         AND me.available_at + make_interval(days => %(w)s)
                GROUP BY d.doc_id, d.cluster_id
            )
            SELECT o.cluster_id, 1 - (o.v <=> me.v) AS sim
            FROM others o, me
            ORDER BY o.v <=> me.v
            LIMIT 1
            """,
            {"doc": doc_id, "w": window_days},
        ).fetchone()
        cluster = match[0] if match and match[1] is not None and match[1] > threshold else doc_id
        conn.execute(
            "UPDATE text.documents SET cluster_id = %s WHERE doc_id = %s", (cluster, doc_id)
        )
    return len(pending)
