-- One-time migration (2026-11-24): capture IndiaMart vendor replies from every channel.
-- Safe to re-run.
--
-- marketplace_replies gets the fields the capture fills (WhatsApp number, price, quantity,
-- how many messages, which channels, message ids for de-duplication) and more channels
-- (sms, phone, slack). reply_watch: one row per order whose replies are being watched
-- (Gmail, the order's Slack thread, the phone forwarder) until a vendor is chosen.
--
--   psql -d albert -f migrate_add_reply_capture.sql
BEGIN;

ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS whatsapp TEXT;
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS price_text TEXT;
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS quantity_text TEXT;
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS message_count INTEGER NOT NULL DEFAULT 1;
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS last_received_at TIMESTAMPTZ;
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS channels TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE marketplace_replies ADD COLUMN IF NOT EXISTS external_ids TEXT[] NOT NULL DEFAULT '{}';

ALTER TABLE marketplace_replies DROP CONSTRAINT IF EXISTS marketplace_replies_channel_check;
ALTER TABLE marketplace_replies ADD CONSTRAINT marketplace_replies_channel_check
    CHECK (channel IN ('indiamart', 'whatsapp', 'email', 'sms', 'phone', 'slack', 'other'));

CREATE INDEX IF NOT EXISTS marketplace_replies_order_idx ON marketplace_replies (order_id);
CREATE INDEX IF NOT EXISTS marketplace_replies_external_ids_idx ON marketplace_replies USING gin (external_ids);

CREATE TABLE IF NOT EXISTS reply_watch (
    order_id         BIGINT PRIMARY KEY REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    stopped_at       TIMESTAMPTZ,
    stopped_reason   TEXT,
    slack_last_ts    TEXT,
    gmail_checked_at TIMESTAMPTZ,
    slack_checked_at TIMESTAMPTZ,
    last_found_at    TIMESTAMPTZ
);

-- Orders already out on IndiaMART in the last 30 days and not past vendor choice: watch them now.
INSERT INTO reply_watch (order_id, started_at)
SELECT order_id, coalesce(sent_at, created_at)
  FROM purchase_orders
 WHERE status IN ('sent', 'quotes_in')
   AND sites_to_check ILIKE '%indiamart%'
   AND coalesce(sent_at, created_at) > now() - interval '30 days'
ON CONFLICT (order_id) DO NOTHING;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON reply_watch TO ask_readonly;
    END IF;
END $$;

COMMIT;
