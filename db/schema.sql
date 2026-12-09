-- Fiskal Asistent: shema baze
CREATE EXTENSION IF NOT EXISTS vector;

-- Izvorni dokumenti (PDF, TXT, MD)
CREATE TABLE IF NOT EXISTS documents (
    id          SERIAL PRIMARY KEY,
    filename    TEXT NOT NULL UNIQUE,
    sha256      TEXT NOT NULL,          -- za preskakanje nepromijenjenih datoteka
    title       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Dijelovi (chunkovi) dokumenata s embeddingom
-- nomic-embed-text daje vektore duljine 768
CREATE TABLE IF NOT EXISTS chunks (
    id           SERIAL PRIMARY KEY,
    document_id  INT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index  INT NOT NULL,
    page         INT,                   -- stranica u PDF-u (za citiranje izvora)
    content      TEXT NOT NULL,
    embedding    vector(768) NOT NULL,
    -- full-text indeks za kasniju hibridnu pretragu ('simple' jer Postgres nema hrvatski rječnik)
    tsv          tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
    UNIQUE (document_id, chunk_index)
);

-- Vektorski indeks (HNSW, kosinusna udaljenost)
CREATE INDEX IF NOT EXISTS chunks_embedding_idx
    ON chunks USING hnsw (embedding vector_cosine_ops);

-- Full-text indeks
CREATE INDEX IF NOT EXISTS chunks_tsv_idx
    ON chunks USING gin (tsv);
