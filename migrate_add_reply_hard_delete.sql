-- Replies Delete is a permanent DELETE of the marketplace_replies row.
-- Message ids stay in marketplace_reply_discards so a later poll does not
-- file the same reply again. status='deleted' is no longer used.
-- Safe to re-run.
--
--   psql -d albert -f migrate_add_reply_hard_delete.sql
BEGIN;

ALTER TABLE marketplace_replies DROP CONSTRAINT IF EXISTS marketplace_replies_status_check;
ALTER TABLE marketplace_replies ADD CONSTRAINT marketplace_replies_status_check
    CHECK (status IN ('new', 'reviewed', 'promoted', 'dismissed'));

COMMIT;
