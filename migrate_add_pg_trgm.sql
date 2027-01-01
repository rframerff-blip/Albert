-- One-time migration: pg_trgm -- trigram matching for fuzzy / substring text search.
--
-- WHY
--   Two kinds of query already run against these columns:
--     * substring:  test_name ILIKE '%creatinine%', name ILIKE '%ibuprofen%',
--                   facility ILIKE '%walmart%', notes title/body ILIKE '%todo%'
--       (Ask templates, trend.py, lab_plot.py, blueprints/labs.py, note_store.py)
--     * fuzzy:      "Robbie" should find the note titled "Robby's phone number";
--                   spoken/misheard names and analytes (voice_spec.md) drift in spelling.
--   A GIN index with gin_trgm_ops serves BOTH: it accelerates ILIKE '%...%' and
--   enables similarity(a, b) / the % operator for typo-tolerant matching.
--
-- WHERE (only columns that are actually matched loosely)
--   notes.title, notes.body      the catchall; fuzzy lookup is the whole point
--   drugs.name                   Ask: name ILIKE '%...%'
--   lab_results.test_name        Ask / trend / lab_plot: test_name ILIKE '%...%'
--   lab_reports.facility         labs screen: facility ILIKE '%...%'
--   exercises.name               masterlist lookups
--   memories.title               conversation titles (6.9k rows; cheap, handy)
--   NOT patients (a handful of rows), NOT cached_queries.question (pgvector does that).
--
-- Purely additive. Safe to re-run (IF NOT EXISTS). All-or-nothing transaction.
--   psql -d albert -f migrate_add_pg_trgm.sql
BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- notes: fuzzy + substring on title and body
CREATE INDEX IF NOT EXISTS notes_title_trgm
    ON notes USING gin (title gin_trgm_ops);
CREATE INDEX IF NOT EXISTS notes_body_trgm
    ON notes USING gin (body gin_trgm_ops);

-- drugs masterlist
CREATE INDEX IF NOT EXISTS drugs_name_trgm
    ON drugs USING gin (name gin_trgm_ops);

-- labs
CREATE INDEX IF NOT EXISTS lab_results_test_name_trgm
    ON lab_results USING gin (test_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS lab_reports_facility_trgm
    ON lab_reports USING gin (facility gin_trgm_ops);

-- workouts
CREATE INDEX IF NOT EXISTS exercises_name_trgm
    ON exercises USING gin (name gin_trgm_ops);

-- conversations (System A) -- title lookups
CREATE INDEX IF NOT EXISTS memories_title_trgm
    ON memories USING gin (title gin_trgm_ops);

COMMIT;
