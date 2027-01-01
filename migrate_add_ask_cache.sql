-- One-time migration for ask.py (the semantic query cache -- see ask_spec.md):
--   * create the cached_queries table (question embeddings + validated SQL
--     templates / frozen answers) with an HNSW index for cosine search
--   * create the ask_readonly role: SELECT-only, used for ALL execution of
--     cached or LLM-generated SQL (spec section 8, non-negotiable)
-- Safe to re-run: guarded with IF NOT EXISTS / catalog checks. Wrapped in a
-- transaction so it is all-or-nothing. Run as the normal owner role:
--   psql -d albert -f migrate_add_ask_cache.sql
--
-- NOTE embedding width: the spec's example DDL says vector(768), but it also
-- says "match existing embed model dims" -- the existing store (chunks,
-- memories) is all-MiniLM-L6-v2 at vector(384), so 384 it is.
BEGIN;

CREATE EXTENSION IF NOT EXISTS vector;   -- already enabled; harmless to repeat

CREATE TABLE IF NOT EXISTS cached_queries (
    id              SERIAL PRIMARY KEY,
    question        TEXT NOT NULL,            -- original question as asked
    embedding       vector(384),              -- all-MiniLM-L6-v2, same as chunks
    entry_type      TEXT NOT NULL CHECK (entry_type IN ('sql', 'answer')),
    sql_template    TEXT,                     -- parameterized SQL (%s placeholders); NULL for 'answer'
    param_spec      JSONB,                    -- [{"name":..., "type":..., "meaning":...}, ...]
    answer_text     TEXT,                     -- frozen answer text; NULL for 'sql'
    summary         TEXT NOT NULL,            -- one-line plain-English description
    source_ai       TEXT,                     -- 'claude' | 'grok' | 'manual'
    schema_version  TEXT,                     -- hash of relevant schema at creation ('sql' only)
    sensitive       BOOLEAN NOT NULL DEFAULT FALSE,  -- time-sensitive answer: UI defaults to re-ask (spec section 7)
    created_at      TIMESTAMPTZ DEFAULT now(),
    last_used_at    TIMESTAMPTZ,
    use_count       INTEGER DEFAULT 0
);

-- Cosine KNN over cached questions; same ops class as the chunks index so
-- retrieval behaves identically across the two stores.
CREATE INDEX IF NOT EXISTS cached_queries_embedding_hnsw
    ON cached_queries USING hnsw (embedding vector_cosine_ops);

-- SELECT-only role for executing cached / LLM-generated SQL. Local pg_hba is
-- `trust`, so a password would never be checked; the safety comes from the
-- grants below (no INSERT/UPDATE/DELETE/DDL anywhere). Inserts into
-- cached_queries itself go through the normal application role, never this one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        CREATE ROLE ask_readonly LOGIN;
    END IF;
END $$;

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO ask_readonly', current_database());
END $$;
GRANT USAGE ON SCHEMA public TO ask_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ask_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ask_readonly;

COMMIT;
