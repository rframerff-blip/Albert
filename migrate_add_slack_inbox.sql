-- One-time migration: Grok-on-Slack answers that arrive while you do other things.
--   slack_inbox   one row per question posted to #albert-to-albert; the answer lands
--                 here when Grok replies in that message's thread.
--
-- Albert posts a question and keeps talking instead of waiting. A background poller
-- reads each question's thread; when Grok replies, the row becomes 'answered' and
-- Albert says "Grok answered your question ..." on your next turn (or at the next
-- 15-second check while a session is quiet). "Tell me the answer" reads it.
-- Rows are kept after reading, so "read that again" works.
--
--   psql -d albert -f migrate_add_slack_inbox.sql
BEGIN;

CREATE TABLE IF NOT EXISTS slack_inbox (
    inbox_id      BIGSERIAL PRIMARY KEY,
    question      TEXT NOT NULL,
    channel       TEXT NOT NULL,
    thread_ts     TEXT NOT NULL UNIQUE,         -- the posted message; Grok replies under it
    status        TEXT NOT NULL DEFAULT 'waiting'
                  CHECK (status IN ('waiting', 'answered', 'expired')),
    answer        TEXT,
    asked_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    answered_at   TIMESTAMPTZ,
    announced_at  TIMESTAMPTZ,                  -- "Grok answered ..." has been said
    read_at       TIMESTAMPTZ,                  -- the answer itself has been read out
    last_checked  TIMESTAMPTZ,
    source        TEXT NOT NULL DEFAULT 'albert'
);
CREATE INDEX IF NOT EXISTS slack_inbox_waiting_idx ON slack_inbox (asked_at) WHERE status = 'waiting';
CREATE INDEX IF NOT EXISTS slack_inbox_unread_idx ON slack_inbox (answered_at) WHERE status = 'answered' AND read_at IS NULL;

COMMIT;
