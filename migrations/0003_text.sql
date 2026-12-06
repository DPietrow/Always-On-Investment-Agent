-- P0.5: text index (project plan 6.2, 5.3, 5.4).

CREATE TABLE text.documents (
    doc_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    raw_id        bigint REFERENCES raw.documents (raw_id),
    source        text        NOT NULL,
    doc_type      text        NOT NULL,
    published_at  timestamptz,
    available_at  timestamptz NOT NULL,
    known_at      timestamptz NOT NULL,
    title         text,
    trust_tier    smallint    NOT NULL CHECK (trust_tier BETWEEN 0 AND 3),
    cluster_id    bigint
);
CREATE INDEX text_documents_available_idx ON text.documents (available_at);
CREATE INDEX text_documents_source_published_idx ON text.documents (source, published_at);
CREATE INDEX text_documents_cluster_idx ON text.documents (cluster_id);

CREATE TABLE text.doc_tickers (
    doc_id     bigint NOT NULL REFERENCES text.documents (doc_id) ON DELETE CASCADE,
    ticker     text   NOT NULL,
    relevance  real,
    PRIMARY KEY (doc_id, ticker)
);
CREATE INDEX doc_tickers_ticker_idx ON text.doc_tickers (ticker, doc_id);

CREATE TABLE text.chunks (
    chunk_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doc_id       bigint NOT NULL REFERENCES text.documents (doc_id) ON DELETE CASCADE,
    seq          integer NOT NULL,
    section      text,
    speaker      text,
    header       text   NOT NULL,
    body         text   NOT NULL,
    tsv          tsvector GENERATED ALWAYS AS
                 (to_tsvector('english', coalesce(header, '') || ' ' || body)) STORED,
    embedding    vector(1024),
    embed_model  text   NOT NULL,
    UNIQUE (doc_id, seq)
);
CREATE INDEX chunks_tsv_idx ON text.chunks USING gin (tsv);
CREATE INDEX chunks_embedding_idx ON text.chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_doc_idx ON text.chunks (doc_id);
