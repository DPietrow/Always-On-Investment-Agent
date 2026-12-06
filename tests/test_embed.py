import datetime as dt
from types import SimpleNamespace

import pytest

from agent.inbox.embed import EMBED_DIMS, EMBED_MODEL, Embedder, EmbeddingError


class FakeClient:
    def __init__(self, dims=EMBED_DIMS):
        self.calls: list[list[str]] = []
        self.dims = dims

    def embed(self, *, model, input):
        self.calls.append(list(input))
        return SimpleNamespace(embeddings=[[float(len(t))] * self.dims for t in input])


def test_batches_and_order():
    client = FakeClient()
    e = Embedder(client=client, batch_size=2)
    vecs = e.embed_documents(["a", "bb", "ccc"])
    assert [v[0] for v in vecs] == [1.0, 2.0, 3.0]
    assert [len(c) for c in client.calls] == [2, 1]
    assert e.model == EMBED_MODEL


def test_wrong_dims_rejected():
    with pytest.raises(EmbeddingError, match="dims"):
        Embedder(client=FakeClient(dims=768)).embed_documents(["x"])


def test_query_gets_instruction_prefix():
    client = FakeClient()
    Embedder(client=client).embed_query("Is NVDA data center demand rising?")
    assert client.calls[0][0].startswith("Instruct: ")
    assert "Query: Is NVDA" in client.calls[0][0]


def test_empty_text_is_padded():
    client = FakeClient()
    Embedder(client=client).embed_documents([""])
    assert client.calls[0] == [" "]


# ---------- live: real Ollama + pgvector ----------

DOCS = [
    "[VST | news] Utilities face a grid power shortage as data center electricity demand surges.",
    "[KO | news] The beverage maker raised its dividend and reported steady soda volumes.",
]


@pytest.mark.local
def test_real_model_has_1024_dims():
    v = Embedder().embed_documents(["hello world"])[0]
    assert len(v) == EMBED_DIMS


@pytest.mark.local
@pytest.mark.db
def test_similar_query_ranks_right_chunk_first(conn):
    e = Embedder()
    vectors = e.embed_documents(DOCS)
    now = dt.datetime(2026, 3, 2, 18, tzinfo=dt.UTC)
    doc_id = conn.execute(
        "INSERT INTO text.documents (source, doc_type, available_at, known_at, trust_tier)"
        " VALUES ('test', 'news', %s, %s, 1) RETURNING doc_id",
        (now, now),
    ).fetchone()[0]
    for seq, (body, vec) in enumerate(zip(DOCS, vectors, strict=True)):
        conn.execute(
            "INSERT INTO text.chunks (doc_id, seq, header, body, embedding, embed_model)"
            " VALUES (%s, %s, '', %s, %s::vector, %s)",
            (doc_id, seq, body, str(vec), e.model),
        )
    q = e.embed_query("Which companies benefit from rising electricity demand for AI?")
    best = conn.execute(
        "SELECT body FROM text.chunks WHERE doc_id = %s ORDER BY embedding <=> %s::vector LIMIT 1",
        (doc_id, str(q)),
    ).fetchone()[0]
    assert best == DOCS[0]
