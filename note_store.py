#!/usr/bin/env python3
"""
note_store.py -- the one place that knows how notes are stored, embedded and
searched. The catchall counterpart to drug_store.py / workout_store.py.

MODEL (see migrate_add_notes.sql)
    notes   title + body + optional note_date + embedding(title + body).
            A fact that has no shape of its own lives here: a phone number, a
            relative's name, the current goal list, the next appointment.
            Identity = title (case-insensitive, UNIQUE). Edit, don't duplicate.
            aliases (migrate_add_note_aliases.sql, 2026-11-25): optional
            alternate titles. Searched, matched and embedded like the title,
            so "US Market Hours" finds "Market Hours".

EMBEDDING
    Same model and width as the rest of System A (recall.MODEL_NAME, 384-dim),
    so Ask can search notes in the same vector space as chunks and
    cached_queries. The embedded text is "title\\n\\nbody" -- the DATE is NOT
    embedded; it is a filter/sort key, never a search term.

Every write function takes a live cursor -- the caller owns the transaction --
and assumes a dict row factory (psycopg dict_row), like the other stores.
"""

import datetime
import re

_MODEL = None


# ------------------------------------------------------------------ helpers
def parse_date(value):
    """A DATE column's value from user input. Accepts a date, ISO 'YYYY-MM-DD',
    or US 'MM-DD-YYYY' / 'MM/DD/YYYY'. Blank -> None. Junk RAISES (same rule as
    drug_store: dates are never guessed)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    if s == "":
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)                # ISO
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)      # US mm-dd-yyyy
        if not m:
            raise ValueError(f"unrecognized date {value!r} — use YYYY-MM-DD")
        mo, d, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f"not a real date: {value!r}")


def _title(text):
    t = " ".join((text or "").split())
    if not t:
        raise ValueError("title is required")
    return t


def _body(text):
    return (text or "").replace("\r\n", "\n").strip()


def embed_text(title, body, aliases=None):
    """The exact text that gets embedded. Title first so it carries weight;
    alternate titles right under it (one per line). No aliases -> the same
    text as before they existed."""
    title = (title or "").strip()
    names = "\n".join([title] + [a for a in (aliases or []) if a])
    body = (body or "").strip()
    return f"{names}\n\n{body}" if body else names


# Alternate titles are entered one per line or separated by semicolons (two
# real titles contain commas, so a comma is part of a title, not a separator).
_ALIAS_SPLIT = re.compile(r"[\n;]+")


def parse_aliases(value, title=None):
    """A list of clean alternate titles from a form value (str, one per line or
    ';'-separated) or a list. Blank, duplicate (case/punctuation-insensitive)
    and same-as-title entries are dropped; order kept."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else _ALIAS_SPLIT.split(str(value))
    seen = {norm_name(title)} if title else set()
    out = []
    for a in items:
        a = " ".join(str(a or "").split()).strip(" ,.")
        k = norm_name(a)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(a)
    return out


def norm_name(text):
    """A title/alias reduced to its words: case and punctuation don't count."""
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "").replace("\u2019", "")))


def note_names(n):
    """[title, *aliases] of a note row."""
    return [n.get("title") or ""] + list(n.get("aliases") or [])


def load_model():
    """Lazy, process-wide embedder (loading it costs ~1s; do it once)."""
    global _MODEL
    if _MODEL is None:
        import recall
        _MODEL = recall.load_model()
    return _MODEL


def embed_literal(title, body, model=None, aliases=None):
    """pgvector literal for a note's title (+ aliases) + body."""
    import recall
    model = model or load_model()
    return recall.vec_literal(model.encode([embed_text(title, body, aliases)])[0])


# ------------------------------------------------------------------- reads
LIST_COLS = "note_id, title, aliases, body, note_date, created_at, updated_at"


def list_notes(cur, order="updated", upcoming_only=False):
    """All notes. order: 'updated' (newest edit first), 'date' (note_date
    ascending, undated last), 'title'. upcoming_only: note_date >= today."""
    where = "WHERE note_date >= CURRENT_DATE" if upcoming_only else ""
    if order == "date":
        ob = "ORDER BY note_date ASC NULLS LAST, lower(title)"
    elif order == "title":
        ob = "ORDER BY lower(title)"
    else:
        ob = "ORDER BY updated_at DESC"
    cur.execute(f"SELECT {LIST_COLS} FROM notes {where} {ob}")
    return cur.fetchall()


def get_note(cur, note_id):
    cur.execute(f"SELECT {LIST_COLS} FROM notes WHERE note_id = %s", (note_id,))
    return cur.fetchone()


# Short/function words: they must not by themselves retrieve every note.
# A one-word find like "todo" / "weekly" / "list" is the point of keyword match.
_STOP = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been",
    "my", "me", "i", "we", "you", "it", "of", "and", "or", "to", "for",
    "in", "on", "at", "by", "from", "with", "about", "what", "when",
    "who", "where", "why", "how", "do", "does", "did", "please",
    "whats", "whos", "wheres", "hows", "tell", "give", "find", "show",
    "have", "has", "had", "any", "that", "this", "there", "his", "her",
    "their", "our", "your", "know", "need", "want", "get", "can",
    # meta-words when talking *about* notes: "what's on my groceries note"
    "note", "notes", "titled", "called", "named", "says", "say",
}


def _search_tokens(query):
    """Lowercased word tokens worth matching as substrings of title/body.
    Apostrophes are dropped ("what's" -> "whats", a stopword; "robby's" ->
    "robbys", which the plural stem and the trigram leg both handle)."""
    q = (query or "").lower().replace("\u2019", "'").replace("'", "")
    toks = re.findall(r"[a-z0-9]+", q)
    seen, out = set(), []
    for t in toks:
        if len(t) < 3 or t in _STOP or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def _like_pat(token):
    """ILIKE substring pattern; % and _ in the token are literal."""
    return "%" + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _token_variants(token):
    """A token and a simple plural stem so 'todos' still hits 'ToDo'."""
    vars_ = [token]
    if token.endswith("s") and len(token) > 4:
        vars_.append(token[:-1])
    return vars_


def _keyword_notes(conn, tokens):
    """Notes whose title or body contain every token (case-insensitive
    substring). One token ('todo') is enough; two tokens both must appear."""
    if not tokens:
        return []
    clauses, params = [], []
    for t in tokens:
        parts = []
        for v in _token_variants(t):
            parts.append("title ILIKE %s ESCAPE '\\'")
            parts.append("array_to_string(aliases, ' ') ILIKE %s ESCAPE '\\'")
            parts.append("body ILIKE %s ESCAPE '\\'")
            pat = _like_pat(v)
            params.extend([pat, pat, pat])
        clauses.append("(" + " OR ".join(parts) + ")")
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {LIST_COLS} FROM notes WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC",
            params)
        return [dict(r) for r in cur.fetchall()]


# Trigram similarity floor for a single query word vs a single title/body
# word. 'robbie' vs 'robby' = 0.44, 'todoo' vs 'todo' = 0.57, 'weekly' vs
# 'weekend' = 0.27 -- so 0.40 catches misspellings without pulling in cousins.
FUZZY_WORD_SIM = 0.40


def _fuzzy_notes(conn, tokens):
    """Notes where EVERY query token is trigram-close (pg_trgm) to some word
    in the title or body. Word-level, so 'Robbie' finds "Robby's phone number"
    and 'todoo' finds 'Weekly ToDo List'. Requires migrate_add_pg_trgm.sql;
    returns [] quietly if pg_trgm is absent."""
    if not tokens:
        return []
    # One EXISTS per token over the note's words (title + body, split on
    # non-alphanumerics -- apostrophes too, so "Robby's" yields 'robby').
    # Cheap: notes are a small table.
    # Each token is tried as spoken AND with a trailing 's' dropped, so
    # "robbies" (Whisper's spelling of Robby's) still reaches 'robby'.
    clause = """EXISTS (
        SELECT 1 FROM regexp_split_to_table(lower(n.title || ' ' || array_to_string(n.aliases, ' ') || ' ' || n.body),
                                            '[^a-z0-9]+') AS w
         WHERE w <> '' AND GREATEST(similarity(w, %s), similarity(w, %s)) >= %s)"""
    clauses = [clause] * len(tokens)
    params = []
    for t in tokens:
        stem = t[:-1] if len(t) > 3 and t.endswith("s") else t
        params.extend([t, stem, FUZZY_WORD_SIM])
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {LIST_COLS} FROM notes n WHERE "
                + " AND ".join(clauses)
                + " ORDER BY updated_at DESC",
                params)
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        conn.rollback()          # e.g. pg_trgm not installed: degrade to exact
        return []


def search_notes(conn, query, k=5, min_sim=0.30, model=None):
    """Find notes by word match, fuzzy word match, AND meaning.

    1. Keyword: every kept token appears in title or body (ILIKE substring, so
       'todo' hits 'Weekly ToDo List'). Always returned; not subject to min_sim.
    2. Fuzzy (pg_trgm): every token is trigram-close to a word in title/body,
       so 'Robbie' hits "Robby's phone number". Also always returned.
    3. Semantic hits above min_sim fill in the rest.
    """
    import recall
    tokens = _search_tokens(query)
    by_id = {}
    for r in _keyword_notes(conn, tokens):
        r["sim"] = 1.0
        r["word_match"] = True
        by_id[r["note_id"]] = r
    for r in _fuzzy_notes(conn, tokens):
        if r["note_id"] in by_id:
            continue
        r["sim"] = 0.9
        r["word_match"] = True
        r["fuzzy"] = True
        by_id[r["note_id"]] = r

    model = model or load_model()
    qlit = recall.vec_literal(model.encode([query])[0])
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT {LIST_COLS},
                       1 - (embedding <=> %s::vector) AS sim
                  FROM notes
                 WHERE embedding IS NOT NULL
                 ORDER BY embedding <=> %s::vector
                 LIMIT %s""",
            (qlit, qlit, max(k * 2, 10)))
        rows = cur.fetchall()
    for r in rows:
        row = dict(r)
        sim = float(row["sim"])
        existing = by_id.get(row["note_id"])
        if existing:
            existing["sim"] = max(float(existing["sim"]), sim)
            continue
        if sim < min_sim:
            continue
        by_id[row["note_id"]] = row

    # Word matches first (the find-by-one-word case), then by similarity.
    ranked = sorted(by_id.values(),
                    key=lambda r: (0 if r.get("word_match") else 1,
                                   -float(r["sim"])))
    return ranked[:k]


# ------------------------------------------------------------------ writes
def find_by_name(cur, name):
    """The note whose title or an alternate title is `name` (case and
    punctuation don't count), or None."""
    k = norm_name(name)
    if not k:
        return None
    cur.execute(f"SELECT {LIST_COLS} FROM notes")
    for r in cur.fetchall():
        if any(norm_name(nm) == k for nm in note_names(r)):
            return r
    return None


def name_taken(cur, names, exclude_id=None):
    """The first of `names` that is already another note's title or alternate
    title (case/punctuation-insensitive), with that note's title; else None."""
    want = {norm_name(x): x for x in names if norm_name(x)}
    if not want:
        return None
    cur.execute("SELECT note_id, title, aliases FROM notes WHERE note_id <> %s",
                (exclude_id if exclude_id is not None else -1,))
    for r in cur.fetchall():
        for nm in note_names(r):
            k = norm_name(nm)
            if k in want:
                return want[k], r["title"]
    return None


def _check_names(cur, title, aliases, exclude_id=None):
    """Refuse an alternate title that is already another note's title or
    alternate title, and a title that is another note's alternate title (a
    title that is another note's title is the UNIQUE index's job)."""
    for a in aliases:
        hit = name_taken(cur, [a], exclude_id)
        if hit:
            raise ValueError(f"“{a}” is already a title of the note “{hit[1]}”")
    hit = name_taken(cur, [title], exclude_id)
    if hit and norm_name(hit[1]) != norm_name(title):
        raise ValueError(f"“{title}” is already an alternate title of the note “{hit[1]}”")


def add_note(cur, title, body, note_date, model=None, aliases=None):
    """INSERT one note (embedding computed here). Returns note_id."""
    title, body = _title(title), _body(body)
    aliases = parse_aliases(aliases, title)
    _check_names(cur, title, aliases)
    cur.execute(
        """INSERT INTO notes (title, aliases, body, note_date, embedding)
           VALUES (%s, %s, %s, %s, %s::vector)
           RETURNING note_id""",
        (title, aliases, body, parse_date(note_date), embed_literal(title, body, model, aliases)))
    return cur.fetchone()["note_id"]


def update_note(cur, note_id, title, body, note_date, model=None, aliases=None):
    """UPDATE title/body/date and re-embed (title or body may have changed).
    aliases None keeps the note's alternate titles as they are (every caller
    that only edits the body); a list or text replaces them ('' clears)."""
    title, body = _title(title), _body(body)
    if aliases is None:
        cur.execute("SELECT aliases FROM notes WHERE note_id = %s", (note_id,))
        r = cur.fetchone()
        if not r:
            raise ValueError(f"note {note_id} not found")
        aliases = parse_aliases(r["aliases"], title)
    else:
        aliases = parse_aliases(aliases, title)
        _check_names(cur, title, aliases, exclude_id=note_id)
    cur.execute(
        """UPDATE notes
              SET title = %s, aliases = %s, body = %s, note_date = %s,
                  embedding = %s::vector, updated_at = now()
            WHERE note_id = %s""",
        (title, aliases, body, parse_date(note_date), embed_literal(title, body, model, aliases),
         note_id))
    if cur.rowcount != 1:
        raise ValueError(f"note {note_id} not found")


def add_alias(cur, note_id, alias, model=None):
    """Add one alternate title to a note (voice: "add an alternate title").
    Returns the clean alias, or None when the note already has that name."""
    n = get_note(cur, note_id)
    if not n:
        raise ValueError(f"note {note_id} not found")
    clean = parse_aliases([alias])
    if not clean:
        raise ValueError("the alternate title is blank")
    have = {norm_name(x) for x in note_names(n)}
    if norm_name(clean[0]) in have:
        return None
    update_note(cur, note_id, n["title"], n["body"], n["note_date"], model=model,
                aliases=list(n.get("aliases") or []) + clean)
    return clean[0]


def delete_note(cur, note_id):
    cur.execute("DELETE FROM notes WHERE note_id = %s", (note_id,))
    if cur.rowcount != 1:
        raise ValueError(f"note {note_id} not found")


def reembed_all(cur, model=None):
    """Re-embed every note (after a model change). Returns count."""
    model = model or load_model()
    cur.execute("SELECT note_id, title, aliases, body FROM notes ORDER BY note_id")
    rows = cur.fetchall()
    for r in rows:
        cur.execute("UPDATE notes SET embedding = %s::vector WHERE note_id = %s",
                    (embed_literal(r["title"], r["body"], model, r.get("aliases")), r["note_id"]))
    return len(rows)
