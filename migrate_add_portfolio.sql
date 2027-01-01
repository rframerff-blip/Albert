-- One-time migration: Robinhood portfolio snapshots.
--   portfolio_snapshots  one row per refresh: total equity, cash, day change
--   portfolio_positions  one row per holding per refresh: symbol, quantity, price, equity
--   portfolio_latest     view: the positions from the most recent refresh
--
-- Why a table and not a live call: Albert and the Ask screen answer from the
-- database. portfolio_store.refresh() pulls from Robinhood (robin_stocks) and
-- writes a snapshot; questions read the snapshot (refreshing first if it is
-- stale). That gives verified, SQL-able answers, history for "how has my
-- portfolio done this month", and no broker call inside a read-only query.
--
--   psql -d albert -f migrate_add_portfolio.sql
BEGIN;

CREATE TABLE IF NOT EXISTS portfolio_snapshots (
    snapshot_id     BIGSERIAL PRIMARY KEY,
    as_of           TIMESTAMPTZ NOT NULL DEFAULT now(),
    equity          NUMERIC(14,2),          -- total account value (positions + cash)
    market_value    NUMERIC(14,2),          -- positions only
    cash            NUMERIC(14,2),
    day_change      NUMERIC(14,2),          -- equity - previous close equity
    day_change_pct  NUMERIC(8,3),
    positions       INTEGER,
    source          TEXT NOT NULL DEFAULT 'robinhood'
);
CREATE INDEX IF NOT EXISTS portfolio_snapshots_as_of_idx ON portfolio_snapshots (as_of DESC);

CREATE TABLE IF NOT EXISTS portfolio_positions (
    position_id     BIGSERIAL PRIMARY KEY,
    snapshot_id     BIGINT NOT NULL REFERENCES portfolio_snapshots(snapshot_id) ON DELETE CASCADE,
    as_of           TIMESTAMPTZ NOT NULL,
    symbol          TEXT NOT NULL,
    name            TEXT,
    asset_type      TEXT,                   -- stock, etf, adr, crypto ...
    quantity        NUMERIC(18,6),
    avg_cost        NUMERIC(14,4),          -- average buy price per share
    price           NUMERIC(14,4),
    equity          NUMERIC(14,2),          -- quantity * price
    day_change_pct  NUMERIC(8,3),           -- today's move, percent
    total_return    NUMERIC(14,2),          -- equity - cost basis
    total_return_pct NUMERIC(8,3),
    weight_pct      NUMERIC(6,2)            -- share of the portfolio
);
CREATE INDEX IF NOT EXISTS portfolio_positions_snapshot_idx ON portfolio_positions (snapshot_id);
CREATE INDEX IF NOT EXISTS portfolio_positions_symbol_idx ON portfolio_positions (symbol, as_of DESC);

CREATE OR REPLACE VIEW portfolio_latest AS
SELECT p.*
  FROM portfolio_positions p
 WHERE p.snapshot_id = (SELECT snapshot_id FROM portfolio_snapshots ORDER BY as_of DESC LIMIT 1)
 ORDER BY p.equity DESC NULLS LAST;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ask_readonly') THEN
        GRANT SELECT ON portfolio_snapshots, portfolio_positions, portfolio_latest TO ask_readonly;
    END IF;
END $$;

COMMIT;
