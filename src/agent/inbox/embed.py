"""Local embeddings with Qwen3-Embedding-0.6B served by Ollama (project plan 4, 5.3).

Every stored vector records ``embed_model`` so a model change means re-running one job.
Documents are embedded as-is; search queries get Qwen3's instruction prefix, which the model
was trained with for asymmetric retrieval.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Protocol

EMBED_MODEL = "qwen3-embedding:0.6b"
EMBED_DIMS = 1024
DEFAULT_BATCH = 32
QUERY_TASK = "Given a question about a company or the market, retrieve relevant passages"


class EmbeddingError(RuntimeError):
    pass


class _EmbedResponse(Protocol):
    embeddings: Sequence[Sequence[float]]


class EmbedClient(Protocol):
    def embed(self, *, model: str, input: list[str]) -> _EmbedResponse: ...


class Embedder:
    def __init__(
        self,
        client: EmbedClient | None = None,
        model: str = EMBED_MODEL,
        dims: int = EMBED_DIMS,
        batch_size: int = DEFAULT_BATCH,
    ) -> None:
        if client is None:
            import ollama

            client = ollama.Client()
        self._client = client
        self.model = model
        self.dims = dims
        self.batch_size = batch_size

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = [t if t.strip() else " " for t in texts[start : start + self.batch_size]]
            resp = self._client.embed(model=self.model, input=batch)
            vectors = [list(map(float, v)) for v in resp.embeddings]
            if len(vectors) != len(batch):
                raise EmbeddingError(f"expected {len(batch)} vectors, got {len(vectors)}")
            for v in vectors:
                self._check(v)
            out.extend(vectors)
        return out

    def embed_query(self, query: str, task: str = QUERY_TASK) -> list[float]:
        return self.embed_documents([f"Instruct: {task}\nQuery: {query}"])[0]

    def _check(self, vector: list[float]) -> None:
        if len(vector) != self.dims:
            raise EmbeddingError(f"{self.model} returned {len(vector)} dims, expected {self.dims}")
        if not all(math.isfinite(x) for x in vector):
            raise EmbeddingError("embedding contains non-finite values")
