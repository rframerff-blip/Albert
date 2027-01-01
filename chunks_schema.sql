-- chunks_schema.sql
-- Paragraph-level chunks derived from `memories` (System A, the semantic store).
--
-- `memories` stays the untouched source of record. `chunks` is a DERIVED
-- projection: one row per paragraph-chunk of an answer. You can TRUNCATE and
-- rebuild it at any time without touching `memories`. On a chunk hit at
-- retrieval time, resolve back to the parent via parent_id for full context.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    parent_id       bigint NOT NULL
                        REFERENCES memories(id) ON DELETE CASCADE,  -- <-- confirm memories PK name
    position        int    NOT NULL,            -- 0-based order of the chunk within its parent answer
    chunk_text      text   NOT NULL,
    chunk_embedding vector(384),                -- all-MiniLM-L6-v2; nullable so you could load text then embed
    UNIQUE (parent_id, position)                -- also gives a usable index on parent_id (leading col)
);

-- Vector index. Build it AFTER the first bulk load (faster, and HNSW quality is
-- the same either way). Use the SAME ops class your `memories` embedding index
-- uses so retrieval is apples-to-apples. all-MiniLM-L6-v2 + cosine is the
-- standard pairing, so cosine is the default here:
--
--   CREATE INDEX chunks_embedding_hnsw
--       ON chunks USING hnsw (chunk_embedding vector_cosine_ops);
--
-- (HNSW needs no training step, unlike IVFFlat. pgvector 0.8.2 supports it.)
