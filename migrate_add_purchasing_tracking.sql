-- One-time migration: order tracking on the Purchasing screen (safe to re-run).
--   ordered_at    Mark ordered   -- the order was actually placed
--   received_at   Mark received  -- it arrived; the order is finished
--   cancelled_at  Cancel         -- dropped; left out of every open list
--   replied_at    Mark replied   -- a reply came back some other way than the
--   reply_note                     Slack thread (the thread's reply stays in slack_inbox)
-- All nullable: NULL means "not yet". Undo on the screen sets them back to NULL.
-- purchasing_query.py picks these columns up automatically.
--
--   psql -d albert -f migrate_add_purchasing_tracking.sql
BEGIN;

ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS ordered_at   TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS received_at  TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS replied_at   TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS reply_note   TEXT;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON purchase_type, purchase_orders, slack_inbox TO ask_readonly;
    END IF;
END $$;

COMMIT;
