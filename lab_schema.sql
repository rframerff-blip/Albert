-- rkf/claude 06/12/26 - Lab results schema
--
-- DESIGN
--   Two tables in the SAME hippocampus database (albert), separated by
--   shape -- same principle as keeping labs / workouts / meds apart:
--
--     lab_reports   one row per photographed report (the document)
--     lab_results   one row per individual test inside a report
--
--   A report carries the metadata that is shared by every test on the page
--   (facility, date, image, ordering physician) plus an optional narrative
--   (for imaging: the X-ray / ultrasound / ECG impression). The discrete
--   numeric/categorical tests hang off it in lab_results. This avoids
--   repeating facility/date/image on every single test row, and lets a
--   trend query join the two cleanly:
--
--     SELECT rep.test_date, r.value_num
--     FROM   lab_results r
--     JOIN   lab_reports rep ON r.report_id = rep.id
--     WHERE  r.test_name = 'LDL'
--     ORDER  BY rep.test_date;
--
-- VALUE STORAGE (the key decision your data forced)
--   value_text is the source of truth -- it holds EVERYTHING faithfully:
--   plain numbers ("105.5"), qualifier results ("<25.0", "<15.0"),
--   categorical ("2+", "trace", "many", "rare", "negative", "positive"),
--   and short ranges ("5-10", "15-20").
--   value_num is an OPTIONAL parsed number for charting; it is NULL whenever
--   the value isn't a single number (categorical, range, narrative).
--
-- SAFETY
--   This is a tracking + recall store, not a diagnostic tool. Flags (H/L) are
--   transcribed exactly as printed on the report. No interpretation lives here.

CREATE EXTENSION IF NOT EXISTS vector;   -- already enabled; harmless to repeat

-- ------------------------------------------------------------------- patients
-- Makes the store multi-patient. Keyed by a SURROGATE patient_id, never by
-- name/age/birthdate: age is not immutable (it changes every birthday), so putting
-- it in a key would silently orphan every lab_report the day the patient ages up.
-- Age is therefore DERIVED from birthdate for display and never stored. Name +
-- birthdate is a uniqueness rule (no accidental duplicate person), not the key.
CREATE TABLE IF NOT EXISTS patients (
    patient_id  BIGSERIAL PRIMARY KEY,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    birthdate   DATE,                             -- age is computed from this, not stored
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT patients_identity UNIQUE (last_name, first_name, birthdate)
);

-- ---------------------------------------------------------------- lab_reports
CREATE TABLE IF NOT EXISTS lab_reports (
    id                  BIGSERIAL PRIMARY KEY,
    patient_id          BIGINT NOT NULL           -- whose report this is
                        REFERENCES patients(patient_id),
    facility            TEXT NOT NULL,            -- "Sample Medical Clinic"
    panel_category      TEXT NOT NULL,            -- chemistry|hematology|lipid|
                                                  --   urinalysis|imaging|serology|
                                                  --   hormone|electrolytes
    test_date           DATE,                     -- draw/procedure date (the
                                                  --   clinically meaningful one)
    report_date         DATE,                     -- when released (optional)
    sample_id           TEXT,                     -- lab's sample/accession id
    ordering_physician  TEXT,
    narrative           TEXT,                     -- imaging impression / ECG read;
                                                  --   NULL for pure numeric panels
    source_image        TEXT,                     -- renamed photo filename (link)
    summary             TEXT,                     -- one-line human summary
    summary_embedding   vector(384),              -- filled later for semantic
                                                  --   recall; NULL for now
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Dedup: re-loading the same report (same patient+facility+category+date+sample)
    -- is a no-op. patient_id is part of the key so two patients can share a lab's
    -- accession numbering without colliding. sample_id may be '' so coalesce into the key.
    CONSTRAINT lab_reports_dedup
        UNIQUE (patient_id, facility, panel_category, test_date, sample_id)
);

-- ---------------------------------------------------------------- lab_results
CREATE TABLE IF NOT EXISTS lab_results (
    id          BIGSERIAL PRIMARY KEY,
    report_id   BIGINT NOT NULL
                REFERENCES lab_reports(id) ON DELETE CASCADE,
    test_name   TEXT NOT NULL,                    -- "LDL", "Hemoglobin", "Blood"
    value_text  TEXT NOT NULL,                    -- source of truth (see header)
    value_num   NUMERIC,                          -- parsed number, or NULL
    unit        TEXT,                             -- "mg/dL", "/uL", "" ...
    ref_range   TEXT,                             -- "<130", "60-99", ">35" ...
    flag        TEXT,                             -- 'H' | 'L' | NULL (as printed)
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------- indexes
-- Fast "this test over time" trend queries:
CREATE INDEX IF NOT EXISTS lab_results_test_name_idx ON lab_results (test_name);
CREATE INDEX IF NOT EXISTS lab_results_report_id_idx ON lab_results (report_id);
CREATE INDEX IF NOT EXISTS lab_reports_date_idx       ON lab_reports (test_date);
CREATE INDEX IF NOT EXISTS lab_reports_category_idx   ON lab_reports (panel_category);

-- Handy view: every test flattened with its report + patient metadata, ready to chart.
-- Patient columns let a trend query filter by person (age is derived in app code).
CREATE OR REPLACE VIEW lab_results_flat AS
SELECT rep.patient_id,
       p.first_name,
       p.last_name,
       p.birthdate,
       rep.test_date,
       rep.facility,
       rep.panel_category,
       r.test_name,
       r.value_text,
       r.value_num,
       r.unit,
       r.ref_range,
       r.flag,
       rep.source_image
FROM   lab_results r
JOIN   lab_reports rep ON r.report_id = rep.id
JOIN   patients    p   ON p.patient_id = rep.patient_id;

-- ===================================================================== DRUGS
-- A third "shape" in the same database, keeping the same discipline as labs:
-- a masterlist of drug *facts* (drugs), the patient's *courses* of a drug over
-- time (drug_courses), and dated *events* within a course (drug_log).
--
-- WHY THREE TABLES (not one "tracking" row)
--   drugs        one row per drug -- what it is, how it's normally dosed. Facts
--                that don't change per patient, written once, referenced many.
--   drug_courses one row per "this patient took this drug starting on <date>".
--                Carries intent (bounded cycle vs continual) and the actual
--                start/stop. Links to a patient AND a drug by surrogate id.
--   drug_log     many rows per course -- refills, dose changes, observations.
--                Splitting this out of the course means the course stays one
--                stable row while the diary of what happened grows underneath it.
--
-- WHY drug_id / patient_id (surrogate keys), not names
--   Same lesson as patients: reference the immutable id, never the printed name.
--   Fix a typo in the masterlist ("Tylenol" -> "Paracetamol (Tylenol)") and every
--   course keeps pointing at the same drug. The FK is also exactly what makes a
--   "only drugs on the masterlist" pulldown safe -- the DB refuses a bad id.

-- ---------------------------------------------------------------------- drugs
CREATE TABLE IF NOT EXISTS drugs (
    drug_id             BIGSERIAL PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,   -- canonical drug name (one row per drug)
    classification      TEXT,                   -- Prescription | Non-Prescription | Steroid | Peptide | Vitamin/Mineral
    description         TEXT,                   -- what it is / what it's for
    recommended_dosages TEXT,                   -- free text ("500 mg 2x/day", ranges)
    comments            TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (classification IS NULL OR classification IN (
        'Prescription', 'Non-Prescription', 'Steroid', 'Peptide', 'Vitamin/Mineral'))
);

-- -------------------------------------------------------------- drug_courses
-- One course = one patient's run of one drug. cycle_flag is INTENT
--   'Y' = a bounded cycle (planned start + eventual stop)
--   'C' = continual / open-ended use
-- end_date is REALITY: NULL = still ongoing, a date = the day it actually stopped.
-- This is deliberately more flexible than "end only when Y": a continual drug can
-- still be stopped later (fill end_date then), which a Y/C flag alone can't record.
CREATE TABLE IF NOT EXISTS drug_courses (
    course_id   BIGSERIAL PRIMARY KEY,
    patient_id  BIGINT NOT NULL                 -- limited to real patients (the pulldown)
                REFERENCES patients(patient_id),
    drug_id     BIGINT NOT NULL                 -- limited to masterlist drugs (the pulldown)
                REFERENCES drugs(drug_id),
    start_date  DATE NOT NULL,                  -- your "date": when this course began
    dosage      TEXT,                           -- dose for this course (free text)
    comment     TEXT,
    cycle_flag  CHAR(1) NOT NULL DEFAULT 'C'    -- 'Y' bounded cycle | 'C' continual
                CHECK (cycle_flag IN ('Y', 'C')),
    end_date    DATE,                           -- NULL = ongoing; else day it stopped
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    CHECK (end_date IS NULL OR end_date >= start_date),   -- can't stop before it starts
    -- Same course entered twice (same patient+drug+start) is a mistake, not two courses.
    CONSTRAINT drug_courses_dedup UNIQUE (patient_id, drug_id, start_date)
);

-- ------------------------------------------------------------------ drug_log
-- Dated diary under a course: refills, dose changes, side effects, notes.
-- Deleting a course takes its log with it (CASCADE) -- same as lab_results.
CREATE TABLE IF NOT EXISTS drug_log (
    log_id      BIGSERIAL PRIMARY KEY,
    course_id   BIGINT NOT NULL
                REFERENCES drug_courses(course_id) ON DELETE CASCADE,
    entry_date  DATE NOT NULL,
    dosage      TEXT,                           -- optional: dose at this event, if changed
    note        TEXT,                           -- what happened (refill, reaction, ...)
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------- drug indexes
CREATE INDEX IF NOT EXISTS drug_courses_patient_idx ON drug_courses (patient_id);
CREATE INDEX IF NOT EXISTS drug_courses_drug_idx    ON drug_courses (drug_id);
CREATE INDEX IF NOT EXISTS drug_courses_active_idx  ON drug_courses (end_date);
CREATE INDEX IF NOT EXISTS drug_log_course_idx      ON drug_log (course_id);

-- Convenience view for the screens to come: each course flattened with patient +
-- drug names and a derived `active` flag ("still being taken as of today").
CREATE OR REPLACE VIEW patient_medications AS
SELECT c.course_id,
       c.patient_id,
       p.first_name,
       p.last_name,
       c.drug_id,
       d.name        AS drug_name,
       c.start_date,
       c.dosage,
       c.cycle_flag,
       c.end_date,
       (c.end_date IS NULL OR c.end_date >= CURRENT_DATE) AS active,
       c.comment
FROM   drug_courses c
JOIN   patients p ON p.patient_id = c.patient_id
JOIN   drugs    d ON d.drug_id    = c.drug_id;
