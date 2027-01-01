-- One-time migration: purchasing orders for DrugMaster (drugparms.md section 1).
--   purchase_type    the choices for the Order Type dropdown (its own table, editable)
--   purchase_orders  one row per order entered on the Purchasing screen
--
-- Send saves the row, then posts it to #albert-to-albert as a message that leads
-- with "Order Type:", followed by the [drugmaster] block DrugMaster expects.
--
--   psql -d albert -f migrate_add_purchasing.sql
BEGIN;

CREATE TABLE IF NOT EXISTS purchase_type (
    type_id     SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Starting choices; add, rename, or retire them on the Purchasing screen.
INSERT INTO purchase_type (name, sort_order) VALUES
    ('Quote request', 10),
    ('Price check', 20),
    ('Purchase', 30),
    ('Reorder', 40)
ON CONFLICT (name) DO NOTHING;

CREATE TABLE IF NOT EXISTS purchase_orders (
    order_id            BIGSERIAL PRIMARY KEY,
    order_type_id       INTEGER NOT NULL REFERENCES purchase_type(type_id),
    -- drugparms.md section 1: per-order details
    item_name           TEXT NOT NULL,           -- generic, plus brand if it matters
    strength_size       TEXT NOT NULL,           -- strength or size per unit
    form                TEXT NOT NULL,           -- powder, tablet, capsule, liquid
    quantity            TEXT NOT NULL,           -- "2 bags", "3 boxes of 100"
    sites_to_check      TEXT,                    -- usually; e.g. IndiaMart
    search_other_sites  BOOLEAN NOT NULL DEFAULT false,
    seller_preference   TEXT,                    -- brand or seller to prefer or avoid
    budget              TEXT,                    -- "Under PHP 1,500 total"
    deadline            TEXT,                    -- "Need within 7 days"
    delivery_address    TEXT,                    -- only when not the default
    prescription_needed BOOLEAN NOT NULL DEFAULT false,
    prescription_note   TEXT,                    -- where the Rx file is
    -- bookkeeping
    status              TEXT NOT NULL DEFAULT 'saved'
                        CHECK (status IN ('saved', 'sent', 'send_failed')),
    slack_ts            TEXT,                    -- the posted message (its thread holds the reply)
    send_error          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at             TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS purchase_orders_created_idx ON purchase_orders (created_at DESC);

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON purchase_type, purchase_orders TO ask_readonly;
    END IF;
END $$;

COMMIT;
