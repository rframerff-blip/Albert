-- Vendor name filter for marketplace replies, plus soft-delete that cannot be recaptured.
-- Safe to re-run.
--
-- A stored reply's vendor_name must have at least one letter and must not be an
-- email address or a phone number. Failing replies are discarded, not stored.
-- Delete on the Replies screen sets status = 'deleted' and records the message
-- ids in marketplace_reply_discards so the next Gmail / Slack / phone poll does
-- not file the same message again. The purchase order is not touched.
--
--   psql -d albert -f migrate_add_reply_vendor_filter.sql
BEGIN;

ALTER TABLE marketplace_replies DROP CONSTRAINT IF EXISTS marketplace_replies_status_check;
ALTER TABLE marketplace_replies ADD CONSTRAINT marketplace_replies_status_check
    CHECK (status IN ('new', 'reviewed', 'promoted', 'dismissed', 'deleted'));

CREATE TABLE IF NOT EXISTS marketplace_reply_discards (
    external_id   TEXT PRIMARY KEY,
    reason        TEXT,
    vendor_value  TEXT,
    discarded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
