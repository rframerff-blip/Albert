-- Target: psql -d albert -f migrate_add_vendor_processing_reliability.sql
-- Safe to re-run (IF NOT EXISTS / ON CONFLICT).
-- purchase_type currently:
--   1 Clothes (100), 2 [DRUGS] (20), 3 Purchase (30), 4 Reorder (40), all active.
--
-- Side effect to watch: purchase_type also feeds the Purchasing "Order Type"
-- dropdown. New category rows (and existing Clothes / [DRUGS]) will appear
-- there unless the UI later filters order types from vendor categories.
-- Purchase and Reorder should not be used as vendor categories.

BEGIN;

ALTER TABLE vendors
    ADD COLUMN IF NOT EXISTS processing_instructions TEXT,
    ADD COLUMN IF NOT EXISTS reliability TEXT,
    ADD COLUMN IF NOT EXISTS reliability_grade CHAR(1),
    ADD COLUMN IF NOT EXISTS category_id INTEGER REFERENCES purchase_type(type_id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'vendors_reliability_grade_check'
    ) THEN
        ALTER TABLE vendors ADD CONSTRAINT vendors_reliability_grade_check
            CHECK (reliability_grade IS NULL OR reliability_grade IN ('A','B','C','D','F'));
    END IF;
END $$;

-- Add missing vendor categories by name. purchase_type.name is already UNIQUE,
-- so ON CONFLICT (name) DO NOTHING is safe to re-run.
INSERT INTO purchase_type (name, sort_order, active) VALUES
    ('General Merchandise', 50, true),
    ('Computers', 60, true),
    ('AI Hardware', 70, true),
    ('Supplements', 80, true),
    ('Peptides', 90, true)
ON CONFLICT (name) DO NOTHING;

-- Medicine / Rx vendors map to the existing row name '[DRUGS]'.
-- Fashion vendors map to the existing row name 'Clothes'.
-- Do not create a second [DRUGS] or Clothes row.

COMMENT ON COLUMN vendors.processing_instructions IS
    'Login and ordering steps for this vendor (account/guest, payments, PH shipping, bot-block notes).';
COMMENT ON COLUMN vendors.reliability IS
    'Short reliability finding, max about 20 words, with the grade explained.';
COMMENT ON COLUMN vendors.reliability_grade IS
    'Reliability grade A-F from reviewed sources.';
COMMENT ON COLUMN vendors.category_id IS
    'Vendor merchandise category; FK to purchase_type (shared category list).';

COMMIT;
