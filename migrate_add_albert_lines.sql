-- Albert's short small-talk lines, so he does not settle on one reply
-- (personality_spec.md §5). Data readbacks are not stored here.
CREATE TABLE IF NOT EXISTS albert_lines (
    id          serial PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    user_text   text NOT NULL,
    reply       text NOT NULL
);
CREATE INDEX IF NOT EXISTS albert_lines_created_idx ON albert_lines (created_at DESC);

-- When Albert last spoke, for "minutes since last conversation".
-- One row. A new day reports no gap.
CREATE TABLE IF NOT EXISTS albert_last (
    singleton   int PRIMARY KEY DEFAULT 1,
    at          timestamptz NOT NULL,
    CONSTRAINT albert_last_one CHECK (singleton = 1)
);
