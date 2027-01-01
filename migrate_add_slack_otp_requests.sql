-- DrugMaster asks for the IndiaMART login code in an order's Slack thread; Albert answers once (2026-11-24).
BEGIN;
CREATE TABLE IF NOT EXISTS slack_otp_request (
    msg_ts        TEXT PRIMARY KEY,              -- DrugMaster's message (once per request)
    order_id      BIGINT REFERENCES purchase_orders(order_id) ON DELETE CASCADE,
    channel       TEXT NOT NULL,
    thread_ts     TEXT NOT NULL,
    requested_at  TIMESTAMPTZ NOT NULL,
    answered_at   TIMESTAMPTZ,
    outcome       TEXT                           -- 'code posted' / 'no code' / 'post failed: ...' (never the code)
);
COMMIT;
