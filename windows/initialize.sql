-- Input to Initialize-Database.ps1 only. It removes migration transaction
-- wrappers before sending this to psql, with windows/ as the working directory.
\set ON_ERROR_STOP on
\getenv app_user ALBERT_NEW_OWNER
\getenv dbname HIPPO_DB

-- Check prerequisites before CREATE DATABASE (which cannot be transactional).
DO $$
BEGIN
    IF current_database() <> 'postgres' OR inet_server_addr() IS DISTINCT FROM '127.0.0.1'::inet
       OR current_setting('server_version_num')::int / 10000 <> 18 THEN
        RAISE EXCEPTION 'Expected the local PostgreSQL 18 maintenance database';
    END IF;
    IF current_setting('is_superuser') <> 'on' THEN
        RAISE EXCEPTION 'Bootstrap requires a local cluster administrator';
    END IF;
    IF (SELECT count(*) FROM pg_available_extensions WHERE name IN ('vector', 'pg_trgm')) <> 2 THEN
        RAISE EXCEPTION 'Install pgvector and pg_trgm for this server first';
    END IF;
END $$;

SELECT EXISTS (SELECT FROM pg_database WHERE datname = :'dbname') AS db_exists \gset
\if :db_exists
    DO $$ BEGIN RAISE EXCEPTION 'database already exists; refusing to initialize'; END $$;
\endif

SELECT EXISTS (
    SELECT FROM pg_roles WHERE rolname IN
    (:'app_user', 'ask_readonly', 'mm_ui', 'mm_collector', 'mm_signal', 'mm_grader')
) AS role_conflict \gset
\if :role_conflict
    DO $$ BEGIN RAISE EXCEPTION 'Test role already exists; use a dedicated fresh cluster'; END $$;
\endif

-- Unconditional CREATE also stops a concurrent initializer before \connect.
CREATE DATABASE :"dbname" TEMPLATE template0 ENCODING 'UTF8';
\connect :dbname
BEGIN;
CREATE ROLE :"app_user" LOGIN;
CREATE ROLE ask_readonly LOGIN;
ALTER ROLE ask_readonly IN DATABASE :"dbname" SET default_transaction_read_only = on;
CREATE ROLE mm_ui NOLOGIN;
CREATE ROLE mm_collector NOLOGIN;
CREATE ROLE mm_signal NOLOGIN;
CREATE ROLE mm_grader NOLOGIN;
GRANT mm_ui TO :"app_user" WITH INHERIT FALSE, SET TRUE;

REVOKE ALL ON DATABASE :"dbname" FROM PUBLIC;
ALTER DATABASE :"dbname" OWNER TO :"app_user";
CREATE EXTENSION vector WITH SCHEMA public;
CREATE EXTENSION pg_trgm WITH SCHEMA public;

-- Create the application objects (including mm's SECURITY DEFINER functions)
-- as the ordinary application role, not as the bootstrap administrator.
SET LOCAL ROLE :"app_user";
SET LOCAL search_path = public;

-- No original memories DDL is shipped. Match load_memories.py's insert
-- and ON CONFLICT key, chunks_schema.sql's FK and hippocampus_ui.py's reads.
-- Export dates include free-form strings and '' (ai_load_log.parse_pair_date).
CREATE TABLE memories (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL,
    conversation_id text NOT NULL,
    title text,
    created_at text,
    question text,
    answer text NOT NULL,
    answer_md5 text NOT NULL,
    answer_embedding vector(384),
    ingested_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, conversation_id, answer_md5)
);
\ir ../chunks_schema.sql
\ir ../lab_schema.sql

-- The Ask migration grants SELECT on existing and future public tables.
-- Stop the blanket future grant immediately: e.g. vendor_payment_methods
-- and OTPs must not become visible. Later migrations grant named tables.
\ir ../migrate_add_ask_cache.sql
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT ON TABLES FROM ask_readonly;
\ir ../migrate_add_notes.sql
\ir ../migrate_add_note_aliases.sql
\ir ../migrate_add_workouts.sql
\ir ../migrate_add_workout_sets.sql
\ir ../migrate_add_workout_set_updated.sql
\ir ../migrate_add_pg_trgm.sql
\ir ../migrate_add_portfolio.sql
\ir ../migrate_add_receipts.sql
REVOKE ALL ON SEQUENCE receipts_id_seq FROM ask_readonly;
\ir ../migrate_add_general_documents.sql
GRANT SELECT ON general_documents TO ask_readonly;
\ir ../migrate_add_albert_lines.sql

\ir ../migrate_add_slack_inbox.sql
\ir ../migrate_add_purchasing.sql
\ir ../migrate_add_purchasing_tracking.sql
\ir ../migrate_add_purchasing_quotes.sql
\ir ../migrate_add_order_package_tracking.sql
\ir ../migrate_add_vendor_processing_reliability.sql
-- Older lookup values assumed by the vendor migration and purchasing tests.
INSERT INTO purchase_type (name, sort_order) VALUES ('[DRUGS]', 20), ('Department Stores', 100)
ON CONFLICT (name) DO NOTHING;
\ir ../migrate_add_marketplace_replies.sql
\ir ../migrate_add_reply_capture.sql
\ir ../migrate_add_reply_vendor_filter.sql
\ir ../migrate_add_reply_hard_delete.sql
\ir ../migrate_add_reply_discard_cleanup.sql
\ir ../migrate_add_reply_not_listed.sql
\ir ../migrate_add_indiamart_otp.sql
\ir ../migrate_add_slack_otp_requests.sql

-- Includes realized trades, months, cohorts and turns. No Python seeds.
\ir ../money_machine/schema.sql

-- Fail before committing if the access boundaries drift.
DO $$
BEGIN
    IF NOT has_table_privilege('ask_readonly', 'lab_results_flat', 'SELECT')
       OR NOT has_table_privilege('ask_readonly', 'general_documents', 'SELECT')
       OR has_table_privilege('ask_readonly', 'vendor_payment_methods', 'SELECT')
       OR has_table_privilege('ask_readonly', 'indiamart_otp', 'SELECT')
       OR has_table_privilege('ask_readonly', 'notes', 'INSERT')
       OR has_table_privilege('mm_ui', 'mm.predictions', 'INSERT') THEN
        RAISE EXCEPTION 'Unexpected test-role grants';
    END IF;
END $$;
COMMIT;
