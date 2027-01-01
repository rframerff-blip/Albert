-- One-time migration: per-set workout logging.
--   workout_sets   one row per set (weight, reps) under a workout_log_entries row.
--
-- Why: workout_log_entries kept "3 sets x 10 @ 70" as three text fields, one line per
-- exercise. Albert logs sets one at a time as they happen ("new set, 120 pounds, 8
-- reps"), and the screen now does the same. The old actual_* columns stay and are
-- kept up to date as a summary (count / reps list / weight list) so older views and
-- queries keep working.
--
-- Backfill: an entry whose actual_sets is a whole number and whose actual_reps and
-- actual_weight are single numbers becomes N identical sets. Anything else is left
-- alone (the text summary is still there).
-- Additive, re-runnable, all-or-nothing.
BEGIN;

CREATE TABLE IF NOT EXISTS workout_sets (
    set_id       BIGSERIAL PRIMARY KEY,
    entry_id     BIGINT NOT NULL REFERENCES workout_log_entries(entry_id) ON DELETE CASCADE,
    set_no       INTEGER NOT NULL,
    weight       NUMERIC(7,2),                     -- NULL = bodyweight / not applicable
    weight_unit  TEXT NOT NULL DEFAULT 'lb',       -- 'lb' | 'kg'
    reps         INTEGER,
    notes        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT workout_sets_one_number UNIQUE (entry_id, set_no),
    CHECK (weight IS NULL OR weight >= 0),
    CHECK (reps IS NULL OR reps >= 0)
);

CREATE INDEX IF NOT EXISTS workout_sets_entry_idx ON workout_sets (entry_id);

INSERT INTO workout_sets (entry_id, set_no, weight, reps)
SELECT e.entry_id, g.n,
       NULLIF(btrim(e.actual_weight), '')::numeric,
       btrim(e.actual_reps)::integer
  FROM workout_log_entries e
  CROSS JOIN LATERAL generate_series(1, btrim(e.actual_sets)::integer) AS g(n)
 WHERE e.actual_sets ~ '^\s*\d{1,2}\s*$'
   AND e.actual_reps ~ '^\s*\d{1,3}\s*$'
   AND (e.actual_weight IS NULL OR e.actual_weight ~ '^\s*\d{1,4}(\.\d{1,2})?\s*$')
   AND NOT EXISTS (SELECT 1 FROM workout_sets s WHERE s.entry_id = e.entry_id);

-- Pre-joined view for Ask (the workout counterpart of lab_results_flat): one
-- row per set with every name resolved. Ask writes trend questions against it.
CREATE OR REPLACE VIEW workout_sets_flat AS
SELECT s.set_id, w.log_id, w.workout_date, w.patient_id,
       p.first_name, p.last_name,
       r.name AS routine_name, x.name AS exercise_name,
       s.set_no, s.weight, s.weight_unit, s.reps, s.notes AS set_notes,
       e.notes AS exercise_notes,
       e.suggested_sets, e.suggested_reps, e.suggested_weight
  FROM workout_sets s
  JOIN workout_log_entries e ON e.entry_id = s.entry_id
  JOIN workout_logs w        ON w.log_id = e.log_id
  JOIN exercises x           ON x.exercise_id = e.exercise_id
  JOIN routines r            ON r.routine_id = w.routine_id
  JOIN patients p            ON p.patient_id = w.patient_id;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON workout_sets, workout_sets_flat TO ask_readonly;
    END IF;
END $$;

COMMIT;
