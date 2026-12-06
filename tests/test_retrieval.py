"""P1.11: hybrid retrieval (fusion, point-in-time, ticker filter) and golden-set metrics."""

import csv
import datetime as dt
from types import SimpleNamespace

import psycopg
import pytest
from psycopg.types.json import Jsonb

from agent.clock import at_et
from agent.evals import golden
from agent.inbox.embed import EMBED_DIMS, Embedder
from agent.inbox.retrieval import search

pytestmark = pytest.mark.db
D = dt.date
T = at_et(D(2026, 3, 2), 9)


def onehot(i, noise_i=None, noise=0.0):
    v = [0.0] * EMBED_DIMS
    v[i] = 1.0
    if noise_i is not None:
        v[noise_i] = noise
    return v


CHUNKS = [
    # (ticker, body, vector, available_at)
    ("VST", "Grid power shortage lifts power prices for Vistra.", onehot(0), T),
    ("VST", "Vistra signed a nuclear power purchase agreement.", onehot(0, 1, 0.5), T),
    ("KO", "Soda volumes were steady and the dividend rose.", onehot(9), T),
    ("VST", "Future: power shortage worsens.", onehot(0), T + dt.timedelta(days=30)),
]


@pytest.fixture
def conn(migrated_dsn):
    with psycopg.connect(migrated_dsn) as c:
        c.execute("TRUNCATE text.documents CASCADE")
        ids = []
        for i, (ticker, body, vec, when) in enumerate(CHUNKS):
            raw = c.execute(
                "INSERT INTO raw.documents (source, fetched_at, available_at, content_hash,"
                " payload) VALUES ('ret-test', %s, %s, %s, %s) RETURNING raw_id",
                (when, when, f"ret-{i}-{when}", Jsonb({})),
            ).fetchone()[0]
            doc = c.execute(
                "INSERT INTO text.documents (raw_id, source, doc_type, published_at,"
                " available_at, known_at, title, trust_tier) VALUES (%s,'t','transcript',%s,%s,"
                "%s,'x',1) RETURNING doc_id",
                (raw, when, when, when),
            ).fetchone()[0]
            c.execute("INSERT INTO text.doc_tickers VALUES (%s, %s, 1.0)", (doc, ticker))
            ids.append(
                c.execute(
                    "INSERT INTO text.chunks (doc_id, seq, header, body, embedding, embed_model)"
                    " VALUES (%s, 0, %s, %s, %s::vector, 'fake') RETURNING chunk_id",
                    (doc, f"[{ticker} | test]", body, str(vec)),
                ).fetchone()[0]
            )
        c.ids = ids
        yield c
        c.rollback()


def test_fusion_ranks_text_and_vector_matches_first(conn):
    hits = search(conn, "power shortage", onehot(0), at_et(D(2026, 3, 10), 9), k=3)
    assert hits[0].chunk_id == conn.ids[0]  # top in both rankings
    assert conn.ids[2] not in [h.chunk_id for h in hits[:2]]


def test_point_in_time_excludes_future_chunks(conn):
    hits = search(conn, "power shortage worsens", onehot(0), at_et(D(2026, 3, 10), 9), k=8)
    assert conn.ids[3] not in [h.chunk_id for h in hits]
    later = search(conn, "power shortage worsens", onehot(0), at_et(D(2026, 4, 10), 9), k=8)
    assert conn.ids[3] in [h.chunk_id for h in later]


def test_ticker_filter(conn):
    hits = search(conn, "dividend", onehot(9), at_et(D(2026, 3, 10), 9), tickers=["VST"], k=8)
    assert conn.ids[2] not in [h.chunk_id for h in hits]


class FakeEmbedder(Embedder):
    def __init__(self):
        super().__init__(client=SimpleNamespace(embed=lambda **kw: None))

    def embed_query(self, query, task=""):
        return onehot(0)


def test_golden_export_and_recall(conn, tmp_path):
    path = golden.export_retrieval_candidates(
        conn, FakeEmbedder(), at_et(D(2026, 3, 10), 9), tmp_path, n_queries=2, per_query=5
    )
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    assert rows and {"query", "chunk_id", "relevant (y/n)"} <= rows[0].keys()
    # Label: the two VST chunks are relevant for the first query.
    for r in rows:
        r["relevant (y/n)"] = (
            "y" if int(r["chunk_id"]) in conn.ids[:2] and r["query_id"] == "0" else "n"
        )
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=rows[0].keys())
        w.writeheader()
        w.writerows(rows)
    recall = golden.recall_at_k(conn, FakeEmbedder(), at_et(D(2026, 3, 10), 9), path)
    assert recall == 1.0


def test_tagging_precision(tmp_path):
    path = tmp_path / golden.TAGGING_FILE
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["doc_id", "ticker", "correct (y/n)"])
        w.writerows([[1, "A", "y"], [2, "B", "y"], [3, "C", "n"], [4, "D", ""]])
    assert golden.tagging_precision(path) == (pytest.approx(2 / 3), 3)


@pytest.mark.db
def test_search_works_on_dict_row_connections(migrated_dsn):
    """The chat tools connect with dict_row; Hit(*dict) unpacked the column names."""
    import datetime as dt

    import psycopg
    from psycopg.rows import dict_row

    from agent.inbox.retrieval import search

    now = dt.datetime.now(dt.UTC)
    with psycopg.connect(migrated_dsn, row_factory=dict_row) as c:
        doc = c.execute(
            "INSERT INTO text.documents (source, doc_type, available_at, known_at, title,"
            " trust_tier) VALUES ('t', 'news', %s, %s, 'tariff costs', 2) RETURNING doc_id",
            (now - dt.timedelta(days=1), now - dt.timedelta(days=1)),
        ).fetchone()["doc_id"]
        c.execute(
            "INSERT INTO text.chunks (doc_id, seq, header, body, embedding, embed_model)"
            " VALUES (%s, 0, 'h', 'tariffs raised our costs', %s::vector, 'x')",
            (doc, str([0.01] * 1024)),
        )
        hits = search(c, "tariffs costs", [0.01] * 1024, now, k=3)
        c.rollback()
    assert hits
    assert all(
        isinstance(h.chunk_id, int) and isinstance(h.available_at, dt.datetime) for h in hits
    )
