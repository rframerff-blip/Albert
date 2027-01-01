-- IndiaMART login one-time codes (2026-11-24). Short-lived: reply_capture deletes rows older than
-- 10 minutes whenever it stores or reads one. Never filed as vendor replies.
BEGIN;
CREATE TABLE IF NOT EXISTS indiamart_otp (
    otp_id       SERIAL PRIMARY KEY,
    code         TEXT NOT NULL,
    source       TEXT NOT NULL,              -- whatsapp, sms, indiamart (app), email
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    fetched_at   TIMESTAMPTZ,                -- last time something read it
    external_id  TEXT UNIQUE                 -- dedupe (gmail id / forwarded hash)
);
CREATE INDEX IF NOT EXISTS indiamart_otp_received_idx ON indiamart_otp (received_at DESC);
COMMIT;
