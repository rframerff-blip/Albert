-- One-time migration: General Documents (a general document converter + database).
--
--   general_documents   one row per saved document.
--     id                the system's Document Number (Document 1, 2, 3 ...). BIGSERIAL,
--                       assigned at Save and never reused after a Delete.
--     title             typed by the user; blank on import.
--     group_code        typed by the user; blank on import.
--     extracted_text    Qwen-vision transcription of the whole document (PaddleOCR
--                       fallback), editable on the screen.
--     original_filename the file's name in documents_in/ when it was imported.
--     stored_path       where the original lives after Save (documents_out/doc-0001-<name>).
--     created_at / updated_at
--
-- Folder lifecycle (project-relative, like receipts):
--   documents_in/    drop images or PDFs here; Import Documents reads this
--   documents_out/   originals move here on Save, renamed doc-NNNN-<original name>
--
-- New table only; nothing existing is altered. Safe to re-run. All-or-nothing.
--   psql -d albert -f migrate_add_general_documents.sql
BEGIN;

CREATE TABLE IF NOT EXISTS general_documents (
    id                 BIGSERIAL PRIMARY KEY,
    title              TEXT NOT NULL DEFAULT '',
    group_code         TEXT NOT NULL DEFAULT '',
    extracted_text     TEXT NOT NULL DEFAULT '',
    original_filename  TEXT,
    stored_path        TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS general_documents_title_idx
    ON general_documents (lower(btrim(title)));
CREATE INDEX IF NOT EXISTS general_documents_group_idx
    ON general_documents (lower(btrim(group_code)));

COMMIT;
