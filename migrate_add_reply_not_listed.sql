-- Not Listed box on Vendor Replies: a reply can be entered by hand as coming
-- from the Internet or another source (not Grok / DrugMaster, not Local).
-- entry_source is NULL for captured or pasted replies. Safe to re-run.
--
--   psql -d albert -f migrate_add_reply_not_listed.sql
BEGIN;

ALTER TABLE marketplace_replies
    ADD COLUMN IF NOT EXISTS entry_source TEXT;

ALTER TABLE marketplace_replies
    ADD COLUMN IF NOT EXISTS entry_source_detail TEXT;

-- Drop and re-add so a re-run stays in sync if the allowed values change.
ALTER TABLE marketplace_replies
    DROP CONSTRAINT IF EXISTS marketplace_replies_entry_source_check;

ALTER TABLE marketplace_replies
    ADD CONSTRAINT marketplace_replies_entry_source_check
    CHECK (entry_source IS NULL OR entry_source IN ('internet', 'other'));

CREATE INDEX IF NOT EXISTS marketplace_replies_entry_source_idx
    ON marketplace_replies (entry_source)
    WHERE entry_source IS NOT NULL;

COMMIT;
