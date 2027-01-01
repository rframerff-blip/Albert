#!/usr/bin/env python3
"""
document_store.py -- CRUD + search for General Documents.

Table: general_documents (see migrate_add_general_documents.sql). The row id IS
the Document Number (Document 1, Document 2, ...), assigned by the database at
Save. The number is permanent: a document keeps it for life, and a deleted
number is never reused. Postgres BIGSERIAL (general_documents_id_seq) only
ever advances (DELETE does not roll it back); the value lives in the database,
so a service restart does not change it. The Counter is this document's live
position among the rows that still exist (1 of N, 2 of N, ...), recomputed on
each read, never stored. Next/Back walk the adjacent *existing* rows by id, so
a gap (1, 2, 5) steps 2 -> 5 and never lands on a deleted number.

Search uses only the fields the user filled in:
  * Document Number, when filled, wins: exact match, nothing else is looked at.
  * Otherwise Title and/or Group Code: partial, case-insensitive, AND together.
Stray punctuation is ignored the way Albert ignores it in commands (dictation
adds commas, dashes and periods): both the typed text and the stored text are
lower-cased and every run of non-letter/digit characters becomes one space.
"""
import re

MAX_NUMBER = 2 ** 62        # anything bigger cannot be a document number


def norm_text(value):
    """Lower-case; every run of punctuation/space becomes one space; trimmed."""
    return re.sub(r"[\W_]+", " ", (value or "").lower(), flags=re.UNICODE).strip()


def parse_number(value):
    """Document Number from user input: '3', 'Document 3', '#3.', ' 0003 '.

    Blank -> None. Anything without digits (or with two separate numbers)
    raises ValueError, so a typo never silently searches for something else."""
    text = (value or "").strip()
    if not text:
        return None
    groups = re.findall(r"\d+", text)
    if len(groups) != 1:
        raise ValueError(f"Document Number must be a number, got {text!r}")
    n = int(groups[0])
    if n < 1 or n > MAX_NUMBER:
        raise ValueError(f"Document Number must be a positive number, got {text!r}")
    return n


def clean_field(value):
    """Title / Group Code as stored: whitespace collapsed, may be blank."""
    return " ".join((value or "").split())


def fields_from_form(form):
    """Normalize the document form for insert/update. Title and Group Code may be blank."""
    return {
        "title": clean_field(form.get("title")),
        "group_code": clean_field(form.get("group_code")),
        "extracted_text": (form.get("extracted_text") or "").replace("\r\n", "\n").strip("\n"),
        "original_filename": (form.get("original_filename") or "").strip() or None,
    }


def search_criteria(title="", group_code="", number=""):
    """Criteria from the three search fields; only filled ones appear. Empty -> {}.

    A filled Document Number takes precedence: the result is {"number": n} only."""
    n = parse_number(number)
    if n is not None:
        return {"number": n}
    out = {}
    t = norm_text(title)
    if t:
        out["title"] = t
    g = norm_text(group_code)
    if g:
        out["group_code"] = g
    return out


_NORM_SQL = "btrim(regexp_replace(lower({col}), '[^[:alnum:]]+', ' ', 'g'))"


def find_matching_ids(cur, criteria):
    """Ids matching the criteria, ordered by Document Number. Empty criteria -> []."""
    criteria = criteria or {}
    if criteria.get("number") is not None:
        cur.execute("SELECT id FROM general_documents WHERE id = %s", (criteria["number"],))
        return [r["id"] for r in cur.fetchall()]
    clauses, args = [], []
    for key, col in (("title", "title"), ("group_code", "group_code")):
        term = norm_text(criteria.get(key))
        if term:
            clauses.append(_NORM_SQL.format(col=col) + " LIKE %s")
            args.append(f"%{term}%")
    if not clauses:
        return []
    cur.execute(
        f"SELECT id FROM general_documents WHERE {' AND '.join(clauses)} ORDER BY id", args)
    return [r["id"] for r in cur.fetchall()]


def get_document(cur, doc_id):
    cur.execute("SELECT * FROM general_documents WHERE id = %s", (doc_id,))
    return cur.fetchone()


def next_number(cur):
    """The Document Number the next Save will get (a preview; the Save decides).

    Reads last_value / is_called of general_documents_id_seq and never calls
    setval or ALTER SEQUENCE, so a peek cannot reuse a deleted number.
    """
    cur.execute("SELECT last_value, is_called FROM general_documents_id_seq")
    row = cur.fetchone()
    return int(row["last_value"]) + (1 if row["is_called"] else 0)


def insert_document(cur, fields):
    cur.execute(
        """INSERT INTO general_documents (title, group_code, extracted_text, original_filename)
           VALUES (%s, %s, %s, %s) RETURNING id""",
        (fields["title"], fields["group_code"], fields["extracted_text"],
         fields.get("original_filename")))
    return cur.fetchone()["id"]


def set_stored_path(cur, doc_id, path):
    cur.execute("UPDATE general_documents SET stored_path = %s WHERE id = %s", (path, doc_id))


def update_document(cur, doc_id, fields):
    cur.execute(
        """UPDATE general_documents SET title = %s, group_code = %s, extracted_text = %s,
                                        updated_at = now()
            WHERE id = %s""",
        (fields["title"], fields["group_code"], fields["extracted_text"], doc_id))


def delete_document(cur, doc_id):
    """Remove the row. The sequence is left alone, so this id is never reused."""
    cur.execute("DELETE FROM general_documents WHERE id = %s", (doc_id,))


def nav(cur, cur_id=None):
    """(this_or_first_id, prev_id, next_id, position, total) ordered by Document Number.

    prev/next are the nearest *existing* ids (WHERE id < / > cur_id), so a gap
    after a delete (1, 2, 5) has Next from 2 go to 5, never to a missing 3 or 4.
    """
    cur.execute("SELECT count(*) AS n FROM general_documents")
    total = cur.fetchone()["n"]
    if cur_id is None:
        cur.execute("SELECT id FROM general_documents ORDER BY id LIMIT 1")
        row = cur.fetchone()
        cur_id = row["id"] if row else None
    if cur_id is None:
        return None, None, None, 0, 0
    cur.execute("SELECT count(*) AS k FROM general_documents WHERE id <= %s", (cur_id,))
    pos = cur.fetchone()["k"]
    cur.execute("SELECT id FROM general_documents WHERE id < %s ORDER BY id DESC LIMIT 1", (cur_id,))
    prow = cur.fetchone()
    cur.execute("SELECT id FROM general_documents WHERE id > %s ORDER BY id LIMIT 1", (cur_id,))
    nrow = cur.fetchone()
    return (cur_id, prow["id"] if prow else None, nrow["id"] if nrow else None, pos, total)


def counter(cur, doc_id=None):
    """(position, total) among existing saved documents, ordered by Document Number.

    Position is the 1-based row number (how many saved rows have id <= doc_id).
    It is computed live: after deleting number 30 from 1..50, number 31 is 30 of 49.
    If doc_id is missing or not in the table, position is 0 (the caller treats it
    as a new / unsaved document; total is still the current count).
    """
    cur.execute("SELECT count(*) AS n FROM general_documents")
    total = int(cur.fetchone()["n"])
    if doc_id is None:
        return 0, total
    cur.execute("SELECT 1 AS ok FROM general_documents WHERE id = %s", (doc_id,))
    if cur.fetchone() is None:
        return 0, total
    cur.execute("SELECT count(*) AS k FROM general_documents WHERE id <= %s", (doc_id,))
    return int(cur.fetchone()["k"]), total


def format_counter(position, total, is_new=False):
    """Human label: '30 of 49', or 'New — will be 50 of 50' for an unsaved draft."""
    if is_new:
        n = int(total) + 1
        return f"New — will be {n} of {n}"
    if position and total:
        return f"{int(position)} of {int(total)}"
    return "—"


def parse_goto(value, total):
    """Counter position from the Go To box.

    Returns a 1-based int in 1..total. Empty, non-numeric, or out of range
    raises ValueError with 'Enter 1–N'. total < 1 raises 'No documents'.
    """
    total = int(total or 0)
    if total < 1:
        raise ValueError("No documents")
    text = (value or "").strip()
    if not text or not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"Enter 1–{total}")
    n = int(text)
    if n < 1 or n > total:
        raise ValueError(f"Enter 1–{total}")
    return n


def id_at_position(cur, position):
    """Document Number (id) at a 1-based Counter position, or None if none."""
    try:
        pos = int(position)
    except (TypeError, ValueError):
        return None
    if pos < 1:
        return None
    cur.execute(
        "SELECT id FROM general_documents ORDER BY id OFFSET %s LIMIT 1",
        (pos - 1,))
    row = cur.fetchone()
    return row["id"] if row else None


def match_nav(matches, cur_id):
    """(prev, next) ids inside a search match list."""
    if not matches:
        return None, None
    if cur_id not in matches:
        return None, matches[0]
    i = matches.index(cur_id)
    return (matches[i - 1] if i > 0 else None,
            matches[i + 1] if i < len(matches) - 1 else None)


def stored_name(doc_id, original_name):
    """doc-0001-originalname.jpg (original name made filesystem-safe)."""
    import os
    base = os.path.basename(original_name or "") or "document"
    base = re.sub(r"[^\w.\- ]+", "_", base, flags=re.UNICODE).strip(" .") or "document"
    return f"doc-{int(doc_id):04d}-{base}"
