-- 2026-11-22: workout day screen (Routine | Exercise | Date | Set | Reps | Weight).
-- The per-set table already exists (migrate_add_workout_sets.sql):
--   workout_logs (log_id PK; patient + routine + workout_date)
--     -> workout_log_entries (entry_id PK; one per exercise, sort_order)
--       -> workout_sets (set_id PK; set_no, reps, weight, weight_unit;
--                        UNIQUE (entry_id, set_no) = date+routine+exercise+set)
-- This adds when a set was last changed (the day screen upserts sets in place
-- instead of delete+insert, so created_at stays the first entry time) and an
-- index for "everything logged on this date".
-- Additive, re-runnable, all-or-nothing. No data is changed or removed.
BEGIN;
ALTER TABLE workout_sets ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS workout_logs_patient_date_idx ON workout_logs (patient_id, workout_date);
COMMIT;
