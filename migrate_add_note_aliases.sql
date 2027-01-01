-- Target: psql -d albert -f migrate_add_note_aliases.sql
-- 2026-11-25 (the user): a note can have alternate titles ("also known as").
-- A note titled "Market Hours" with the alias "US Market Hours"
-- is found, opened and answered by either phrase.
--
--   notes.aliases   TEXT[] of extra titles, empty by default. Searched like the
--                   title (word, close-spelling and title matching) and embedded
--                   with it. Uniqueness against other notes' titles/aliases is
--                   checked in note_store.set_aliases (a cross-row array rule is
--                   not a plain UNIQUE index).
--
-- Purely additive; existing notes get '{}' and behave exactly as before.
-- Safe to re-run (IF NOT EXISTS). All-or-nothing transaction.
BEGIN;
ALTER TABLE notes ADD COLUMN IF NOT EXISTS aliases TEXT[] NOT NULL DEFAULT '{}';
COMMIT;
