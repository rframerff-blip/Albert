"""list_catalog.py -- "List my <anything>" for Albert (2026-12-05).

A whitelist catalog of list sources, a deterministic resolver, and a Qwen
fallback that may only *pick a catalog key* (JSON), never write SQL.

    parse_list_request(text)   -> the noun phrase of "list my <X>", or None
    resolve(noun)              -> a Target (a registry source or a note group), or None
    resolve_qwen(noun)         -> Qwen's pick, validated against the catalog, or None
    fuzzy_notes(noun)          -> note titles that look like the noun (last resort)
    fetch(target)              -> {"title","label","items":[{"name",...}],"total"}
    page_speech(listing, off)  -> what Albert says for one page of ten

Every query is a fixed, parameterised SELECT run as the read-only role
ask_readonly (default_transaction_read_only=on, statement_timeout). Sources the
older handlers already answer (notes, labs, email, meds, stocks, orders,
routines, exercises, workouts) are marked owned=True: the early hook leaves
them alone so those commands behave exactly as before.

Learned synonyms: when Qwen maps a noun (e.g. "suppliers" -> vendors) the pair
is appended to ~/voice/logs/list_synonyms.jsonl as a suggestion. list_learner.py
(a systemd --user timer, in quiet time) auto-approves a word that passed strict
checks into ~/.config/hippocampus/list_synonyms_learned.json; the curated
config/list_synonyms.json (in git) is merged with it. Both are re-read when
their mtime changes (no restart). See `python list_catalog.py --help`.
"""
import datetime
import difflib
import json
import os
import re
import sys
import time
import albert_settings

DB_NAME = albert_settings.hippo_db()
READONLY_USER = "ask_readonly"
STATEMENT_TIMEOUT_MS = 5000
ROW_CAP = 500
PAGE = 10
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
QWEN_TIMEOUT_S = 25
HERE = os.path.dirname(os.path.abspath(__file__))
SYNONYM_FILE = os.path.join(HERE, "config", "list_synonyms.json")
# Learned synonyms live OUTSIDE git (they change on their own and are personal
# vocabulary): ~/.config/hippocampus/list_synonyms_learned.json. Not secrets.env.
LEARNED_FILE = os.path.expanduser(os.environ.get("ALBERT_LIST_LEARNED",
                                                 "~/.config/hippocampus/list_synonyms_learned.json"))
SUGGESTION_LOG = os.path.expanduser(os.environ.get("ALBERT_LIST_SYNONYM_LOG",
                                                   "~/voice/logs/list_synonyms.jsonl"))

PRIVATE_TITLE = re.compile(
    r"password|passcode|passphrase|\bpin\b|\bssn\b|social security|"
    r"account number|routing number|\bcvv\b|login", re.I)

# ------------------------------------------------------------------ parsing
# "list my vendors", plus the STT mishearings of "list" seen in the logs
# (least, lists, liszt, lest, lyst, list's) and of "my" (by, buy, bye, mai).
_PRE = (r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
        r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?")
_VERB = (r"(?:list|lists|list's|listed|least|liszt|lest|lyst|show(?:\s+me)?|read(?:\s+me)?"
         r"|give\s+me|tell\s+me|name)")
_OWNER = r"(?:my|mine|by|buy|bye|mai|me\s+my|all\s+my|me\s+all\s+my|the|all\s+the)"
_NOUN = r"(?P<noun>[a-z0-9][a-z0-9'&\- ]{0,60}?)"
_POST = r"(?:[\s,]+(?:please|for\s+me|sir|now))*[\s,.!?]*$"
_LIST_REQ = re.compile(
    _PRE + _VERB + r"\s+(?:out\s+)?(?:all\s+(?:of\s+)?|each\s+of\s+|every\s+one\s+of\s+)?"
    + _OWNER + r"\s+" + _NOUN + _POST, re.I)
_WHAT_REQ = re.compile(
    _PRE + r"(?:what\s+are\s+(?:all\s+)?my|what\s+(?:are\s+)?my\s+list\s+of)\s+" + _NOUN + _POST, re.I)
_TAIL_JUNK = re.compile(r"(?:[\s,]+(?:list|lists|names?|names\s+only|only|please))+$", re.I)


def _clean_noun(noun):
    n = re.sub(r"\s+", " ", (noun or "").lower()).strip(" ,.'-")
    n = re.sub(r"\bplay[\s-]+list", "playlist", n)
    n = re.sub(r"^(?:list\s+of|the)\s+", "", n)
    # "vendor list" / "vendors, names only" -> "vendor(s)"; a longer name that
    # ends in "list" ("weekly to do list") is a note's title: keep it whole.
    cut = _TAIL_JUNK.sub("", n).strip(" ,.'-")
    if cut != n and re.search(r"\blists?$", n) and len(cut.split()) > 1:
        cut = n
    return cut or None


def parse_list_request(text):
    """The noun phrase of a 'list my <X>' request, lower-cased, or None."""
    t = (text or "").strip()
    for rx in (_LIST_REQ, _WHAT_REQ):
        m = rx.match(t)
        if m:
            return _clean_noun(m.group("noun"))
    return None


def singular(word):
    w = (word or "").lower().strip()
    if len(w) <= 3:
        return w
    for suf, rep in (("ies", "y"), ("sses", "ss"), ("xes", "x"), ("ches", "ch"), ("shes", "sh")):
        if w.endswith(suf):
            return w[: -len(suf)] + rep
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def norm_noun(noun):
    """'Play-lists' -> 'playlist'; 'lab reports' -> 'lab report' (last word singular)."""
    n = re.sub(r"\bplay[\s-]+list", "playlist", (noun or "").lower())
    n = re.sub(r"[^a-z0-9& ]+", " ", n)
    words = n.split()
    if not words:
        return ""
    words[-1] = singular(words[-1])
    return " ".join(words)


# ------------------------------------------------------------------ registry
# Whitelist of sources. Each SQL is fixed; "{filter}" becomes "" or
# "AND <filter_col> ILIKE %s" with the value escaped. No other text from the
# request or from Qwen ever reaches SQL.
SOURCES = {
    "vendors": {
        "label": "vendors", "one": "vendor", "names": ["vendor", "vendor list"], "owned": False,
        "desc": "suppliers and sellers the purchasing system buys from (name, city, category)",
        "sql": ("SELECT v.name, NULLIF(btrim(v.city), '') AS city, t.name AS category "
                "FROM vendors v LEFT JOIN purchase_type t ON t.type_id = v.category_id "
                "WHERE coalesce(v.active, true) {filter} ORDER BY lower(v.name)"),
        "filter_col": "v.name"},
    "receipts": {
        "label": "receipts", "one": "receipt", "names": ["receipt"], "owned": False,
        "desc": "scanned purchase receipts (merchant, date, total)",
        "sql": ("SELECT merchant_name AS name, transaction_date::text AS date, "
                "btrim(coalesce(total_amount::text, '') || ' ' || coalesce(currency, '')) AS amount "
                "FROM receipts WHERE true {filter} ORDER BY transaction_date DESC NULLS LAST, 1"),
        "filter_col": "merchant_name"},
    "purchase_types": {
        "label": "purchase categories", "one": "purchase category", "owned": False,
        "names": ["purchase type", "purchase category", "order type", "order category",
                  "vendor category", "vendor type"],
        "desc": "categories of things bought (purchase types)",
        "sql": "SELECT name FROM purchase_type WHERE coalesce(active, true) {filter} ORDER BY sort_order, lower(name)",
        "filter_col": "name"},
    "documents": {
        "label": "documents", "one": "document", "names": ["document", "general document"], "owned": False,
        "desc": "general documents that were uploaded (title)",
        "sql": "SELECT title AS name FROM general_documents WHERE true {filter} ORDER BY lower(title)",
        "filter_col": "title"},
    "marketplace_replies": {
        "label": "vendor replies", "one": "vendor reply", "owned": False,
        "names": ["vendor reply", "marketplace reply", "reply", "quote", "vendor quote"],
        "desc": "replies and quotes from vendors to marketplace requests (vendor, city, status)",
        "sql": ("SELECT vendor_name AS name, NULLIF(btrim(city), '') AS city, status "
                "FROM marketplace_replies WHERE true {filter} ORDER BY received_at DESC NULLS LAST"),
        "filter_col": "vendor_name"},
    # Owned: older handlers answer these words first. Qwen may still map an
    # unknown noun to them (e.g. "my supplements" -> drugs) after a miss.
    "routines": {
        "label": "routines", "one": "routine", "names": ["routine", "workout routine"], "owned": True,
        "desc": "workout routines",
        "sql": "SELECT name FROM routines WHERE true {filter} ORDER BY lower(name)", "filter_col": "name"},
    "exercises": {
        "label": "exercises", "one": "exercise", "names": ["exercise"], "owned": True,
        "desc": "exercises used in workout routines",
        "sql": "SELECT name FROM exercises WHERE true {filter} ORDER BY lower(name)", "filter_col": "name"},
    "drugs": {
        "label": "drugs", "one": "drug", "owned": True,
        "names": ["drug", "med", "medication", "medicine", "masterlist", "drug list"],
        "desc": "drug masterlist: medications, supplements, peptides (name, class)",
        "sql": ("SELECT name, NULLIF(btrim(classification), '') AS category FROM drugs "
                "WHERE true {filter} ORDER BY lower(name)"), "filter_col": "name"},
    "workouts": {
        "label": "workouts", "one": "workout", "names": ["workout", "workout log"], "owned": True,
        "desc": "logged workouts (date, routine)",
        "sql": ("SELECT w.workout_date::text AS name, r.name AS routine FROM workout_logs w "
                "LEFT JOIN routines r ON r.routine_id = w.routine_id WHERE true {filter} "
                "ORDER BY w.workout_date DESC"), "filter_col": "r.name"},
    "orders": {
        "label": "orders", "one": "order", "names": ["order", "purchase order", "purchase"], "owned": True,
        "desc": "purchase orders (item, status)",
        "sql": ("SELECT item_name AS name, status FROM purchase_orders WHERE true {filter} "
                "ORDER BY created_at DESC NULLS LAST"), "filter_col": "item_name"},
}

# Words the older handlers own outright (never claimed early; a miss on a
# phrase starting with them is left to the old flow, too).
OWNED_HEADS = {"note", "node", "knot", "not", "lab", "lap", "laboratory", "email", "e-mail", "mail",
               "message", "inbox", "med", "medication", "medicine", "drug", "stock", "share",
               "holding", "portfolio", "order", "purchase", "routine", "exercise", "workout",
               "reading", "result", "command", "news", "song", "music"}
# Existing lists named in the "your lists are" reply, ahead of the registry.
EXISTING_LISTS = ["notes", "lab reports", "email", "meds", "stocks", "orders"]
_FILLER = re.compile(r"\b(?:list|lists|to\s+do|todo|about|from|in|on|for|with|that|this|last|next|first|since|before|after|"
                     r"today|yesterday|week|month|year|where|which|who|when|and|or|by)\b", re.I)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_learned():
    """The learned file as {'synonyms': {}, 'blocked': [], 'meta': {}} (missing keys filled)."""
    d = _read_json(LEARNED_FILE)
    return {"synonyms": dict(d.get("synonyms") or {}), "blocked": list(d.get("blocked") or []),
            "meta": dict(d.get("meta") or {})}


def write_learned(data):
    """Atomic replace, so a reader (Albert) never sees half a file."""
    os.makedirs(os.path.dirname(LEARNED_FILE), exist_ok=True)
    tmp = LEARNED_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, LEARNED_FILE)


def _file_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


_SYN_CACHE = {"sig": None, "value": {}}


def load_synonyms():
    """Curated (config/list_synonyms.json, in git) + learned (outside git), minus
    blocked words, as {normalised noun: source key}. Cached on both files' mtimes,
    so a synonym the learner saves is live on the next request, no restart."""
    sig = (_file_sig(SYNONYM_FILE), _file_sig(LEARNED_FILE))
    if _SYN_CACHE["sig"] == sig:
        return _SYN_CACHE["value"]
    merged = {}
    curated = _read_json(SYNONYM_FILE)
    learned = read_learned()
    for src in (learned["synonyms"], curated.get("synonyms", {}) if isinstance(curated.get("synonyms"), dict) else {}):
        for k, v in src.items():                       # curated is applied last: it wins
            if isinstance(v, str) and v in SOURCES:
                merged[norm_noun(k)] = v
    for w in learned["blocked"]:
        merged.pop(norm_noun(w), None)
    _SYN_CACHE["sig"], _SYN_CACHE["value"] = sig, merged
    return merged


# ------------------------------------------------------------------ DB (read-only)
def _connect():
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(dbname=DB_NAME, user=READONLY_USER, row_factory=dict_row,
                           options=f"-c default_transaction_read_only=on "
                                   f"-c statement_timeout={STATEMENT_TIMEOUT_MS}")


def _query(sql, params=()):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchmany(ROW_CAP)


def note_titles():
    """[{note_id, title}] for every note whose title is not credential-like."""
    rows = _query("SELECT note_id, title FROM notes ORDER BY note_id")
    return [r for r in rows if r.get("title") and not PRIVATE_TITLE.search(r["title"])]


_GROUP_TITLE = re.compile(r"^\s*(?P<w>[A-Za-z][A-Za-z'\-]*)\b[\s:,.\-\u2013\u2014]*(?P<rest>.*)$")


def note_groups(notes):
    """{'playlist': [{'note_id', 'title', 'name'}...]} by a title's first word.

    'Play list X' / 'Play-list X' count as 'playlist'. 'name' is the title
    without that word (the canonical name, e.g. 'Chill Mix')."""
    groups = {}
    for n in notes:
        title = re.sub(r"^(\s*)play[\s-]+list", r"\1Playlist", n["title"], flags=re.I)
        m = _GROUP_TITLE.match(title)
        if not m or not m.group("rest").strip():
            continue
        key = singular(m.group("w").lower())
        if len(key) < 3:
            continue
        groups.setdefault(key, []).append({"note_id": n["note_id"], "title": n["title"],
                                           "name": m.group("rest").strip()})
    for items in groups.values():
        items.sort(key=lambda i: i["name"].lower())
    return groups


# ------------------------------------------------------------------ resolve
class Target(dict):
    """{'kind': 'source'|'notes', 'key', 'label', 'one', 'contains', 'via'}"""


def _plural(word):
    if word.endswith("y") and not word.endswith(("ay", "ey", "oy", "uy")):
        return word[:-1] + "ies"
    if word.endswith(("s", "x", "ch", "sh")):
        return word + "es"
    return word + "s"


def _source_target(key, via, contains=""):
    src = SOURCES[key]
    return Target(kind="source", key=key, label=src["label"], one=src["one"],
                  contains=contains or "", via=via)


def _group_target(key, via):
    return Target(kind="notes", key=key, label=_plural(key), one=key, contains="", via=via)


def resolve(noun, notes=None, synonyms=None, include_owned=False):
    """Deterministic: registry names, approved synonyms, note title groups.

    Owned sources resolve only with include_owned=True (the early hook passes
    False so the older handlers keep those words)."""
    n = norm_noun(noun)
    if not n:
        return None
    synonyms = load_synonyms() if synonyms is None else synonyms
    for key, src in SOURCES.items():
        names = {norm_noun(src["label"]), norm_noun(key.replace("_", " ")), *map(norm_noun, src["names"])}
        if n in names:
            return _source_target(key, "registry") if (include_owned or not src["owned"]) else None
    if n in synonyms:
        key = synonyms[n]
        if include_owned or not SOURCES[key]["owned"]:
            return _source_target(key, "synonym")
        return None
    if n.split()[0] in OWNED_HEADS:
        return None
    if " " not in n:
        if notes is None:
            notes = note_titles()
        groups = note_groups(notes)
        items = groups.get(n)
        plural_said = singular((noun or "").lower().split()[-1]) != (noun or "").lower().split()[-1]
        # "list my playlists" (plural) -> the group even if it has one note;
        # a bare word ("list my john") needs at least two notes.
        if items and (plural_said or len(items) >= 2):
            return _group_target(n, "notes")
    return None


def catalog(notes=None):
    """[(key, description)] offered to Qwen: registry + note groups of 2+."""
    out = [(k, s["desc"]) for k, s in SOURCES.items()]
    if notes is None:
        notes = note_titles()
    for g, items in sorted(note_groups(notes).items()):
        if len(items) >= 2:
            out.append((f"notes:{g}", f"notes titled '{g.title()} ...' ({len(items)} notes)"))
    return out


def validate_choice(raw, noun, cat_keys):
    """Qwen's JSON -> (key, contains) or None. Anything off-catalog is dropped."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    key = str(data.get("source") or "").strip()
    if not key or key.lower() == "none" or key not in cat_keys:
        return None
    contains = str(data.get("contains") or "").strip().lower()
    # A filter must be words the user actually said, and not the thing itself.
    said = (noun or "").lower()
    if (not contains or len(contains) > 40 or not re.fullmatch(r"[a-z0-9&' \-]+", contains)
            or contains not in said or norm_noun(contains) == norm_noun(said)
            or singular(contains) in {singular(w) for w in said.split()[-1:]}):
        contains = ""
    return key, contains


QWEN_SYSTEM = (
    "You map the thing in a spoken request 'list my <thing>' to ONE data source from the catalog. "
    "Reply with JSON only: {\"source\": \"<catalog key or none>\", \"contains\": \"<extra filter word the "
    "user said, or empty>\"}. Use a key exactly as written. Answer none unless the thing clearly means "
    "that source (synonyms are fine, e.g. sellers -> vendors). Never invent a key.")


def resolve_qwen(noun, notes=None, client=None, model=None):
    """Ask Qwen to pick a catalog key. Returns (Target, ms) or (None, ms)."""
    t0 = time.perf_counter()
    if notes is None:
        notes = note_titles()
    cat = catalog(notes)
    keys = {k for k, _ in cat}
    if client is None:
        import ollama
        client = ollama.Client(host=OLLAMA_HOST, timeout=QWEN_TIMEOUT_S)
    user = "Catalog:\n" + "\n".join(f"- {k}: {d}" for k, d in cat) + f"\n\nThing: {noun}"
    try:
        resp = client.chat(model=model or os.environ.get("ALBERT_MODEL", "qwen3.6:35b"),
                           messages=[{"role": "system", "content": QWEN_SYSTEM},
                                     {"role": "user", "content": user}],
                           format="json", think=False,
                           options={"temperature": 0, "num_predict": 60})
        msg = resp["message"] if isinstance(resp, dict) else resp.message
        raw = msg["content"] if isinstance(msg, dict) else msg.content
    except Exception:                                   # noqa: BLE001 -- Qwen down: just a miss
        return None, round((time.perf_counter() - t0) * 1000)
    ms = round((time.perf_counter() - t0) * 1000)
    choice = validate_choice(raw, noun, keys)
    if not choice:
        return None, ms
    key, contains = choice
    if key.startswith("notes:"):
        t = _group_target(key.split(":", 1)[1], "qwen")
    else:
        t = _source_target(key, "qwen", contains)
    return t, ms


def fuzzy_notes(noun, notes=None):
    """Last resort: note titles containing (or close to) the noun's words."""
    n = norm_noun(noun)
    if not n:
        return []
    if notes is None:
        notes = note_titles()
    words = [w for w in n.split() if len(w) >= 3]
    hits = []
    for note in notes:
        tw = [singular(w) for w in re.findall(r"[a-z0-9]+", note["title"].lower())]
        if words and all(any(w == x or difflib.SequenceMatcher(None, w, x).ratio() >= 0.85 for x in tw)
                         for w in words):
            hits.append({"note_id": note["note_id"], "title": note["title"], "name": note["title"]})
    hits.sort(key=lambda i: i["name"].lower())
    return hits


def log_suggestion(noun, target, ms=None, path=None):
    """Append a Qwen mapping to the suggestion log (best effort)."""
    path = path or SUGGESTION_LOG
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": datetime.datetime.now().isoformat(timespec="seconds"),
                                 "noun": noun, "norm": norm_noun(noun), "kind": target["kind"],
                                 "source": target["key"], "contains": target.get("contains", ""),
                                 "via": target.get("via"), "ms": ms}) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ fetch + speech
def _like(v):
    return "%" + v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def fetch(target, notes=None):
    """Run the target's fixed SELECT (read-only) -> listing dict."""
    if target["kind"] == "notes":
        if notes is None:
            notes = note_titles()
        items = [{"name": i["name"], "note_id": i["note_id"], "title": i["title"]}
                 for i in note_groups(notes).get(target["key"], [])]
    elif target["kind"] == "fuzzy":
        items = list(target.get("items") or [])
    else:
        src = SOURCES[target["key"]]
        contains = target.get("contains") or ""
        if contains:
            sql = src["sql"].format(filter=f"AND {src['filter_col']} ILIKE %s")
            rows = _query(sql, (_like(contains),))
        else:
            rows = _query(src["sql"].format(filter=""))
        items = [{k: ("" if v is None else str(v)) for k, v in r.items()} for r in rows]
    label = target["label"]
    if target.get("contains"):
        label = f"{label} matching {target['contains']}"
    return {"key": target["key"], "kind": target["kind"], "label": label, "one": target.get("one", ""),
            "items": items, "total": len(items), "via": target.get("via")}


def item_line(item):
    extra = [v for k, v in item.items() if k not in ("name", "note_id", "title") and v]
    return ", ".join([item.get("name") or "(no name)"] + extra)


def page_speech(listing, offset=0, size=PAGE):
    """(speech, display, page_items) for one page."""
    items, total, label = listing["items"], listing["total"], listing["label"]
    if not total:
        s = f"You don't have any {label} yet."
        return s, s, []
    offset = max(0, min(offset, ((total - 1) // size) * size))
    page = items[offset: offset + size]
    joined = "; ".join(item_line(i) for i in page)
    noun = listing.get("one") if total == 1 and listing.get("one") else label
    if total <= size:
        speech = f"You have {total} {noun}: {joined}."
        head = f"Your {label} ({total}):"
    else:
        a, b = offset + 1, offset + len(page)
        lead = f"You have {total} {label}. {a} to {b}" if offset == 0 else f"{label.capitalize()} {a} to {b} of {total}"
        more = " Say next for more." if b < total else " That's the last of them."
        speech = f"{lead}: {joined}.{more}"
        head = f"Your {label}, {a} to {b} of {total}:"
    display = head + "\n" + "\n".join(f"{offset + i + 1}. {item_line(it)}" for i, it in enumerate(page))
    return speech, display, page


def available_lists(notes=None):
    names = list(EXISTING_LISTS)
    for k, s in SOURCES.items():
        if s["label"] not in names and not (s["owned"] and k in ("orders", "drugs")):
            names.append(s["label"])
    try:
        groups = note_groups(note_titles() if notes is None else notes)
    except Exception:                                   # noqa: BLE001
        groups = {}
    for g, items in sorted(groups.items()):
        if len(items) >= 3 and _plural(g) not in names:
            names.append(_plural(g))
    return names


def miss_candidate(noun):
    """True when a declined 'list my <noun>' should try Qwen / fuzzy notes."""
    n = norm_noun(noun)
    if not n or len(n.split()) > 4 or _FILLER.search(n) or re.search(r"\d", n):
        return False
    return n.split()[0] not in OWNED_HEADS and not PRIVATE_TITLE.search(noun)


def _english_list(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def unknown_reply(noun, notes=None):
    return f"I don't have a list called {noun}. I can list your {_english_list(available_lists(notes))}."


# ------------------------------------------------------------------ CLI
USAGE = """list_catalog.py -- the "List my <anything>" catalog
  python list_catalog.py "list my vendors"      show how a request resolves and print the list
  python list_catalog.py --suggestions          learned / pending / blocked words and why
  python list_catalog.py --learn [--dry-run]    run the shortcut learner now (dry run saves nothing)
  python list_catalog.py --undo <word>          remove a learned word and never re-learn it
  python list_catalog.py --approve <word> <source>   approve a word by hand (saved to the learned file)
"""


def _cli(argv):
    import list_learner
    if argv[:1] == ["--suggestions"]:
        return list_learner.print_suggestions()
    if argv[:1] == ["--learn"]:
        return list_learner.main(["--force"] + argv[1:])
    if argv[:1] == ["--undo"] and len(argv) == 2:
        return list_learner.undo(argv[1])
    if argv[:1] == ["--approve"] and len(argv) == 3:
        return list_learner.approve_manual(argv[1], argv[2])
    if argv[:1] in (["-h"], ["--help"], []):
        print(USAGE)
        return 0
    noun = parse_list_request(" ".join(argv)) or " ".join(argv)
    t = resolve(noun, include_owned=True)
    print(json.dumps({"noun": noun, "target": t}, indent=2))
    if t:
        print(page_speech(fetch(t))[1])
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
