-- Slim marketplace_reply_discards to the message id plus the fields the
-- nightly validity check needs (source, order_id, discarded_at).
-- Vendor text and the discard reason are dropped so unwanted messages
-- do not keep extra storage. Safe to re-run.
--
--   psql -d albert -f migrate_add_reply_discard_cleanup.sql
BEGIN;

ALTER TABLE marketplace_reply_discards ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE marketplace_reply_discards ADD COLUMN IF NOT EXISTS order_id BIGINT
    REFERENCES purchase_orders(order_id) ON DELETE SET NULL;

UPDATE marketplace_reply_discards SET source = CASE
    WHEN external_id LIKE 'gmail:%' OR external_id LIKE 'gmail-uid:%' THEN 'gmail'
    WHEN external_id LIKE 'slack:%' THEN 'slack'
    WHEN external_id LIKE 'fwd:%' THEN 'phone'
    ELSE 'other'
END
WHERE source IS NULL OR source = '';

ALTER TABLE marketplace_reply_discards DROP COLUMN IF EXISTS vendor_value;
ALTER TABLE marketplace_reply_discards DROP COLUMN IF EXISTS reason;

CREATE INDEX IF NOT EXISTS marketplace_reply_discards_order_idx
    ON marketplace_reply_discards (order_id);
CREATE INDEX IF NOT EXISTS marketplace_reply_discards_source_idx
    ON marketplace_reply_discards (source);

COMMIT;
