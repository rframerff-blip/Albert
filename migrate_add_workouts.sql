-- One-time migration: workout database (exercises, routines, workout logs).
--   exercises              masterlist of exercise facts (name UNIQUE)
--   routines               named plans with optional start/end dates
--   routine_exercises      exercises in a routine (order + link to masterlist)
--   workout_logs           one logged session (patient + routine + date)
--   workout_log_entries    per-exercise actuals for a logged session
-- Purely additive. Safe to re-run (IF NOT EXISTS). All-or-nothing transaction.
BEGIN;

CREATE TABLE IF NOT EXISTS exercises (
    exercise_id       BIGSERIAL PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,
    suggested_reps    TEXT,
    suggested_sets    TEXT,
    suggested_weight  TEXT,
    notes             TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS routines (
    routine_id   BIGSERIAL PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    start_date   DATE,
    end_date     DATE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (end_date IS NULL OR start_date IS NULL OR end_date >= start_date)
);

CREATE TABLE IF NOT EXISTS routine_exercises (
    routine_exercise_id BIGSERIAL PRIMARY KEY,
    routine_id          BIGINT NOT NULL REFERENCES routines(routine_id) ON DELETE CASCADE,
    exercise_id         BIGINT NOT NULL REFERENCES exercises(exercise_id),
    sort_order          INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT routine_exercises_dedup UNIQUE (routine_id, exercise_id)
);

CREATE TABLE IF NOT EXISTS workout_logs (
    log_id        BIGSERIAL PRIMARY KEY,
    patient_id    BIGINT NOT NULL REFERENCES patients(patient_id),
    routine_id    BIGINT NOT NULL REFERENCES routines(routine_id),
    workout_date  DATE NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workout_log_entries (
    entry_id          BIGSERIAL PRIMARY KEY,
    log_id            BIGINT NOT NULL REFERENCES workout_logs(log_id) ON DELETE CASCADE,
    exercise_id       BIGINT NOT NULL REFERENCES exercises(exercise_id),
    suggested_reps    TEXT,
    suggested_sets    TEXT,
    suggested_weight  TEXT,
    actual_reps       TEXT,
    actual_sets       TEXT,
    actual_weight     TEXT,
    notes             TEXT,
    sort_order        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS routine_exercises_routine_idx ON routine_exercises (routine_id);
CREATE INDEX IF NOT EXISTS workout_logs_patient_idx ON workout_logs (patient_id);
CREATE INDEX IF NOT EXISTS workout_logs_date_idx ON workout_logs (workout_date DESC);
CREATE INDEX IF NOT EXISTS workout_log_entries_log_idx ON workout_log_entries (log_id);

-- Read access for Ask (same pattern as labs/drugs).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON exercises, routines, routine_exercises,
                        workout_logs, workout_log_entries TO ask_readonly;
    END IF;
END $$;

COMMIT;
