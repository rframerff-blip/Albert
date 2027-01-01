-- One-time migration: marketplace vendor replies (IndiaMart, WhatsApp, etc.).
-- Safe to re-run (IF NOT EXISTS / ON CONFLICT-style guards).
--
-- When the user searches IndiaMart (Sites to check), lower-level vendors reply in
-- the IndiaMart app and on WhatsApp. This table holds those replies so he can
-- review them and promote good ones onto the Vendor list.
--
--   marketplace_replies  one row per pasted / received marketplace reply
--
--   psql -d albert -f migrate_add_marketplace_replies.sql
BEGIN;

CREATE TABLE IF NOT EXISTS marketplace_replies (
    reply_id       BIGSERIAL PRIMARY KEY,
    order_id       BIGINT REFERENCES purchase_orders(order_id) ON DELETE SET NULL,
    marketplace    TEXT NOT NULL DEFAULT 'indiamart',
    channel        TEXT NOT NULL DEFAULT 'indiamart'
                   CHECK (channel IN ('indiamart', 'whatsapp', 'email', 'other')),
    received_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_text       TEXT NOT NULL,
    subject        TEXT,                     -- title / subject line when known
    vendor_name    TEXT,
    phone          TEXT,
    phone_alt      TEXT,
    email          TEXT,
    source_url     TEXT,
    city           TEXT,
    country        TEXT,
    contact_person TEXT,
    address_line1  TEXT,
    notes          TEXT,
    parsed_json    JSONB,
    needs_review   BOOLEAN NOT NULL DEFAULT true,
    vendor_id      INTEGER REFERENCES vendors(vendor_id) ON DELETE SET NULL,
    promoted_at    TIMESTAMPTZ,
    status         TEXT NOT NULL DEFAULT 'new'
                   CHECK (status IN ('new', 'reviewed', 'promoted', 'dismissed')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS marketplace_replies_received_idx
    ON marketplace_replies (received_at DESC);
CREATE INDEX IF NOT EXISTS marketplace_replies_status_idx
    ON marketplace_replies (status);
CREATE INDEX IF NOT EXISTS marketplace_replies_marketplace_idx
    ON marketplace_replies (marketplace);
CREATE INDEX IF NOT EXISTS marketplace_replies_list_idx
    ON marketplace_replies (marketplace, status, received_at DESC);

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON marketplace_replies TO ask_readonly;
    END IF;
END $$;

COMMIT;
