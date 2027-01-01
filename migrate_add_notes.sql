-- One-time migration: notes -- the general-purpose catchall store.
--
--   notes   title + body facts that don't have a shape of their own (Mike's
--           phone number, Lucy's aunt's name, current goals, the next doctor
--           appointment). Edited freely in the GUI; read by Ask two ways:
--             * semantically, via the embedding of title + body (System A
--               style, same model/width as chunks and cached_queries), and
--             * relationally, via note_date (a plain optional DATE the note is
--               *about* -- no fixed meaning; lets Ask filter/order by date).
--
--   Identity: title is UNIQUE (case-insensitive). Two notes about "Mike's
--   phone" are the same note -- edit it, don't duplicate it. That's the dedup
--   key for this store (DESIGN_DECISIONS.md section 9).
--
-- Purely additive. Safe to re-run (IF NOT EXISTS). All-or-nothing transaction.
--   psql -d albert -f migrate_add_notes.sql
BEGIN;

CREATE EXTENSION IF NOT EXISTS vector;   -- already enabled; harmless to repeat

CREATE TABLE IF NOT EXISTS notes (
    note_id     BIGSERIAL PRIMARY KEY,
    title       TEXT NOT NULL,                  -- write it like the question you'll ask later
    body        TEXT NOT NULL DEFAULT '',       -- the fact(s); markdown ok
    note_date   DATE,                           -- optional: the date this note is about (any meaning)
    embedding   vector(384),                    -- all-MiniLM-L6-v2 over title + body
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT notes_title_nonblank CHECK (btrim(title) <> '')
);

-- Dedup key: one note per title, case-insensitive.
CREATE UNIQUE INDEX IF NOT EXISTS notes_title_key ON notes (lower(btrim(title)));

-- Cosine KNN, same ops class as chunks / cached_queries.
CREATE INDEX IF NOT EXISTS notes_embedding_hnsw
    ON notes USING hnsw (embedding vector_cosine_ops);

-- Date filter / ordering ("what's coming up", "what happened in March").
CREATE INDEX IF NOT EXISTS notes_date_idx ON notes (note_date);

-- Read access for Ask (same pattern as labs/drugs/workouts).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON notes TO ask_readonly;
    END IF;
END $$;

COMMIT;
