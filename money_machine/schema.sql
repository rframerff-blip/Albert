-- Money Machine schema. market_sources_spec.md §6 plus money_machine_ui_spec.md §6.
-- Paper only: no broker credentials, no orders. Predictions lock before the open
-- and cannot be edited or deleted. Applied by: python -m money_machine.ensure

CREATE SCHEMA IF NOT EXISTS mm;

-- ------------------------------------------------------------------ instruments
CREATE TABLE IF NOT EXISTS mm.instruments (
  symbol      text PRIMARY KEY,
  name        text NOT NULL,
  kind        text NOT NULL CHECK (kind IN ('stock','fund','etf')),
  category    text NOT NULL,
  sector_etf  text REFERENCES mm.instruments(symbol),   -- NULL = SPY-only
  cik         text,                                      -- 10-digit, zero-padded; NULL for non-SEC filers
  illiquid    boolean NOT NULL DEFAULT false,
  active      boolean NOT NULL DEFAULT true,
  notes       text
);

CREATE TABLE IF NOT EXISTS mm.prices_daily (
  symbol   text NOT NULL REFERENCES mm.instruments(symbol),
  session  date NOT NULL,
  open     numeric(14,4) NOT NULL,
  high     numeric(14,4) NOT NULL,
  low      numeric(14,4) NOT NULL,
  close    numeric(14,4) NOT NULL,
  volume   bigint,
  source   text NOT NULL,
  PRIMARY KEY (symbol, session)
);

-- Every fetched document, kept for audit and re-extraction.
CREATE TABLE IF NOT EXISTS mm.raw_docs (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  source        text NOT NULL,
  source_id     text NOT NULL,
  published_at  timestamptz,
  fetched_at    timestamptz NOT NULL DEFAULT now(),
  payload       jsonb NOT NULL,
  UNIQUE (source, source_id)
);

-- Structured facts pulled from raw_docs (by rule or by Qwen).
CREATE TABLE IF NOT EXISTS mm.events (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  raw_doc_id    bigint REFERENCES mm.raw_docs(id),
  symbol        text REFERENCES mm.instruments(symbol),
  sector        text,
  event_type    text NOT NULL,
  public_at     timestamptz NOT NULL,
  direction     smallint CHECK (direction IN (-1,0,1)),
  magnitude     numeric,
  confidence    numeric CHECK (confidence BETWEEN 0 AND 1),
  extracted_by  text NOT NULL,
  detail        jsonb
);

-- Point-in-time fundamentals for quality_value. Not a prediction.
CREATE TABLE IF NOT EXISTS mm.fundamentals (
  symbol          text NOT NULL REFERENCES mm.instruments(symbol),
  as_of           date NOT NULL,
  earnings_yield  numeric,
  fcf_yield       numeric,
  debt_equity     numeric,
  revenue_growth  numeric,
  source          text NOT NULL,
  PRIMARY KEY (symbol, as_of)
);

-- the user's holdings, typed by hand. The brief reads this. No broker connection.
CREATE TABLE IF NOT EXISTS mm.positions (
  symbol      text PRIMARY KEY REFERENCES mm.instruments(symbol),
  shares      numeric NOT NULL,
  cost_basis  numeric,
  exit_note   text,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mm.signals (
  name         text PRIMARY KEY,
  family       text NOT NULL,
  version      int  NOT NULL DEFAULT 1,
  status       text NOT NULL DEFAULT 'paper' CHECK (status IN ('paper','earning','retired')),
  started_on   date NOT NULL DEFAULT current_date,
  review_on    date,
  kill_rule    text,
  description  text
);

CREATE TABLE IF NOT EXISTS mm.predictions (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  signal         text     NOT NULL REFERENCES mm.signals(name),
  symbol         text     NOT NULL REFERENCES mm.instruments(symbol),
  horizon        smallint NOT NULL CHECK (horizon IN (5,20)),
  entry_session  date     NOT NULL,
  direction      smallint NOT NULL CHECK (direction IN (-1,1)),
  confidence     numeric  NOT NULL CHECK (confidence BETWEEN 0.5 AND 1),
  rationale      text,
  event_ids      bigint[],
  locked_at      timestamptz NOT NULL DEFAULT now(),
  exit_session   date,
  ret            numeric,
  ret_spy        numeric,
  ret_sector     numeric,
  graded_at      timestamptz,
  UNIQUE (signal, symbol, horizon, entry_session),
  -- must be locked before the entry session's 9:30 ET open
  CHECK (locked_at < ((entry_session + time '09:30') AT TIME ZONE 'America/New_York'))
);

-- Lock: prediction fields can never change; grading fields can be written once.
CREATE OR REPLACE FUNCTION mm.predictions_lock() RETURNS trigger AS $$
BEGIN
  IF (NEW.signal, NEW.symbol, NEW.horizon, NEW.entry_session, NEW.direction,
      NEW.confidence, NEW.rationale, NEW.event_ids, NEW.locked_at)
     IS DISTINCT FROM
     (OLD.signal, OLD.symbol, OLD.horizon, OLD.entry_session, OLD.direction,
      OLD.confidence, OLD.rationale, OLD.event_ids, OLD.locked_at) THEN
    RAISE EXCEPTION 'prediction % is locked', OLD.id;
  END IF;
  IF OLD.graded_at IS NOT NULL THEN
    RAISE EXCEPTION 'prediction % is already graded', OLD.id;
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS predictions_lock ON mm.predictions;
CREATE TRIGGER predictions_lock BEFORE UPDATE ON mm.predictions
  FOR EACH ROW EXECUTE FUNCTION mm.predictions_lock();

-- Inserts must be ungraded and can't be backdated.
CREATE OR REPLACE FUNCTION mm.predictions_insert_clean() RETURNS trigger AS $$
BEGIN
  IF NEW.exit_session IS NOT NULL OR NEW.ret IS NOT NULL OR NEW.ret_spy IS NOT NULL
     OR NEW.ret_sector IS NOT NULL OR NEW.graded_at IS NOT NULL THEN
    RAISE EXCEPTION 'predictions must be inserted ungraded';
  END IF;
  IF NEW.locked_at < now() - interval '5 minutes' THEN
    RAISE EXCEPTION 'locked_at cannot be backdated';
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS predictions_insert_clean ON mm.predictions;
CREATE TRIGGER predictions_insert_clean BEFORE INSERT ON mm.predictions
  FOR EACH ROW EXECUTE FUNCTION mm.predictions_insert_clean();

CREATE OR REPLACE FUNCTION mm.no_delete() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'deletes are not allowed on %', TG_TABLE_NAME;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS predictions_no_delete ON mm.predictions;
CREATE TRIGGER predictions_no_delete BEFORE DELETE ON mm.predictions
  FOR EACH ROW EXECUTE FUNCTION mm.no_delete();

CREATE OR REPLACE VIEW mm.prediction_scores AS
SELECT p.*,
       p.ret - p.ret_spy                          AS excess_spy,
       p.ret - p.ret_sector                       AS excess_sector,
       p.direction * p.ret                        AS signed_ret,
       (p.direction * p.ret) > 0                  AS hit_abs,
       p.direction * (p.ret - p.ret_spy)          AS signed_excess_spy,
       p.direction * (p.ret - p.ret_sector)       AS signed_excess_sector,
       (p.direction * (p.ret - p.ret_spy)) > 0    AS hit_spy,
       (p.direction * (p.ret - p.ret_sector)) > 0 AS hit_sector
FROM mm.predictions p
WHERE p.graded_at IS NOT NULL;

-- Realized (closing) trades imported from Robinhood's Realized P&L list
-- (migrate_add_mm_realized_trades.sql, 2026-11-26). Import only; no broker link.
CREATE TABLE IF NOT EXISTS mm.realized_trades (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  broker         text NOT NULL DEFAULT 'robinhood',
  account_last4  text NOT NULL,
  traded_at      timestamptz NOT NULL,
  symbol         text NOT NULL,
  action         text NOT NULL CHECK (action IN ('sell','buy_to_close')),
  quantity       numeric NOT NULL CHECK (quantity > 0),
  price          numeric CHECK (price > 0),
  realized_gain  numeric NOT NULL,
  gain_pct       numeric,
  order_type     text CHECK (order_type IN ('market','limit','stop','stop_limit','trailing_stop')),
  source         text NOT NULL,
  imported_at    timestamptz NOT NULL DEFAULT now(),
  -- old = before the user's new trading experiment (config.NEW_EXPERIMENT_START)
  -- month it closed in Asia/Manila (migrate_add_mm_trade_months.sql)
  trade_year     smallint NOT NULL,
  trade_month    smallint NOT NULL,
  month_label    text NOT NULL,
  cohort         text NOT NULL DEFAULT 'new' CHECK (cohort IN ('old','new')),
  UNIQUE (broker, account_last4, traded_at, symbol, action, quantity)
);
CREATE OR REPLACE FUNCTION mm.realized_trades_month() RETURNS trigger AS $$
DECLARE d timestamp := NEW.traded_at AT TIME ZONE 'Asia/Manila';
BEGIN
  IF NEW.trade_year IS NULL OR NEW.trade_month IS NULL OR NEW.month_label IS NULL THEN
    NEW.trade_year  := extract(year from d);
    NEW.trade_month := extract(month from d);
    NEW.month_label := (ARRAY['January','February','March','April','May','June','July','August',
                              'September','October','November','December'])[extract(month from d)::int]
                       || ' ' || extract(year from d)::int;
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS realized_trades_month ON mm.realized_trades;
CREATE TRIGGER realized_trades_month BEFORE INSERT ON mm.realized_trades
  FOR EACH ROW EXECUTE FUNCTION mm.realized_trades_month();


CREATE TABLE IF NOT EXISTS mm.monthly_summary (
  year         smallint NOT NULL,
  month        smallint NOT NULL CHECK (month BETWEEN 1 AND 12),
  label        text     NOT NULL,
  win_count    int      NOT NULL,
  win_amount   numeric  NOT NULL,
  loss_count   int      NOT NULL,
  loss_amount  numeric  NOT NULL,      -- negative or 0
  total        numeric  NOT NULL,
  trade_count  int      NOT NULL,
  closed_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (year, month)
);

CREATE INDEX IF NOT EXISTS realized_trades_traded_at ON mm.realized_trades (traded_at DESC);

-- ------------------------------------------------------------------ screen (ui spec §6)
CREATE TABLE IF NOT EXISTS mm.instrument_aliases (
  alias   text PRIMARY KEY,
  symbol  text NOT NULL REFERENCES mm.instruments(symbol)
);

CREATE TABLE IF NOT EXISTS mm.briefs (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  session     date NOT NULL UNIQUE,
  subject     text NOT NULL,
  html        text NOT NULL,
  text_body   text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  sent_at     timestamptz
);

CREATE TABLE IF NOT EXISTS mm.job_runs (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  job          text NOT NULL,
  started_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  status       text NOT NULL DEFAULT 'running' CHECK (status IN ('running','ok','error')),
  rows_in      int,
  message      text
);
CREATE INDEX IF NOT EXISTS job_runs_job_started ON mm.job_runs (job, started_at DESC);

CREATE TABLE IF NOT EXISTS mm.spend (
  id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  spent_on  date NOT NULL DEFAULT current_date,
  category  text NOT NULL CHECK (category IN ('data','llm')),
  vendor    text NOT NULL,
  usd       numeric(10,4) NOT NULL CHECK (usd >= 0),
  note      text
);

CREATE TABLE IF NOT EXISTS mm.pending_calls (
  token          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  source         text NOT NULL CHECK (source IN ('screen','voice')),
  raw_input      text NOT NULL,
  symbol         text NOT NULL REFERENCES mm.instruments(symbol),
  horizon        smallint NOT NULL CHECK (horizon IN (5,20)),
  direction      smallint NOT NULL CHECK (direction IN (-1,1)),
  confidence     numeric NOT NULL CHECK (confidence BETWEEN 0.5 AND 1),
  rationale      text NOT NULL,
  entry_session  date NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  expires_at     timestamptz NOT NULL DEFAULT now() + interval '10 minutes',
  cancelled      boolean NOT NULL DEFAULT false,
  prediction_id  bigint REFERENCES mm.predictions(id)
);

CREATE TABLE IF NOT EXISTS mm.checkpoints (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  thesis       text NOT NULL,
  metric       text NOT NULL,
  baseline     numeric,
  baseline_on  date,
  target       numeric,
  target_on    date,
  note         text,
  UNIQUE (thesis, metric)
);

CREATE TABLE IF NOT EXISTS mm.checkpoint_values (
  checkpoint_id  bigint NOT NULL REFERENCES mm.checkpoints(id),
  as_of          date NOT NULL,
  value          numeric NOT NULL,
  source         text NOT NULL,
  PRIMARY KEY (checkpoint_id, as_of)
);

-- Turn board. money_machine_turns_spec.md §11 (migrate_add_mm_turns.sql).
CREATE TABLE IF NOT EXISTS mm.settings (
  key         text PRIMARY KEY,
  value       jsonb NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO mm.settings (key, value)
VALUES ('turns_power', 'true'::jsonb)
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS mm.focus_stocks (
  symbol      text PRIMARY KEY REFERENCES mm.instruments(symbol),
  bench       text NOT NULL DEFAULT 'SPY' REFERENCES mm.instruments(symbol),
  added_at    timestamptz NOT NULL DEFAULT now(),
  removed_at  timestamptz
);

CREATE TABLE IF NOT EXISTS mm.bars_1m (
  symbol  text NOT NULL REFERENCES mm.instruments(symbol),
  ts      timestamptz NOT NULL,
  feed    text NOT NULL CHECK (feed IN ('iex','sip')),
  open    numeric(14,4) NOT NULL,
  high    numeric(14,4) NOT NULL,
  low     numeric(14,4) NOT NULL,
  close   numeric(14,4) NOT NULL,
  volume  bigint NOT NULL,
  PRIMARY KEY (symbol, ts, feed)
);

CREATE TABLE IF NOT EXISTS mm.turn_events (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  symbol          text NOT NULL REFERENCES mm.instruments(symbol),
  session         date NOT NULL,
  fired_at        timestamptz NOT NULL,
  direction       smallint NOT NULL CHECK (direction IN (-1,1)),
  detector        text NOT NULL,
  source          text NOT NULL CHECK (source IN ('live','replay','backfill')),
  params_version  smallint NOT NULL,
  price           numeric(14,4) NOT NULL,
  invalid_price   numeric(14,4),
  score           smallint,
  detail          jsonb,
  entry_price     numeric(14,4),
  ret_15m         numeric,
  ret_60m         numeric,
  ret_close       numeric,
  bench_ret_60m   numeric,
  mfe_60m         numeric,
  mae_60m         numeric,
  stopped_at      timestamptz,
  r_60m           numeric,
  r_close         numeric,
  graded_at       timestamptz,
  UNIQUE (symbol, fired_at, direction, detector, source, params_version)
);
CREATE INDEX IF NOT EXISTS turn_events_session ON mm.turn_events (session, symbol);

-- Event columns never change. Grading columns can be written once.
CREATE OR REPLACE FUNCTION mm.turn_events_lock() RETURNS trigger AS $$
BEGIN
  IF (NEW.symbol, NEW.session, NEW.fired_at, NEW.direction, NEW.detector,
      NEW.source, NEW.params_version, NEW.price, NEW.invalid_price, NEW.score, NEW.detail)
     IS DISTINCT FROM
     (OLD.symbol, OLD.session, OLD.fired_at, OLD.direction, OLD.detector,
      OLD.source, OLD.params_version, OLD.price, OLD.invalid_price, OLD.score, OLD.detail) THEN
    RAISE EXCEPTION 'turn event % is locked', OLD.id;
  END IF;
  IF OLD.graded_at IS NOT NULL THEN
    RAISE EXCEPTION 'turn event % is already graded', OLD.id;
  END IF;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS turn_events_lock ON mm.turn_events;
CREATE TRIGGER turn_events_lock BEFORE UPDATE ON mm.turn_events
  FOR EACH ROW EXECUTE FUNCTION mm.turn_events_lock();

DROP TRIGGER IF EXISTS turn_events_no_delete ON mm.turn_events;
CREATE TRIGGER turn_events_no_delete BEFORE DELETE ON mm.turn_events
  FOR EACH ROW EXECUTE FUNCTION mm.no_delete();

CREATE OR REPLACE VIEW mm.turn_scores AS
SELECT e.*,
       e.direction * e.ret_15m                         AS signed_ret_15m,
       e.direction * e.ret_60m                         AS signed_ret_60m,
       e.direction * e.ret_close                       AS signed_ret_close,
       (e.direction * e.ret_60m) > 0                   AS hit_60m,
       (e.direction * e.ret_close) > 0                 AS hit_close,
       e.direction * (e.ret_60m - e.bench_ret_60m)     AS signed_excess_60m
FROM mm.turn_events e
WHERE e.graded_at IS NOT NULL;

-- The screen cannot write focus rows or settings except through these doors.
CREATE OR REPLACE FUNCTION mm.focus_add(
  p_symbol text, p_name text, p_kind text, p_bench text
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = mm, pg_temp AS $$
DECLARE
  v_symbol text := upper(trim(p_symbol));
  v_bench text := upper(trim(COALESCE(p_bench, 'SPY')));
  v_active int;
BEGIN
  IF v_symbol IS NULL OR v_symbol = '' THEN
    RAISE EXCEPTION 'symbol required';
  END IF;
  IF p_kind IS NOT NULL AND p_kind NOT IN ('stock', 'etf', 'fund') THEN
    RAISE EXCEPTION 'kind must be stock, etf, or fund';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM instruments WHERE symbol = v_bench) THEN
    RAISE EXCEPTION 'unknown benchmark %', v_bench;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM instruments WHERE symbol = v_symbol) THEN
    IF p_name IS NULL OR length(trim(p_name)) = 0 OR p_kind IS NULL THEN
      RAISE EXCEPTION 'name and kind required for a new symbol';
    END IF;
    INSERT INTO instruments (symbol, name, kind, category, sector_etf, notes)
    VALUES (v_symbol, trim(p_name), p_kind, 'Watch list', NULL, 'Added from the Turn board');
  END IF;
  IF EXISTS (SELECT 1 FROM focus_stocks WHERE symbol = v_symbol AND removed_at IS NULL) THEN
    RETURN;
  END IF;
  SELECT count(*) INTO v_active FROM focus_stocks WHERE removed_at IS NULL;
  IF v_active >= 20 THEN
    RAISE EXCEPTION '20 focus stocks already';
  END IF;
  INSERT INTO focus_stocks (symbol, bench) VALUES (v_symbol, v_bench)
  ON CONFLICT (symbol) DO UPDATE
     SET removed_at = NULL, bench = EXCLUDED.bench;
END $$;

CREATE OR REPLACE FUNCTION mm.focus_remove(p_symbol text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = mm, pg_temp AS $$
BEGIN
  UPDATE focus_stocks
     SET removed_at = now()
   WHERE symbol = upper(trim(p_symbol)) AND removed_at IS NULL;
END $$;

CREATE OR REPLACE FUNCTION mm.setting_set(p_key text, p_value jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = mm, pg_temp AS $$
BEGIN
  IF p_key = 'turns_power' THEN
    IF jsonb_typeof(p_value) <> 'boolean' THEN
      RAISE EXCEPTION 'turns_power must be a boolean';
    END IF;
  ELSIF p_key IN ('risk_per_trade_usd', 'max_position_usd') THEN
    IF jsonb_typeof(p_value) <> 'number' OR (p_value::text)::numeric <= 0 THEN
      RAISE EXCEPTION '% must be a positive number', p_key;
    END IF;
  ELSE
    RAISE EXCEPTION 'unknown setting %', p_key;
  END IF;
  INSERT INTO settings (key, value) VALUES (p_key, p_value)
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
END $$;

-- The UI role cannot insert into predictions. This is the only door for a hand call.
CREATE OR REPLACE FUNCTION mm.log_manual_call(
  p_symbol text, p_horizon smallint, p_direction smallint,
  p_confidence numeric, p_rationale text, p_entry_session date
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = mm, pg_temp AS $$
DECLARE v_id bigint;
BEGIN
  IF p_rationale IS NULL OR length(trim(p_rationale)) < 10 THEN
    RAISE EXCEPTION 'rationale required (at least 10 characters)';
  END IF;
  IF p_entry_session > current_date + 7 THEN
    RAISE EXCEPTION 'entry session too far ahead';
  END IF;
  INSERT INTO mm.predictions (signal, symbol, horizon, entry_session, direction, confidence, rationale)
  VALUES ((SELECT name FROM mm.signals WHERE family = 'manual' ORDER BY name LIMIT 1),
          upper(p_symbol), p_horizon, p_entry_session, p_direction, p_confidence, trim(p_rationale))
  RETURNING id INTO v_id;
  RETURN v_id;
END $$;

-- ------------------------------------------------------------------ roles
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mm_ui') THEN
    CREATE ROLE mm_ui LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mm_collector') THEN
    CREATE ROLE mm_collector NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mm_signal') THEN
    CREATE ROLE mm_signal NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mm_grader') THEN
    CREATE ROLE mm_grader NOLOGIN;
  END IF;
END $$;

GRANT USAGE ON SCHEMA mm TO mm_ui, mm_collector, mm_signal, mm_grader;
GRANT SELECT ON ALL TABLES IN SCHEMA mm TO mm_ui;
ALTER DEFAULT PRIVILEGES IN SCHEMA mm GRANT SELECT ON TABLES TO mm_ui;
GRANT INSERT, UPDATE ON mm.pending_calls TO mm_ui;
GRANT INSERT ON mm.raw_docs, mm.events, mm.prices_daily TO mm_collector;
GRANT INSERT ON mm.predictions TO mm_signal;
GRANT UPDATE ON mm.predictions TO mm_grader;
REVOKE ALL ON FUNCTION mm.log_manual_call(text, smallint, smallint, numeric, text, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mm.log_manual_call(text, smallint, smallint, numeric, text, date) TO mm_ui;
REVOKE ALL ON FUNCTION mm.focus_add(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mm.focus_add(text, text, text, text) TO mm_ui;
REVOKE ALL ON FUNCTION mm.focus_remove(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mm.focus_remove(text) TO mm_ui;
REVOKE ALL ON FUNCTION mm.setting_set(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mm.setting_set(text, jsonb) TO mm_ui;
