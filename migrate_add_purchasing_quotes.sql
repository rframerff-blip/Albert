-- One-time migration: multi-vendor quotes, vendors, payment and receiving
-- (purchasing_quotes_spec.md section 4). Safe to re-run.
--
--   vendors                 one row per seller: online, pharmacy, street, market, shop
--   vendor_contacts         WhatsApp / email / IndiaMart handles; the phone number is the match key
--   vendor_payment_methods  append-only history of how each vendor wants to be paid
--   purchase_quotes         one row per vendor contacted for an order   (spec: quotes)
--   purchase_receipts       each time goods arrive (or a problem with them) (spec: receipts)
--   purchase_messages       every message in or out, tied to order + vendor (spec: messages)
--   purchase_orders         + source, selected vendor, confirm/paid fields, the full status model
--
-- The spec's "orders" table is purchase_orders here; its quotes/receipts/messages
-- carry the purchase_ prefix so Ask can't mistake them for anything else.
-- Existing orders keep replied_at / reply_note / ordered_at readable; their status
-- is mapped once: Mark ordered -> confirmed, Mark received -> complete, Mark replied
-- -> quotes_in, cancelled -> cancelled. None of them has reply notes to turn into
-- vendor + quote rows, so there is nothing to backfill there.
--
--   psql -d albert -f migrate_add_purchasing_quotes.sql
BEGIN;

-- ------------------------------------------------------------------ vendors
CREATE TABLE IF NOT EXISTS vendors (
    vendor_id      SERIAL PRIMARY KEY,
    name           TEXT NOT NULL,
    vendor_type    TEXT,                 -- online, pharmacy, street, market, shop, other
    source         TEXT,                 -- indiamart, grok, manual
    source_url     TEXT,
    phone          TEXT,                 -- primary phone, E.164; mirrored into vendor_contacts
    phone_alt      TEXT,
    email          TEXT,
    address_line1  TEXT,
    address_line2  TEXT,
    barangay       TEXT,
    city           TEXT,
    province       TEXT,
    postal_code    TEXT,
    country        TEXT,
    landmark       TEXT,                 -- "near Main St and 5th Ave, corner storefront"
    contact_person TEXT,
    hours          TEXT,
    notes          TEXT,
    first_seen_order_id BIGINT REFERENCES purchase_orders(order_id) ON DELETE SET NULL,
    active         BOOLEAN NOT NULL DEFAULT true,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS vendors_name_idx ON vendors (lower(name));

CREATE TABLE IF NOT EXISTS vendor_contacts (
    contact_id   SERIAL PRIMARY KEY,
    vendor_id    INTEGER NOT NULL REFERENCES vendors(vendor_id) ON DELETE CASCADE,
    channel      TEXT NOT NULL,          -- whatsapp, email, indiamart
    value        TEXT NOT NULL,          -- E.164 for whatsapp
    is_primary   BOOLEAN NOT NULL DEFAULT false,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (channel, value)
);

-- Append-only: a changed account is a new row, flagged, never an overwrite.
CREATE TABLE IF NOT EXISTS vendor_payment_methods (
    pm_id        SERIAL PRIMARY KEY,
    vendor_id    INTEGER NOT NULL REFERENCES vendors(vendor_id) ON DELETE CASCADE,
    method       TEXT NOT NULL,          -- bank, gcash, maya, paypal, wise, remitly, cash, other
    account_name TEXT,
    account_no   TEXT,
    bank_name    TEXT,
    branch       TEXT,
    swift        TEXT,
    ifsc         TEXT,
    details_json JSONB,                  -- anything the parser found that doesn't fit
    raw_text     TEXT,                   -- the message as received; NULL when typed by hand
    received_order_id BIGINT REFERENCES purchase_orders(order_id) ON DELETE SET NULL,
    flagged_changed BOOLEAN NOT NULL DEFAULT false,   -- differs from the vendor's previous record
    verified_at  TIMESTAMPTZ,            -- the user confirmed it looked right
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------ quotes
CREATE TABLE IF NOT EXISTS purchase_quotes (
    quote_id     SERIAL PRIMARY KEY,
    order_id     BIGINT NOT NULL REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    vendor_id    INTEGER NOT NULL REFERENCES vendors(vendor_id),
    status       TEXT NOT NULL DEFAULT 'contacted'
                 CHECK (status IN ('contacted', 'quoted', 'declined', 'selected', 'rejected')),
    price        NUMERIC(12,2),
    currency     TEXT,                   -- INR, PHP, USD
    price_php    NUMERIC(12,2),          -- typed at entry time, for comparison
    unit         TEXT,                   -- "box of 100", "kg"
    moq          INTEGER,
    qty_offered  INTEGER,
    shipping_cost NUMERIC(12,2),
    shipping_method TEXT,
    lead_time_days INTEGER,
    notes        TEXT,
    raw_text     TEXT,                   -- pasted WhatsApp reply / Grok text
    parsed_json  JSONB,                  -- what the parser extracted
    needs_review BOOLEAN NOT NULL DEFAULT false,   -- parser-filled, not yet confirmed
    quoted_at    TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (order_id, vendor_id)
);

-- ------------------------------------------------------------------ receipts
CREATE TABLE IF NOT EXISTS purchase_receipts (
    receipt_id   SERIAL PRIMARY KEY,
    order_id     BIGINT NOT NULL REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    received_at  DATE NOT NULL,
    qty_received INTEGER,
    condition    TEXT,                   -- good, damaged, partial, wrong_item
    is_complete  BOOLEAN NOT NULL,
    problem_category TEXT,               -- customs, short, damaged, wrong_item, never_arrived, other
    problem_note TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------------ messages
CREATE TABLE IF NOT EXISTS purchase_messages (
    msg_id       SERIAL PRIMARY KEY,
    order_id     BIGINT REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    vendor_id    INTEGER REFERENCES vendors(vendor_id) ON DELETE SET NULL,
    direction    TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    channel      TEXT NOT NULL,          -- whatsapp, grokslack, email
    body         TEXT NOT NULL,
    sent_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS purchase_messages_order_idx ON purchase_messages (order_id, sent_at);

-- ------------------------------------------------------------------ orders
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'grok';
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS selected_vendor_id INTEGER REFERENCES vendors(vendor_id);
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS confirmed_at  TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS pdf_path      TEXT;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_at       TIMESTAMPTZ;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_method   TEXT;    -- remitly, gcash, wise, ...
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_ref      TEXT;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_amount   NUMERIC(12,2);
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_currency TEXT;
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS paid_php      NUMERIC(12,2);  -- for Spend by vendor
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS notes         TEXT;           -- the user's notes (on the PDF)
ALTER TABLE purchase_orders ADD COLUMN IF NOT EXISTS status_changed_at TIMESTAMPTZ; -- days in current status

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'purchase_orders_source_check') THEN
        ALTER TABLE purchase_orders ADD CONSTRAINT purchase_orders_source_check
            CHECK (source IN ('grok', 'local'));
    END IF;
END $$;

ALTER TABLE purchase_orders DROP CONSTRAINT IF EXISTS purchase_orders_status_check;
-- Map the old statuses before the new check goes on (only rows still on the old set).
UPDATE purchase_orders SET status = CASE
        WHEN cancelled_at IS NOT NULL THEN 'cancelled'
        WHEN received_at  IS NOT NULL THEN 'complete'
        WHEN ordered_at   IS NOT NULL THEN 'confirmed'
        WHEN replied_at   IS NOT NULL THEN 'quotes_in'
        ELSE status END,
    confirmed_at = coalesce(confirmed_at, ordered_at)
 WHERE status IN ('saved', 'sent', 'send_failed');
UPDATE purchase_orders
   SET status_changed_at = greatest(created_at, sent_at, replied_at, ordered_at, received_at, cancelled_at)
 WHERE status_changed_at IS NULL;
ALTER TABLE purchase_orders ADD CONSTRAINT purchase_orders_status_check CHECK (status IN (
    'saved', 'send_failed', 'sent', 'quotes_in', 'vendor_selected', 'awaiting_payment_info',
    'confirmed', 'paid', 'received', 'complete', 'problem', 'cancelled'));

-- Ask (read-only SQL) sees vendors, quotes, receipts and messages; never bank details.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON vendors, vendor_contacts, purchase_quotes, purchase_receipts,
                        purchase_messages TO ask_readonly;
    END IF;
END $$;

COMMIT;
