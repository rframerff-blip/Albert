-- One-time migration (2026-12-09): package tracking on the Purchasing order page.
-- Safe to re-run (ADD COLUMN IF NOT EXISTS).
--
-- Tracking > "Tracking Number and Company" row, under Paid: the shipping tracking number
-- and the carrier (India Post / EMS, DHL, FedEx, UPS, Aramex, PHLPost, LBC, or free text).
-- Both nullable: NULL means not entered yet.
--
--   psql -d albert -f migrate_add_order_package_tracking.sql
BEGIN;

ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS tracking_number  TEXT;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS tracking_company TEXT;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON purchase_orders TO ask_readonly;
    END IF;
END $$;

COMMIT;
