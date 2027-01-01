-- One-time migration: personal expense receipts (System B, receipts ≈ lab reports).
--
--   receipts   merchant + date + total + currency + category + notes.
--              Identity for dedup: merchant + date + total + currency (same
--              purchase twice is rare; OCR re-imports of the same file should
--              collide here). source_image links back to the archived original
--              in receipts_saved/.
--
-- Folder lifecycle (cwd-relative, like Lab_Reports_*):
--   receipts_in/     -- drop photos/PDFs here; Import Receipts reads this
--   receipts_saved/  -- originals move here on Save
--
-- Corrections log: receipt_corrections.jsonl (parallel to labs' corrections.jsonl).
--
-- Purely additive. Safe to re-run (IF NOT EXISTS). All-or-nothing transaction.
--   psql -d albert -f migrate_add_receipts.sql
BEGIN;

CREATE TABLE IF NOT EXISTS receipts (
    id                  BIGSERIAL PRIMARY KEY,
    merchant_name       TEXT NOT NULL,
    transaction_date    DATE,
    total_amount        NUMERIC(12, 2),
    currency            TEXT NOT NULL DEFAULT 'USD',
    category            TEXT,
    notes               TEXT NOT NULL DEFAULT '',
    source_image        TEXT,
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT receipts_merchant_nonblank CHECK (btrim(merchant_name) <> ''),
    CONSTRAINT receipts_dedup
        UNIQUE (merchant_name, transaction_date, total_amount, currency)
);

CREATE INDEX IF NOT EXISTS receipts_merchant_idx
    ON receipts (lower(btrim(merchant_name)));

CREATE INDEX IF NOT EXISTS receipts_date_idx
    ON receipts (transaction_date);

CREATE INDEX IF NOT EXISTS receipts_category_idx
    ON receipts (lower(btrim(category)));

CREATE INDEX IF NOT EXISTS receipts_total_idx
    ON receipts (total_amount);

-- Read access for Ask (same pattern as labs/drugs/workouts/notes).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON receipts TO ask_readonly;
        GRANT USAGE, SELECT ON SEQUENCE receipts_id_seq TO ask_readonly;
    END IF;
END $$;

COMMIT;
