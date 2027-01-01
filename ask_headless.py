#!/usr/bin/env python3
"""ask_headless.py -- Albert's Ask: question in, answer out, nobody clicking.

The Ask screen (blueprints/ask.py) is human-in-the-loop by design: it shows
cache candidates, you accept one, maybe fill parameters, then it runs; on a
miss it escalates to Claude/Grok and you validate before anything is saved.
Voice cannot click. This module is the policy that decides what Albert may
answer WITHOUT a human, built on the same AskEngine -- no second Ask.

Policy (v1, see voice_spec.md section 4 and DESIGN_DECISIONS.md section 10c):

  0. ROUTE by the first words.  "Ask Claude ..." / "Ask Grok ..." go straight
     to that model with no local retrieval (Ask's AI mode, already headless).
     "Albert, ..." or no name at all is the local path below.
  1. NOTES first.  A word match or close-spelling match (pg_trgm) on a note is
     the author's own curated fact -> answer from it verbatim.
  2. CACHE next.  The best cached_queries entry at or above ALBERT_MIN_SIM
     (0.60; the screen's floor is 0.45 because a human is the safety net
     there).  'answer' entries are read back.  'sql' entries run read-only
     when they have no parameters, or ONE text parameter that the question
     itself names (an analyte or a drug on the masterlist).  Schema drift
     invalidates, same as the screen.
  3. SEMANTIC note above NOTE_MIN_SIM as a last local resort.
  4. MISS.  Default: decline and say so -- validate it once on the Ask screen
     and voice has it forever (that is the cache's whole economic model).
     ALBERT_ON_MISS=escalate instead asks Claude/Grok, speaks the reply marked
     UNVERIFIED, and never caches it.

Never spoken: notes whose title looks like a credential (PRIVATE_TITLE).
Nothing here writes to the database except cached_queries.use_count.

CLI:  python ask_headless.py "what is Robby's phone number"
      python ask_headless.py --json "ask claude what causes muscle cramps"
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ALBERT_MIN_SIM = float(os.environ.get("ALBERT_MIN_SIM", "0.60"))
NOTE_MIN_SIM = float(os.environ.get("ALBERT_NOTE_MIN_SIM", "0.50"))
ON_MISS = os.environ.get("ALBERT_ON_MISS", "decline").lower()   # decline | escalate
MAX_SPOKEN = 8                     # rows read aloud before "...and N more"
ASSISTANT_NAME = os.environ.get("ALBERT_NAME", "Albert")

# Titles that must never be read aloud, on any client, in any room.
PRIVATE_TITLE = re.compile(
    r"password|passcode|passphrase|\bpin\b|\bssn\b|social security|"
    r"account number|routing number|\bcvv\b|login", re.I)

DECLINE_TEXT = ("I don't have a verified answer for that yet. "
                "Ask it once on the Ask screen and I'll know it next time.")
PRIVATE_TEXT = "That note is private. I won't read it aloud; open it on screen."

# ----------------------------------------------------------------- routing
# First words pick the brain.  Code decides this, not the LLM (design rule 1).
_NAME_RE = re.compile(rf"^\s*(?:hey|hi|ok|okay)?[\s,]*{re.escape(ASSISTANT_NAME)}\b[\s,.:!?]*", re.I)
# Claude as Whisper hears it ("clod", "plod", "cloud"...), and Anthropic, the
# name that is hard to mishear ("an thropic", "and tropic", "enthropic",
# "anthropic's"). Only ever tested right after ask/use at the sentence start.
_CLAUDE_WHO = (r"(?:claude|claud|clawed|clawd|clode|clod|klod|klaud|plod|plaud|cloud|"
               r"(?:an|and|en|in)[\s\-]*th?ropic(?:'?s)?)")
# Grok as Whisper hears it. Same rule: only right after ask/use at the start.
_GROK_WHO = (r"(?:grok(?:'?s)?|grock|groc|grog|groke|growk|gronk|grawk|"
             r"rock|brock|croc|crock|rocky)(?:'s)?")
_ASK_RE = re.compile(
    r"^\s*(?:hey|hi|ok|okay)?[\s,]*"
    rf"(?:{re.escape(ASSISTANT_NAME)}[\s,.:!]*)?"                       # "Albert, ask Claude ..."
    r"(?:(?:can|could|would|will)\s+you\s+|please\s+|go\s+)?(?:please\s+)?"
    # "asked" and the comma in "Ask, Slack," are how Whisper hears it.
    # "use" works like "ask" for Claude/Anthropic, Grok and Grok Slack, but
    # not for bare "slack" (route() checks): "use slack for that" stays a
    # sentence. "Use rock salt ..." does go to Grok (accepted 2026-09-27).
    rf"(?P<verb>ask(?:ed|ing)?|use)[\s,.:]+(?P<who>{_GROK_WHO}[\s\-]*slacks?|slack[\s\-]*{_GROK_WHO}|"
    rf"{_CLAUDE_WHO}|{_GROK_WHO}|slack)\b"
    r"(?:\s+with\s+a\s+g)?"                                             # "Grok with a G"
    r"(?P<ctx>\s+(?:about|with|using|from)\s+my\s+"
    r"(?:data|labs|lab\s+results|notes|records|history|context|information|info|"
    r"stocks|portfolio|holdings|investments|robinhood|account))?"
    r"[\s,.:!?]*", re.I)
# "Albert, Slack, ..." with no "ask". The name is required: a sentence that
# merely starts with "Slack" ("Slack is down") is a question for Albert.
_SLACK_BARE = re.compile(
    r"^\s*(?:hey|hi|ok|okay)?[\s,]*"
    rf"{re.escape(ASSISTANT_NAME)}[\s,.:!]+"
    r"(?:grok[\s\-]*slack|slack)[,.:!]+\s*", re.I)


def route(text):
    """-> (backend, question, with_context)
    backend: 'albert' | 'claude' | 'grok' | 'grokslack'.  with_context only
    matters for the cloud backends: True when the user said 'ask Claude about
    my labs ...'. Personal data leaves the box only on that explicit phrasing.
    'Ask Grok Slack' (or 'Ask Slack') posts to #albert-to-albert and waits;
    'Ask Grok' stays on the xAI API."""
    t = (text or "").strip()
    m = _ASK_RE.match(t)
    claude = bool(m) and re.fullmatch(_CLAUDE_WHO, m.group("who"), re.I) is not None
    if m and m.group("verb").lower() == "use" and m.group("who").lower() == "slack":
        m = None                                         # "use slack for that": not a route
    if m:
        q = t[m.end():].strip()                          # "" when they stopped at the name
        if m.group("verb").lower() == "use":
            q = re.sub(r"^(?:to|for)\s+", "", q, flags=re.I)   # "use Grok to research X" -> "research X"
        if re.match(r"(?:if|whether)\b", q, re.I):
            q = "I want to know " + q                    # "ask Claude if X is safe" -> a question, not a clause
        who = re.sub(r"[\s\-]+", " ", m.group("who").lower())
        if claude:
            who = "claude"                               # Claude, its mishearings, and Anthropic
        elif "slack" in who:
            who = "grokslack"                            # live web, via the Slack agent
        elif who[:2] in ("cl", "kl"):
            who = "claude"
        else:
            who = "grok"                                 # STT spellings collapse (croc/crock = Grok)
        return who, q, bool(m.group("ctx"))
    m = _SLACK_BARE.match(t)
    if m and t[m.end():].strip():
        return "grokslack", t[m.end():].strip(), False
    m = _NAME_RE.match(t)
    if m and t[m.end():].strip():
        t = t[m.end():].strip()
    return "albert", t, False


# ----------------------------------------------------------------- analytes
# Spoken / transcribed variants -> the token the cache templates use.
# Canonicalized BEFORE the cache search so "L D L" and "bad cholesterol"
# land on the same cached question.  Also the fill list for one-parameter
# templates ("what was my X over time" with X = test_name).
ANALYTES = {
    "LDL": ["l d l", "l.d.l.", "l.d.l", "ldl cholesterol", "bad cholesterol"],
    "HDL": ["h d l", "h.d.l.", "h.d.l", "hdl cholesterol", "good cholesterol"],
    "A1C": ["a 1 c", "a1c", "hba1c", "hemoglobin a1c", "hemoglobin a 1 c"],
    "triglycerides": ["triglyceride", "trigs"],
    "cholesterol": ["total cholesterol"],
    "testosterone": ["test levels", "t levels", "total testosterone"],
    "estradiol": ["e2", "e 2", "e-2", "estrogen"],
    "hematocrit": ["hct", "h c t"],
    "hemoglobin": ["hgb", "h g b"],
    "RBC": ["r b c", "red blood cells", "red blood cell count", "red cells"],
    "WBC": ["w b c", "white blood cells", "white blood cell count", "white cells"],
    "platelets": ["platelet count", "platelet"],
    "creatinine": [],
    "eGFR": ["e g f r", "gfr", "g f r"],
    "BUN": ["b u n", "blood urea nitrogen", "urea"],
    "ALT": ["a l t", "sgpt", "s g p t"],
    "AST": ["a s t", "sgot", "s g o t"],
    "PSA": ["p s a", "prostate specific antigen"],
    "TSH": ["t s h", "thyroid stimulating hormone"],
    "glucose": ["blood sugar", "fasting glucose"],
    "vitamin D": ["vitamin d", "d3", "25-hydroxy"],
    "ferritin": [],
    "iron": [],
    "sodium": [],
    "potassium": [],
}
_ALIAS_LIST = sorted(
    ((alias, canon) for canon, aliases in ANALYTES.items()
     for alias in aliases + [canon.lower()]),
    key=lambda p: -len(p[0]))


_FUZZY_TARGETS = sorted({canon.lower() for canon in ANALYTES if " " not in canon}
                        | {a for aliases in ANALYTES.values() for a in aliases if " " not in a and len(a) >= 5})


def _fuzzy_word(word):
    """'hematocrat' -> 'hematocrit': speech-to-text misspellings of analytes,
    difflib ratio >= 0.8 on words of 6+ letters. Returns None if no fix."""
    import difflib
    w = word.lower()
    if len(w) < 6 or w in _FUZZY_TARGETS:
        return None
    best = difflib.get_close_matches(w, _FUZZY_TARGETS, n=1, cutoff=0.8)
    return best[0] if best else None


def canonicalize(question):
    """Replace spoken/typed analyte variants with the canonical token, after
    repairing close misspellings of them."""
    q = re.sub(r"[A-Za-z]{6,}", lambda m: _fuzzy_word(m.group(0)) or m.group(0), question)
    for alias, canon in _ALIAS_LIST:
        q = re.sub(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", canon, q, flags=re.I)
    return q


def analytes_in(question):
    """Canonical analytes named in the (canonicalized) question, in order."""
    found = []
    for canon in ANALYTES:
        if re.search(rf"(?<![a-z0-9]){re.escape(canon)}(?![a-z0-9])", question, re.I):
            if canon not in found:
                found.append(canon)
    return found


# A question that wants ROWS (a data query), not a saved essay.
_WANTS_DATA = re.compile(
    r"\b(list|show|readings?|values?|levels?|results?|history|trend|by date|"
    r"over time|how many|when (?:was|did)|last \w+|latest|most recent)\b", re.I)

# "What's coming up" and its relatives -> the fixed upcoming-notes query.
_UPCOMING = re.compile(
    r"\b(coming up|upcoming|on my (?:calendar|schedule)|scheduled|"
    r"next appointment|(?:my |any )?appointments?\b|"
    r"what (?:do|have) i (?:got|have) (?:this|next|coming) (?:week|month)|"
    r"what'?s (?:this|next) (?:week|month)|anything (?:this|next) (?:week|month))", re.I)


# "List my notes" / "give me the headings of my notes" / "what notes do I
# have" -> the titles, alphabetically. A fixed query, not a search: there is no
# note to match, the request is about the collection. Optional "about X"
# narrows it to notes that match X.
_LIST_NOTES = re.compile(
    r"\b(?:"
    r"(?:list|give|read|show|tell|name|say)\b[^.?!]*\bnotes?\b[^.?!]*\b(?:heading|title|name)s?\b|"
    r"(?:heading|title|name)s?\s+(?:of|for|to)\s+(?:each of |all (?:of )?|every one of )?(?:my|the)\s+notes\b|"
    r"(?:list|show|read|give|tell|name)(?:\s+me)?(?:\s+out)?\s+(?:all\s+(?:of\s+)?|each\s+of\s+|every\s+)?(?:my|the)\s+notes\b|"
    r"what notes (?:do i have|have i got|are there|exist)|which notes do i have|what are (?:all )?my notes\b|"
    r"how many notes(?: do i have)?|do i have any notes|what(?:'s| is) in my notes\b"
    r")", re.I)
_NOTES_ABOUT = re.compile(r"\bnotes?\b[^.?!]*?\b(?:about|on|regarding|for|mentioning)\s+(.+?)[.?!]?\s*$", re.I)

# Stocks: Albert's own Robinhood line (portfolio_store). "How are my stocks
# doing", "what's my portfolio worth", "how is Nvidia doing", "how much cash
# do I have in Robinhood". The snapshot is refreshed when older than 15 min.
_STOCKS = re.compile(
    r"\b(?:stocks?|portfolio|holdings?|positions?|shares|investments?|robinhood|brokerage|stock price)\b", re.I)
# "How is Nvidia doing" names no stock word; it is a portfolio question only if
# the name is something we hold (checked against the latest snapshot).
_HOW_IS = re.compile(r"\bhow(?:'s| is| are| did| has)\s+(?:my\s+)?([A-Za-z][A-Za-z.&-]*(?:\s+[A-Za-z][A-Za-z.&-]*)?)\s+(?:doing|going|today|done|performing)\b", re.I)
_CASH = re.compile(r"\b(?:cash|buying power|uninvested)\b", re.I)

# "What am I taking" -> the fixed active-courses query, never the masterlist.
# The masterlist is every drug ever catalogued (27 rows); the courses are what
# is actually being taken (patient_medications.active). The embedding scores
# "list the drugs I'm taking" 0.7+ against "what drugs are in my masterlist",
# which is exactly the wrong answer spoken confidently.
_TAKING = re.compile(
    r"\b(?:am i (?:taking|on)|i'?m (?:taking|on)|i am (?:taking|on)|do i take|"
    r"currently taking|current(?:ly)? (?:on|meds|medications?|drugs|prescriptions)|"
    r"active (?:meds|medications?|drugs|courses)|"
    r"my (?:meds|medications?|medicines?|prescriptions|regimen)|"
    r"meds|medications?|medicines?|prescriptions|"
    r"what (?:drugs|pills) (?:am i|do i|i))\b", re.I)
# ...unless the question is explicitly about the catalogue.
_MASTERLIST = re.compile(r"\b(master\s?list|catalog(?:ue)?|all (?:the )?drugs (?:in|on) (?:the|my) (?:list|database))\b", re.I)
# Question words that are never a drug-name filter ("am I on a statin for my heart").
_NOT_A_DRUG = {"taking", "medications", "medication", "medicines", "medicine", "currently",
               "prescriptions", "active", "anything", "something", "supplements", "supplement",
               "peptides", "peptide", "steroids", "steroid", "vitamins", "vitamin", "morning",
                  "evening", "night", "daily", "weekly", "sleeping", "sleep", "pills", "tablet", "tablets",
                  "names", "please", "every", "whole", "entire", "complete", "things", "list"}


def _title_match(title, question):
    """True when every searchable word of the question appears in the title
    (substring, plural stem, or close spelling by difflib ratio >= 0.75)."""
    import difflib
    import note_store
    toks = note_store._search_tokens(question)
    if not toks:
        return False
    tl = (title or "").lower()
    words = re.findall(r"[a-z0-9]+", tl)
    for t in toks:
        stem = t[:-1] if len(t) > 3 and t.endswith("s") else t
        if t in tl or stem in tl:
            continue
        if any(difflib.SequenceMatcher(None, t, w).ratio() >= 0.75
               or difflib.SequenceMatcher(None, stem, w).ratio() >= 0.75 for w in words):
            continue
        return False
    return True


def _note_title_match(n, question):
    """_title_match against the note's title or any of its alternate titles
    (notes.aliases, 2026-11-25): "Short time for US Stock Market" names the
    note titled "Market Hours" when that is one of its aliases."""
    import note_store
    return any(_title_match(nm, question) for nm in note_store.note_names(n) if nm)


def _mask(question, analyte):
    """Replace the named analyte with a neutral token for shape comparison."""
    return re.sub(rf"(?<![a-z0-9]){re.escape(analyte)}(?![a-z0-9])", "X", question, flags=re.I)


# Shape masks for the other one-slot kinds. The slot value is whatever follows
# the verb/preposition to the end of the sentence ("last do pec deck" ->
# "last do X"), so two questions about different exercises compare equal.
_EXERCISE_TAIL = re.compile(
    r"^(?P<head>.*\b(?:do|did|done|doing|for|on|of|with|at)\s+(?:the\s+|my\s+|a\s+)?)"   # greedy: the LAST verb
    r"(?P<name>[a-z][a-z' -]{2,}?)\s*[?.!]*\s*$", re.I)
_ROUTINE_TAIL = re.compile(r"\b(routine|workout|program)\s+([a-z0-9]+)", re.I)


def _mask_kind(question, kind, name=None):
    """`name`: a known exercise mention to mask wherever it sits ("my heaviest
    pec deck set"); otherwise the tail after the last verb/preposition."""
    q = question.lower()
    if kind == "exercise":
        if name and name.lower() in q:
            return q.replace(name.lower(), "X")
        return _EXERCISE_TAIL.sub(lambda m: m.group("head") + "X", q)
    if kind == "routine":
        return _ROUTINE_TAIL.sub(r"\1 X", q)
    return q


def slot_kind(spec):
    """'analyte' | 'drug' | 'exercise' | 'routine' | 'period' | None for a param_spec."""
    names = [str((p or {}).get("name", "")).lower() for p in spec or []]
    if len(spec or []) == 2 and names == ["period_start", "period_end"]:
        return "period"
    if len(spec or []) != 1:
        return None
    hint = f"{spec[0].get('name', '')} {spec[0].get('meaning', '')}".lower()
    if re.search(r"routine", hint):
        return "routine"
    if re.search(r"exercise", hint):
        return "exercise"
    if re.search(r"test|analyte|marker|lab", hint):
        return "analyte"
    if re.search(r"drug|med|supplement|compound", hint):
        return "drug"
    return None


# Words that say "more than one thing": the question is a panel or a
# comparison even if only one of its markers is on the ANALYTES list
# ("testosterone and kidney markers").
_MULTI = re.compile(r"\b(and|with|plus|alongside|together|markers?|panel|"
                    r"compar\w*|versus|vs|ratio|both)\b", re.I)

_SQL_LITERAL = re.compile(r"test_name\s+ILIKE\s+'%?([^%']+)%?'", re.I)
_SQL_SLOT = re.compile(r"test_name\s+ILIKE\s+'%'\s*\|\|\s*%s", re.I)


def sql_targets(sql):
    """What a cached lab query is ABOUT: the set of canonical analytes named
    as literals in its test_name filters ('%testosterone%', '%creatinine%'),
    plus one "?" per fill-in slot. Literals that are not a known analyte
    ('bun', 'liver') count as their own target. Empty set -> not a per-analyte
    query (drugs, notes...), and this rule leaves it alone."""
    out = set()
    for lit in _SQL_LITERAL.findall(sql or ""):
        lit = lit.strip().lower()
        canon = next((c for a, c in _ALIAS_LIST if a == lit), None)
        out.add(canon or lit)
    if _SQL_SLOT.search(sql or ""):
        out.add("?")
    return out


_LAST_N = re.compile(r"\b(?:last|latest|most\s+recent|past|recent)\s+(\d{1,2})\b", re.I)
_WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12}
_LAST_W = re.compile(r"\b(?:last|latest|most\s+recent|past|recent)\s+("
                     + "|".join(_WORDNUM) + r")\b", re.I)


def requested_count(question):
    """'last 5 LDL readings' -> 5.  None when no count was asked for."""
    m = _LAST_N.search(question)
    if m:
        return max(1, int(m.group(1)))
    m = _LAST_W.search(question)
    if m:
        return _WORDNUM[m.group(1).lower()]
    return None


# ----------------------------------------------------------------- periods
_MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], 1)}
_PERIOD_WORDS = re.compile(
    r"\b(?:this|last|past|previous|current)\s+(?:month|week|year|(?:\d{1,2}|few|couple of)\s+(?:days|weeks|months))\b|"
    r"\btoday\b|\byesterday\b|\bso far this (?:month|week|year)\b|"
    r"\bin\s+(?:" + "|".join(_MONTHS) + r")\b(?:\s+\d{4})?|\bin\s+(?:20\d\d)\b", re.I)


def period_in(question, today=None):
    """(start, end) dates, end exclusive, for a period the question names.
    No period named -> all time. Never guesses a period the user did not say."""
    import calendar
    today = today or datetime.date.today()
    q = question.lower()
    m = _PERIOD_WORDS.search(q)
    if not m:
        return datetime.date(1900, 1, 1), today + datetime.timedelta(days=1)
    p = m.group(0)
    first = today.replace(day=1)

    def month_add(d, n):
        y, mo = divmod(d.month - 1 + n, 12)
        return d.replace(year=d.year + y, month=mo + 1, day=1)
    if p == "today":
        return today, today + datetime.timedelta(days=1)
    if p == "yesterday":
        return today - datetime.timedelta(days=1), today
    if re.search(r"this month|current month|so far this month", p):
        return first, month_add(first, 1)
    if re.search(r"(last|past|previous) month", p):
        return month_add(first, -1), first
    if re.search(r"this week|so far this week", p):
        start = today - datetime.timedelta(days=today.weekday())
        return start, start + datetime.timedelta(days=7)
    if re.search(r"(last|past|previous) week", p):
        start = today - datetime.timedelta(days=today.weekday() + 7)
        return start, start + datetime.timedelta(days=7)
    if re.search(r"this year|current year|so far this year", p):
        return today.replace(month=1, day=1), today.replace(month=1, day=1).replace(year=today.year + 1)
    if re.search(r"(last|past|previous) year", p):
        return today.replace(year=today.year - 1, month=1, day=1), today.replace(month=1, day=1)
    n = re.search(r"(\d{1,2}|few|couple of)\s+(days|weeks|months)", p)
    if n:
        k = {"few": 3, "couple of": 2}.get(n.group(1), None) or int(n.group(1))
        unit = n.group(2)
        if unit == "days":
            return today - datetime.timedelta(days=k), today + datetime.timedelta(days=1)
        if unit == "weeks":
            return today - datetime.timedelta(weeks=k), today + datetime.timedelta(days=1)
        return month_add(first, -k), today + datetime.timedelta(days=1)
    mo = re.search(r"in\s+([a-z]+)(?:\s+(\d{4}))?", p)
    if mo and mo.group(1) in _MONTHS:
        year = int(mo.group(2)) if mo.group(2) else today.year
        start = datetime.date(year, _MONTHS[mo.group(1)], 1)
        if not mo.group(2) and start > today:
            start = start.replace(year=year - 1)          # "in November" said in September = last November
        return start, month_add(start, 1)
    yr = re.search(r"in\s+(20\d\d)", p)
    if yr:
        y = int(yr.group(1))
        return datetime.date(y, 1, 1), datetime.date(y + 1, 1, 1)
    return datetime.date(1900, 1, 1), today + datetime.timedelta(days=1)


def say_period(question):
    """The period phrase as spoken, for the answer: 'this month', or ''."""
    m = _PERIOD_WORDS.search(question)
    return m.group(0) if m else ""


# ----------------------------------------------------------------- speech
def say_date(d, today=None):
    """'2026-09-02' -> 'September 2nd' (year only when not this year)."""
    if isinstance(d, str):
        try:
            d = datetime.date.fromisoformat(d[:10])
        except ValueError:
            return d
    if isinstance(d, datetime.datetime):
        d = d.date()
    if not isinstance(d, datetime.date):
        return str(d)
    today = today or datetime.date.today()
    n = d.day
    suf = "th" if 11 <= n <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    s = f"{d.strftime('%B')} {n}{suf}"
    if d.year != today.year:
        s += f", {d.year}"
    return s


def _val(row, *keys):
    for k in keys:
        v = row.get(k)
        if v not in (None, ""):
            return v
    return None


def _dedupe_rows(cols, rows, date_col, lab_like):
    """Spoken lists should not repeat themselves. Two cases:
    - the same row twice (a report loaded twice, or a join fan-out);
    - a lab reading restated in a second unit on the same date (105.0 mg/dL
      and 2.72 mmol/L are one LDL result). Keep one per (date, test), preferring
      the unit the report uses most, so a series is read in one unit.
    The screen still shows every row; this is for the ear."""
    if not rows:
        return rows
    if lab_like:
        from collections import Counter
        common = Counter((r.get("unit") or "").strip() for r in rows).most_common(1)[0][0]
        seen, out = {}, []
        for r in rows:
            key = (str(r.get(date_col)) if date_col else None, str(r.get("test_name") or "").strip().lower())
            unit = (r.get("unit") or "").strip()
            if key not in seen:
                seen[key] = len(out)
                out.append(r)
            elif unit == common and (out[seen[key]].get("unit") or "").strip() != common:
                out[seen[key]] = r                 # swap in the row with the usual unit
        return out
    seen, out = set(), []
    for r in rows:
        key = tuple(str(r.get(c)) for c in cols)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _drugs_to_speech(cols, rows, limit, truncated, names_only=False):
    """Drug rows for the ear. Two shapes:
    - courses (patient_medications: drug_name, dosage, ...): 'Vitamin D,
      one capsule a day.' One line per drug; a drug with two active courses is
      said once. Long descriptions are not read.
    - masterlist (drugs: name, classification, ...): 'Ibuprofen,
      non-prescription.' Name and class only -- the description and recommended
      dosage columns are paragraphs, and this is a list, not a lecture."""
    courses = "drug_name" in cols
    seen, kept = set(), []
    for r in rows:
        name = " ".join(str(_val(r, "drug_name", "name") or "").split())
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        kept.append((name, r))
    total = len(kept)
    shown = kept[:limit]
    if not kept:
        what = "medications" if courses else "drugs on the list"
        return "No rows.", [f"You have no {what}."]
    noun = "medication" if courses else "drug"
    sentences = [f"{'You are on' if courses else 'The list has'} {total} {noun}{'' if total == 1 else 's'}."]
    for name, r in shown:
        parts = [name]
        if names_only:
            pass
        elif courses:
            dose = " ".join(str(r.get("dosage") or "").split()).rstrip(".")
            if dose:
                parts.append(dose)
            if str(r.get("cycle_flag") or "").upper() == "Y" and r.get("end_date"):
                parts.append(f"cycle ends {say_date(r['end_date'])}")
            comment = " ".join(str(r.get("comment") or "").split()).rstrip(".")
            if comment:
                parts.append(comment[:120])
        else:
            cls = str(r.get("classification") or "").strip()
            if cls:
                parts.append(cls.lower())
        sentences.append(", ".join(parts) + ".")
    rest = total - len(shown)
    if rest > 0:
        sentences.append(f"And {rest} more{' at least' if truncated else ''}.")
    if names_only:
        display = "\n".join(name for name, _ in shown)
    else:
        display = "\n".join(" | ".join(f"{c}={r.get(c)}" for c in cols if r.get(c) not in (None, ""))
                            for _, r in shown)
    if rest > 0:
        display += f"\n... and {rest} more"
    return display, sentences


# "list ALL my drugs" / "every" / "the whole list" -> no spoken cap.
_ALL_ROWS = re.compile(r"\b(?:all|every|everything|entire|whole|complete|full)\b", re.I)
# "names only" / "just the names" -> one name per row, nothing else.
_NAMES_ONLY = re.compile(r"\b(?:names?\s+only|only\s+(?:the\s+)?names?|just\s+(?:the\s+)?names?|"
                         r"only\s+name|by\s+name|nane\s+only|names?\s+please)\b", re.I)
# A question that wants rows, not a number.
_WANTS_LIST = re.compile(r"^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
                         r"(?:list|show|name|read|give|tell me|what are|which)\b", re.I)


def rows_to_speech(cols, rows, limit=None, truncated=False, period="", names_only=False):
    """Plain spoken sentences from a read-only result. Most recent first when
    there is a date column; units stated once; capped at `limit` rows.
    `period` is the spoken period phrase ("this month") for counted answers.
    Returns (display_text, [sentences])."""
    limit = limit or MAX_SPOKEN
    if not rows:
        return "No rows.", ["I found no matching records."]
    date_col = next((c for c in ("test_date", "note_date", "entry_date", "workout_date",
                                 "start_date", "report_date", "created_at") if c in cols), None)
    if "drug_name" in cols or ("name" in cols and "classification" in cols):
        return _drugs_to_speech(cols, rows, limit, truncated, names_only=names_only)   # keeps the query's order (by name)
    if len(cols) == 1:
        # One column: a count ("SELECT count(*) AS workouts") or a list of
        # names ("SELECT name AS routines"). The column ALIAS is the noun, so
        # the seed queries alias with the plural the sentence needs.
        col = cols[0].replace("_", " ")
        vals = [r.get(cols[0]) for r in rows if r.get(cols[0]) not in (None, "")]
        when = f" {period}" if period else ""
        if len(vals) == 1:
            v = vals[0]
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                noun = col if v != 1 or not col.endswith("s") else col[:-1]
                s = f"{v} {noun}{when}."                       # "4 workouts this month."
            elif isinstance(v, (datetime.date, datetime.datetime)) or re.fullmatch(r"\d{4}-\d\d-\d\d", str(v)):
                s = f"{say_date(v)}."                          # "August 9th."  (max(workout_date) AS last_done)
            else:
                s = f"{v}."
            return str(v), [s]
        shown = vals[:limit]
        noun = col if len(vals) != 1 or not col.endswith("s") else col[:-1]
        sentences = [f"{len(vals)} {noun}{when}."] + [f"{v}." for v in shown]
        if len(vals) > len(shown):
            sentences.append(f"And {len(vals) - len(shown)} more.")
        return "\n".join(str(v) for v in vals), sentences
    if date_col:
        rows = sorted(rows, key=lambda r: str(r.get(date_col) or ""), reverse=True)
    lab_like = "value_text" in cols and "test_name" in cols
    rows = _dedupe_rows(cols, rows, date_col, lab_like)
    total = len(rows)
    shown = rows[:limit]
    sentences = []
    if lab_like:
        names = sorted({str(r.get("test_name") or "").strip() for r in shown if r.get("test_name")})
        units = sorted({str(r.get("unit") or "").strip() for r in shown if r.get("unit")})
        intro = "Most recent first"
        if len(names) == 1:
            intro = f"Your {names[0]} readings, most recent first"
        if len(units) == 1:
            intro += f", in {units[0]}"
        sentences.append(intro + ".")
        for r in shown:
            when = say_date(r.get(date_col)) if date_col else None
            val = _val(r, "value_text", "value_num")
            flag = (r.get("flag") or "").strip()
            s = ""
            if when:
                s += f"{when}: "
            if len(names) != 1:
                s += f"{r.get('test_name')} "
            s += f"{val}"
            unit = (r.get("unit") or "").strip()
            if len(units) != 1 and unit and unit not in str(val):
                s += f" {unit}"                    # units differ row to row: say each
            if flag:
                s += f", flagged {'high' if flag.upper() == 'H' else 'low' if flag.upper() == 'L' else flag}"
            sentences.append(s + ".")
    else:
        set_like = "weight" in cols and "reps" in cols
        for r in shown:
            parts = []
            if set_like:
                w, u, n = r.get("weight"), (r.get("weight_unit") or "lb"), r.get("reps")
                w = f"{float(w):g}" if w is not None else None
                unit = {"lb": "pounds", "kg": "kilos"}.get(str(u).lower(), str(u))
                bit = " ".join(x for x in [f"{w} {unit}" if w else "", f"for {n} reps" if n is not None else ""] if x)
                if bit:
                    parts.append(bit)
            for c in cols:
                v = r.get(c)
                if v in (None, "") or (set_like and c in ("weight", "weight_unit", "reps")):
                    continue
                if c == date_col:
                    parts.insert(0, say_date(v))
                elif c in ("name", "title", "routine", "exercise", "routine_name", "exercise_name"):
                    parts.append(str(v))                      # the noun is obvious; don't say "name"
                else:
                    parts.append(f"{c.replace('_', ' ')} {v}")
            sentences.append(", ".join(parts) + ".")
    rest = total - len(shown)
    if rest > 0:
        sentences.append(f"And {rest} more{' at least' if truncated else ''}.")
    display = "\n".join(" | ".join(f"{c}={r.get(c)}" for c in cols if r.get(c) not in (None, ""))
                        for r in shown)
    if rest > 0:
        display += f"\n... and {rest} more"
    return display, sentences


def text_to_sentences(text):
    """Markdown-ish answer text -> plain sentences for TTS. Strips markdown
    marks, drops empty lines; does not split on decimals or 'Dr.'."""
    t = re.sub(r"\[\[\d+\]\]\([^)]*\)", "", text or "")   # search citations: [[1]](https://...)
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)
    t = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", t)
    t = re.sub(r"[^\S\n]+", " ", t).strip()
    if not t:
        return []
    t = t.replace("Dr.", "Dr\u2024")                     # protect, then restore
    parts = []
    # Dashes and semicolons are left for speech_normalize.spoken_chunks, which
    # also keeps a quote's credited name ("— Seneca") as its own pause.
    for block in re.split(r"\n(?:[ \t]*\n|[ \t]{2,})|[ \t]{2,}\n", t):
        parts.extend(re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", block.replace("Dr\u2024", "Dr.")))
    return [p.strip() for p in parts if p.strip()]


# ----------------------------------------------------------------- engine
class Headless:
    """One instance per process. warm() at app start so the first spoken
    question does not pay for model + schema loading."""

    def __init__(self, engine=None):
        if engine is None:
            from blueprints.ask import AskEngine
            engine = AskEngine()
        self.eng = engine

    def warm(self):
        self.eng._embed_literal("warm up")
        self.eng.schema_version()
        return self

    # -- result shape -------------------------------------------------------
    @staticmethod
    def _result(kind, display, speech, *, verified, backend="albert", **extra):
        out = {"kind": kind, "backend": backend, "verified": bool(verified),
               "display_text": display, "speech": list(speech)}
        out.update(extra)
        return out

    # -- public -------------------------------------------------------------
    def answer(self, text, history=None):
        """The whole policy. `history` is the prior [{role, content}] turns of
        this voice session; only the cloud route uses it (follow-ups)."""
        backend, question, with_ctx = route(text)
        if not question:
            return self._result("empty", "", ["I didn't catch a question."], verified=False)
        if backend in ("claude", "grok", "grokslack"):
            return self.ask_cloud(question, backend, with_ctx, history or [])
        return self.albert(question)

    # -- cloud route --------------------------------------------------------
    SPOKEN_HINT = ("(This will be read aloud. Answer in at most five plain sentences, "
                   "no headings, lists, or markdown.) ")

    def personal_context(self, question):
        """(text, label) of notes, conversations, labs and portfolio for a cloud
        question the user asked 'about my data'. Private notes never leave the box."""
        try:
            notes = [n for n in self.eng.search_notes(question, k=6)
                     if not PRIVATE_TITLE.search(n.get("title") or "")]
        except Exception:
            notes = []
        try:
            convs = self.eng.search_conversations(question, k=8)
        except Exception:
            convs = []
        try:
            labs = self.eng.search_lab_context(question, k=5)
        except Exception:
            labs = []
        return self.eng.build_context_block(convs, labs, notes,
                                            extra=self.eng.portfolio_context(question))

    def ask_cloud(self, question, backend, with_context, history, spoken=False):
        from blueprints.ask import AskError
        context, label = self.personal_context(question) if with_context else ("", "")
        messages = [{"role": m["role"], "content": m["content"]} for m in history]
        messages.append({"role": "user", "content": (self.SPOKEN_HINT if spoken else "") + question})
        try:
            payload = self.eng.ask_direct(messages, backend, context=context)
        except AskError as e:
            # Slack failures are already a sentence ("token is not set",
            # "no reply within 150 seconds"). Speak that. API failures stay short.
            heard = str(e) if backend == "grokslack" else f"I couldn't reach {backend.capitalize()}."
            return self._result("error", str(e), [heard], verified=False, backend=backend)
        ans = payload["answer"]
        return self._result("slack" if backend == "grokslack" else "cloud", ans,
                            text_to_sentences(ans), verified=False,
                            backend=backend, used_context=label or None,
                            summary=payload.get("summary"))

    # -- local route --------------------------------------------------------
    def albert(self, question):
        q = canonicalize(question)
        # 0. the one structured thing notes have: a date. "What's coming up"
        #    is a fixed fact query, not a cache lookup.
        if _UPCOMING.search(q):
            return self._upcoming(q)
        if _LIST_NOTES.search(q):
            return self._list_notes(q)
        # Source order (the user, 2026-11-25): Notes, then stored AI answers,
        # then ask to push. The saved data queries (cache_sql over labs,
        # workouts, drugs) and the fixed ones below are his own tables, not AI
        # answers, and keep their place right after a titled note.
        # 1. word / close-spelling match ON THE TITLE or an ALTERNATE TITLE:
        #    the author's own fact, filed under the words just spoken. Ahead
        #    of the portfolio and medication routes: "Market Hours" is
        #    a note, not a Robinhood question, once he has filed it as one.
        notes = self._notes(q)
        exact = [n for n in notes if n.get("word_match") and _note_title_match(n, q)]
        if exact:
            return self._from_note(exact[0])
        if _TAKING.search(q) and not _MASTERLIST.search(q):
            return self._taking(q)
        if _STOCKS.search(q) or (_CASH.search(q) and re.search(r"\brobinhood|account|invest", q, re.I)) \
                or (_HOW_IS.search(q) and self._holding_named(q) is not None):
            return self._portfolio(q)
        # 2. saved data queries above the headless floor.
        try:
            cands = self._candidates(question, q)
        except Exception as e:
            cands = []
            search_err = str(e)
        else:
            search_err = None
        wants_rows = _WANTS_DATA.search(q) is not None
        for c in cands:
            if c["entry_type"] == "answer":
                continue          # stored AI answers come after the notes (step 4)
            r = self._from_cache(c, q)
            if r is not None:
                return r
        # 3. the rest of Notes: a body word match, or a note whose meaning is
        #    close enough.
        strong = [n for n in notes
                  if n.get("word_match") or float(n.get("sim", 0)) >= NOTE_MIN_SIM]
        if strong:
            return self._from_note(strong[0])
        # 4. stored AI answers (saved Grok / Claude answers).
        for c in cands:
            if c["entry_type"] != "answer" or wants_rows:
                continue          # "list my readings" is not answered by an essay
            r = self._from_cache(c, q)
            if r is not None:
                return r
        # 5. miss: the caller asks "Push it, sir?".
        if ON_MISS == "escalate":
            return self._escalate(q, notes)
        return self._result("declined", DECLINE_TEXT, [DECLINE_TEXT], verified=False,
                            error=search_err)

    def _candidates(self, raw, canon):
        """Cache candidates at/above ALBERT_MIN_SIM, best first.

        Searched twice -- as spoken and canonicalized -- because cached
        questions were typed with whatever spelling the author used ("E2"
        vs "estradiol"); the better score wins.

        Then the one-parameter rescue: a template like "what was my LDL over
        time" (test_name = %s) is one *instance* of a shape. Asked about
        testosterone, the raw embedding lands ~0.5. If both sides name an
        analyte, compare them with the analyte masked ("what was my X over
        time" vs itself) and use THAT score. Only for entries with exactly
        one text parameter -- the same ones _fill_params can serve.

        The one-analyte rule (2026-09-22): a question that names ONE analyte
        and wants rows ("list my testosterone levels") is a request for that
        analyte's series, nothing else. The embedding does not know that:
        "testosterone and kidney markers" scored 0.68 and Albert read out
        creatinine. So for that question shape, cached SQL is judged by what
        its WHERE clause targets, not by how its question was worded:
          - SQL aimed at exactly that analyte          -> kept (best fit)
          - the one-slot template, filled with it      -> kept, even below
            the floor: it IS the request, whatever the shape score says
          - SQL aimed at several markers / another one -> dropped
        Everything else (answers, drug lists, zero-target SQL) is untouched."""
        low = min(ALBERT_MIN_SIM, 0.45)
        seen = {}
        for text in {raw, canon}:
            for c in self.eng.search(text, k=5, min_sim=low):
                if c["id"] not in seen or float(c["sim"]) > float(seen[c["id"]]["sim"]):
                    seen[c["id"]] = c
        mine = analytes_in(canon)
        single = (len(mine) == 1 and _WANTS_DATA.search(canon) is not None
                  and _MULTI.search(canon) is None)
        for c in self._one_param_templates():
            kind = slot_kind(c.get("param_spec") or [])
            if kind == "analyte":
                if len(mine) != 1:
                    continue
                theirs = analytes_in(canonicalize(c["question"]))
                if len(theirs) != 1:
                    continue
                s = self._sim(_mask(canon, mine[0]), _mask(canonicalize(c["question"]), theirs[0]))
            elif kind in ("exercise", "routine"):
                a, b = _mask_kind(canon, kind), _mask_kind(c["question"], kind)
                if kind == "exercise" and "X" not in a:
                    a = _mask_kind(canon, kind, name=self._exercise_mention(canon))
                if "X" not in a or "X" not in b:
                    continue                      # the question has no slot-shaped tail
                s = self._sim(a, b)
            else:
                continue
            have = seen.get(c["id"])
            fits = single and kind == "analyte" and sql_targets(c["sql_template"]) == {"?"}
            if (s >= ALBERT_MIN_SIM or fits) and (have is None or s > float(have["sim"])):
                c = dict(c)
                c["sim"] = s
                c["masked"] = True
                seen[c["id"]] = c
        out = []
        for c in seen.values():
            fit = 0
            if single and c["entry_type"] == "sql":
                targets = sql_targets(c["sql_template"])
                if targets == {mine[0]}:
                    fit = 2                       # written for exactly this analyte
                elif targets == {"?"} and len(c.get("param_spec") or []) == 1:
                    fit = 1                       # the fill-in template
                elif targets:
                    continue                      # a panel, or another analyte
            if fit == 0 and float(c["sim"]) < ALBERT_MIN_SIM:
                continue
            c = dict(c)
            c["fit"] = fit
            out.append(c)
        out.sort(key=lambda c: (-c["fit"], -float(c["sim"])))
        return out[:3]

    def _one_param_templates(self):
        """Every cached SQL template with exactly one parameter (a handful;
        the raw vector search hides them behind fixed-analyte entries)."""
        try:
            with self.eng.pooled() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT id, question, entry_type, sql_template, param_spec,
                              answer_text, summary, source_ai, schema_version,
                              sensitive, created_at, use_count, 0.0 AS sim
                         FROM cached_queries
                        WHERE entry_type = 'sql'
                          AND jsonb_typeof(param_spec) = 'array'
                          AND jsonb_array_length(param_spec) = 1""")
                return [dict(r) for r in cur.fetchall()]
        except Exception:
            return []

    def _sim(self, a, b):
        import numpy as np
        import recall
        if self.eng._model is None:
            self.eng._model = recall.load_model()
        va, vb = self.eng._model.encode([a, b])
        return float(np.dot(va, vb) / (np.linalg.norm(va) * np.linalg.norm(vb) + 1e-9))

    def _upcoming(self, q):
        """Dated notes from today forward, soonest first. Fixed read-only SQL;
        the same shape the Ask screen's SCHEMA_NOTES recommends."""
        from blueprints.ask import AskError
        n = requested_count(q) or MAX_SPOKEN
        try:
            cols, rows, trunc = self.eng.execute_readonly(
                "SELECT note_id, note_date, title, body FROM notes "
                "WHERE note_date >= CURRENT_DATE ORDER BY note_date LIMIT 50")
        except AskError as e:
            return self._result("error", str(e), [DECLINE_TEXT], verified=False)
        rows = [r for r in rows if not PRIVATE_TITLE.search(r.get("title") or "")]
        if not rows:
            return self._result("notes_upcoming", "Nothing dated from today on.",
                                ["You have nothing dated from today on."], verified=True, row_count=0)
        speech = [f"You have {len(rows)} dated note{'s' if len(rows) != 1 else ''} coming up."]
        for r in rows[:n]:
            body = (r.get("body") or "").strip().replace("\n", " ")
            s = f"{say_date(r['note_date'])}: {r['title']}"
            if body:
                s += f". {body[:160]}"
            speech.append(s.rstrip(".") + ".")
        if len(rows) > n:
            speech.append(f"And {len(rows) - n} more.")
        display = "\n".join(f"{r['note_date']}  {r['title']}" for r in rows)
        return self._result("notes_upcoming", display, speech, verified=True, row_count=len(rows),
                            notes=[{"note_id": r.get("note_id"), "title": r["title"],
                                    "note_date": str(r["note_date"]) if r.get("note_date") else None}
                                   for r in rows])

    def _list_notes(self, q):
        """Titles of all notes (or of the notes about X), alphabetical. Titles
        only -- a private note's title is spoken, its body never is."""
        from blueprints.ask import AskError
        m = _NOTES_ABOUT.search(q)
        topic = (m.group(1).strip() if m else "")
        if topic and re.fullmatch(r"(?:heading|title|name)s?", topic, re.I):
            topic = ""                                    # "notes by title" is not a topic
        if topic:
            hits = [n for n in self._notes(topic)
                    if n.get("word_match") or n.get("fuzzy") or float(n.get("sim", 0)) >= NOTE_MIN_SIM]
            rows = sorted(hits, key=lambda n: (n["title"] or "").lower())
            titles = sorted({(n["title"] or "").strip() for n in hits}, key=str.lower)
            if not titles:
                return self._result("notes_list", f"No notes about {topic}.",
                                    [f"You have no notes about {topic}."], verified=True, row_count=0)
            head = f"{len(titles)} note{'' if len(titles) == 1 else 's'} about {topic}."
        else:
            try:
                cols, rows, trunc = self.eng.execute_readonly(
                    "SELECT note_id, title, note_date FROM notes ORDER BY lower(title) LIMIT 200")
            except AskError as e:
                return self._result("error", str(e), [DECLINE_TEXT], verified=False)
            titles = [(r["title"] or "").strip() for r in rows if r.get("title")]
            if not titles:
                return self._result("notes_list", "No notes.", ["You have no notes yet."], verified=True, row_count=0)
            head = f"You have {len(titles)} note{'' if len(titles) == 1 else 's'}."
        n = requested_count(q) or 40
        speech = [head] + [t.rstrip(".") + "." for t in titles[:n]]
        if len(titles) > n:
            speech.append(f"And {len(titles) - n} more.")
        # Ids so a client can open any of these titles for editing.
        return self._result("notes_list", "\n".join(titles), speech, verified=True, row_count=len(titles),
                            notes=[{"note_id": r.get("note_id"), "title": (r["title"] or "").strip(),
                                    "note_date": str(r["note_date"]) if r.get("note_date") else None}
                                   for r in rows if r.get("title")])

    def _portfolio(self, q):
        """Robinhood, via portfolio_store: the latest snapshot, refreshed if
        stale. Whole portfolio, one holding ('how is Nvidia doing'), or cash."""
        import portfolio_store as ps
        try:
            with self.eng.pooled() as conn:
                snap, positions, stale = ps.current(conn)
        except ps.PortfolioError as e:
            msg = str(e)
            if "not set" in msg or "device approval" in msg or "login" in msg.lower():
                speech = ["Robinhood isn't connected yet. On this computer, put the Robinhood login in "
                          "the secrets file and run: python portfolio_store.py login."]
            else:
                speech = ["I couldn't reach Robinhood, and I have no saved snapshot."]
            return self._result("portfolio_unavailable", msg, speech, verified=False)
        if _CASH.search(q) and not re.search(r"\b(?:stocks?|holdings?|positions?)\b", q, re.I):
            s = f"Cash in Robinhood: {ps.money(snap.get('cash'))}."
            return self._result("portfolio", s, [s], verified=True, as_of=str(snap.get("as_of")))
        hit = self._holding_named(q, positions)
        if hit:
            speech = [ps.position_speech(hit)]
            if stale:
                speech.append(f"That is from {ps.say_when(snap.get('as_of'))}; I couldn't reach Robinhood just now.")
            return self._result("portfolio", speech[0], speech, verified=True, symbol=hit["symbol"],
                                as_of=str(snap.get("as_of")))
        n = requested_count(q) or 8
        speech = ps.summary_speech(snap, positions, stale, limit=n)
        display = "\n".join(f"{p['symbol']:8} {p['equity']}" for p in positions)
        return self._result("portfolio", display, speech, verified=True, row_count=len(positions),
                            as_of=str(snap.get("as_of")), stale=bool(stale))

    _NAME_NOISE = {"inc", "corp", "corporation", "company", "holdings", "group", "the", "ltd", "plc",
                   "trust", "fund", "etf", "class", "common", "stock", "shares", "and", "new", "co"}

    def _holding_named(self, q, positions=None):
        """The held position the question names -- by symbol (NVDA) or by a
        distinctive word of the company name (nvidia) -- or None. Uses the
        latest snapshot without refreshing when `positions` is not given."""
        if positions is None:
            def load():
                import portfolio_store as ps
                with self.eng.pooled() as conn:
                    return ps.latest(conn)[1]
            positions = self._cached("positions", load)
        ql = q.lower()
        for p in positions:
            sym = (p.get("symbol") or "").lower()
            words = [w for w in re.findall(r"[a-z]{3,}", (p.get("name") or "").lower()) if w not in self._NAME_NOISE]
            if sym and re.search(rf"\b{re.escape(sym)}\b", ql):
                return p
            if any(re.search(rf"\b{re.escape(w)}\b", ql) for w in words):
                return p
        return None

    def _taking(self, q):
        """Active drug courses, one line per drug. Fixed read-only SQL on the
        patient_medications view (active = no end date, or end date not yet
        passed) -- the query the Ask screen's SCHEMA_NOTES prefers for
        'what am I taking'."""
        from blueprints.ask import AskError
        try:
            cols, rows, trunc = self.eng.execute_readonly(
                "SELECT drug_name, dosage, cycle_flag, start_date, end_date, comment "
                "FROM patient_medications WHERE active "
                "ORDER BY lower(btrim(drug_name)), start_date DESC LIMIT 100")
        except AskError as e:
            return self._result("error", str(e), [DECLINE_TEXT], verified=False)
        # "Am I on ibuprofen?" -- a named drug narrows the list to that drug,
        # and an empty result is a real no: the courses table is the whole
        # answer, so absence there is absence. Names come from the masterlist
        # (full name) or any 5+ letter word of a course's drug name.
        # Substring, not whole word, so "vitam" finds Vitamin D.
        catalogue = [d.lower() for d in self._all_drug_names()]
        names = [n.lower() for n in self._drugs_in(q)]
        cands = [w for w in re.findall(r"[a-z]{5,}", q.lower()) if w not in _NOT_A_DRUG]
        known = [w for w in cands if any(w in d for d in catalogue)]
        asked = names[0] if names else known[0] if known else None
        yes_no = re.search(r"\b(am i (?:on|taking)|do i take|is there any)\b", q, re.I) is not None
        if asked:
            hits = [r for r in rows if asked in (r.get("drug_name") or "").lower()]
            if not hits:
                return self._result("drugs_taking", f"Not taking: {asked}",
                                    [f"No. {asked.title()} is not among your current medications."],
                                    verified=True, row_count=0)
            rows = hits
        elif yes_no and cands:
            # A word that is nowhere in the catalogue: no course can exist for
            # it, but it might be a brand name for something that is there.
            w = cands[-1]
            return self._result("drugs_taking", f"Unknown drug: {w}",
                                [f"{w.title()} isn't anywhere on your drug list, so no, "
                                 "unless it's there under another name."],
                                verified=True, row_count=0)
        display, speech = rows_to_speech(cols, rows, limit=requested_count(q) or 100, truncated=trunc,
                                         names_only=bool(_NAMES_ONLY.search(q)))
        if asked:
            speech[0] = "Yes." if len(rows) == 1 else f"Yes, {len(rows)} of them."
        return self._result("drugs_taking", display, speech, verified=True, row_count=len(rows))

    _NAMES_TTL_S = 60

    def _cached(self, key, load):
        """A short-lived copy of a small list (drug names, held positions).
        Adding a drug or a refresh shows up within a minute."""
        cache = self.__dict__.setdefault("_name_cache", {})
        hit = cache.get(key)
        now = time.monotonic()
        if hit and now - hit[0] < self._NAMES_TTL_S:
            return hit[1]
        try:
            value = load()
        except Exception:
            return hit[1] if hit else []
        cache[key] = (now, value)
        return value

    def _drug_names(self):
        def load():
            with self.eng.pooled() as conn, conn.cursor() as cur:
                cur.execute("SELECT name FROM drugs ORDER BY length(name) DESC")
                return [r["name"] for r in cur.fetchall() if r["name"]]
        return self._cached("drugs", load)

    def _all_drug_names(self):
        return self._drug_names()

    def _notes(self, q):
        import note_store
        import recall
        if self.eng._model is None:
            self.eng._model = recall.load_model()
        try:
            with self.eng.pooled() as conn:
                return note_store.search_notes(conn, q, k=5, min_sim=0.25,
                                               model=self.eng._model)
        except Exception:
            return []

    def _from_note(self, n):
        title = (n.get("title") or "").strip()
        if PRIVATE_TITLE.search(title):
            # The title is a handle to open it on screen; the body stays off it.
            return self._result("private", PRIVATE_TEXT, [PRIVATE_TEXT], verified=True,
                                note_id=n.get("note_id"), title=title,
                                notes=[{"note_id": n.get("note_id"), "title": title, "private": True}])
        body = (n.get("body") or "").strip().rstrip(".")
        when = f" It's dated {say_date(n['note_date'])}." if n.get("note_date") else ""
        spoken = f"{title}: {body}.{when}" if body else f"I have a note titled {title}, with no body.{when}"
        display = f"{title}\n{body}" + (f"\n({n['note_date']})" if n.get("note_date") else "")
        return self._result("note", display, text_to_sentences(spoken) or [spoken],
                            verified=True, note_id=n.get("note_id"), title=title,
                            notes=[{"note_id": n.get("note_id"), "title": title, "body": body,
                                    "note_date": str(n["note_date"]) if n.get("note_date") else None}],
                            sim=float(n.get("sim", 0)),
                            match="fuzzy" if n.get("fuzzy") else "word" if n.get("word_match") else "semantic")

    def _from_cache(self, c, q):
        """None when this candidate cannot be served headlessly (caller tries
        the next one)."""
        from blueprints.ask import AskError
        sim = float(c["sim"])
        if c["entry_type"] == "answer":
            self.eng.record_use(c["id"])
            text = c["answer_text"] or ""
            speech = text_to_sentences(text)
            if c.get("sensitive"):
                speech.append("That answer was saved on "
                              f"{say_date(str(c['created_at'])[:10])} and may be out of date.")
            return self._result("cache_answer", text, speech, verified=True,
                                entry_id=c["id"], sim=sim, summary=c.get("summary"))
        # sql entry. Schema drift: the hash covers every table Ask knows
        # about, so adding a table (notes, 2026-09-18) stales entries whose
        # SQL never touched it. Prove the template on the live schema instead
        # of deleting on sight; re-stamp if it runs, invalidate only if it
        # fails. (Learned the hard way: the delete-on-sight rule ate three
        # good entries during the first headless smoke test.)
        drifted = bool(c.get("schema_version")) and c["schema_version"] != self.eng.schema_version()
        spec = c.get("param_spec") or []
        values = []
        if spec:
            values = self._fill_params(spec, q)
            if values is None:
                if slot_kind(spec) == "exercise" and c.get("masked"):
                    # The shape matched ("when did I last do X") but X is not
                    # an exercise we know. Say so; silence here reads as "no data".
                    asked = self._exercise_asked(q) or "that"
                    return self._result("unknown_exercise",
                                        f"No exercise called {asked}.",
                                        [f"I don't have an exercise called {asked}. "
                                         f"Say 'add exercise {asked}' to create it."],
                                        verified=True, entry_id=c["id"], sim=sim, row_count=0)
                return None
        try:
            cols, rows, trunc = self.eng.execute_readonly(c["sql_template"], values)
        except AskError:
            if drifted:
                self.eng.invalidate(c["id"])       # really broken by the schema change
            return None
        if drifted:
            self._restamp(c["id"])
        # "List all the drugs in my masterlist" is a list, not "how many".
        if _WANTS_LIST.search(q) and not re.search(r"\bhow many\b", q, re.I) \
                and len(cols) == 1 and len(rows) == 1 and isinstance(next(iter(rows[0].values())), int):
            return None
        self.eng.record_use(c["id"])
        limit = len(rows) if _ALL_ROWS.search(q) or _NAMES_ONLY.search(q) else requested_count(q)
        display, speech = rows_to_speech(cols, rows, limit=limit, truncated=trunc,
                                         period=say_period(q) if len(values) == 2 else "",
                                         names_only=bool(_NAMES_ONLY.search(q)))
        return self._result("cache_sql", display, speech, verified=True,
                            entry_id=c["id"], sim=sim, summary=c.get("summary"),
                            sql=c["sql_template"], params=values, row_count=len(rows),
                            table={"cols": cols, "rows": rows, "truncated": trunc},   # the whole result, for /ask/full
                            cache_question=c.get("question"))

    def _restamp(self, entry_id):
        try:
            self.eng.restamp(entry_id)
        except Exception:
            pass

    def _fill_params(self, spec, q):
        """Fill the slots from the question itself. Anything the question does
        not name -> None (decline). Voice never guesses a value.

        Slot kinds, by the spec's type / name / meaning:
          text about a test/analyte   -> an analyte the user named
          text about a drug           -> a masterlist drug the user named
          text about a routine        -> a routine, fuzzy (workout_store)
          text about an exercise      -> an exercise, fuzzy
          date period_start + period_end (a pair) -> the period the user said
                                         ("this month"); no period = all time
        Anything else, or more than one analyte/drug named -> None."""
        # The period pair is the one multi-slot shape served headlessly.
        names = [str((p or {}).get("name", "")).lower() for p in spec]
        if len(spec) == 2 and names == ["period_start", "period_end"]:
            start, end = period_in(q)
            return [start, end]
        if len(spec) != 1:
            return None
        p = spec[0] or {}
        hint = f"{p.get('name', '')} {p.get('meaning', '')}".lower()
        if str(p.get("type", "text")).lower() not in ("text", "string", "varchar"):
            return None
        if re.search(r"routine", hint):
            import workout_store
            m = re.search(r"\b(?:routine|workout|program)\s+(.+?)[?.!]?\s*$", q, re.I)
            if not m:
                return None
            with self.eng.pooled() as conn, conn.cursor() as cur:
                r = workout_store.fuzzy_routine(cur, m.group(0).strip(" ?.!"))
            return [r["name"]] if r else None
        if re.search(r"exercise", hint):
            x = self._exercise_in(q)
            return [x] if x else None
        if re.search(r"test|analyte|marker|lab", hint):
            found = analytes_in(q)
            return [found[0]] if len(found) == 1 else None
        if re.search(r"drug|med|supplement|compound", hint):
            found = self._drugs_in(q)
            return [found[0]] if len(found) == 1 else None
        return None

    def _exercise_mention(self, q):
        """The words in the question that name a known exercise ('pec deck' for
        'Pec Deck Flyes'), or None. Whole name, or its first two words."""
        ql = q.lower()
        with self.eng.pooled() as conn, conn.cursor() as cur:
            cur.execute("SELECT name FROM exercises ORDER BY length(name) DESC")
            names = [r["name"] for r in cur.fetchall() if r["name"]]
        for n in names:
            nl = " ".join(n.lower().split())
            head = " ".join(nl.split()[:2])
            if re.search(rf"\b{re.escape(nl)}\b", ql):
                return nl
            if len(head) >= 5 and re.search(rf"\b{re.escape(head)}\b", ql):
                return head
        return None

    def _exercise_in(self, q):
        """The exercise a question names, as its masterlist name, or None.
        A known name anywhere in the question; else pg_trgm on the tail after
        the last do/for/of/on."""
        import workout_store
        mention = self._exercise_mention(q)
        with self.eng.pooled() as conn, conn.cursor() as cur:
            if mention:
                x = workout_store.fuzzy_exercise(cur, mention)
                if x:
                    return x["name"]
            m = _EXERCISE_TAIL.search(q)
            if m:
                x = workout_store.fuzzy_exercise(cur, m.group("name").strip())
                if x:
                    return x["name"]
        return None

    def _exercise_asked(self, q):
        """The words the user used for the exercise, for a 'don't know it' reply."""
        m = _EXERCISE_TAIL.search(q)
        return m.group("name").strip() if m else None

    def _drugs_in(self, q):
        return [n for n in self._drug_names() if re.search(rf"\b{re.escape(n)}\b", q, re.I)]

    def _escalate(self, q, notes):
        """ALBERT_ON_MISS=escalate: ask Claude/Grok, speak it marked
        unverified, never cache it. Zero-parameter SQL is run read-only."""
        from blueprints.ask import AskError, DEFAULT_BACKEND
        try:
            convs = self.eng.search_conversations(q, k=5)
        except Exception:
            convs = []
        try:
            labs = self.eng.search_lab_context(q, k=3)
        except Exception:
            labs = []
        note_ctx = [{"title": n["title"], "body": n.get("body") or "",
                     "note_date": str(n.get("note_date") or ""),
                     "updated_at": str(n.get("updated_at") or "")[:10]}
                    for n in notes if not PRIVATE_TITLE.search(n.get("title") or "")]
        context, label = self.eng.build_context_block(convs, labs, note_ctx)
        try:
            payload = self.eng.escalate([{"role": "user", "content": q}],
                                        DEFAULT_BACKEND, context=context)
        except AskError as e:
            return self._result("error", str(e), [DECLINE_TEXT], verified=False)
        tail = "This answer is unverified."
        if payload["type"] == "answer":
            ans = payload["answer"]
            return self._result("ai_answer", ans, text_to_sentences(ans) + [tail],
                                verified=False, backend=DEFAULT_BACKEND, used_context=label or None)
        if payload.get("param_spec"):
            return self._result("declined", DECLINE_TEXT, [DECLINE_TEXT], verified=False)
        try:
            cols, rows, trunc = self.eng.execute_readonly(payload["sql_template"], [])
        except AskError as e:
            return self._result("error", str(e), [DECLINE_TEXT], verified=False)
        display, speech = rows_to_speech(cols, rows, limit=requested_count(q), truncated=trunc)
        return self._result("ai_sql", display, speech + [tail], verified=False,
                            backend=DEFAULT_BACKEND, sql=payload["sql_template"],
                            row_count=len(rows))


# ----------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description=f"{ASSISTANT_NAME}: headless Ask")
    ap.add_argument("question", nargs="+")
    ap.add_argument("--json", action="store_true", help="print the full result dict")
    args = ap.parse_args(argv)
    res = Headless().answer(" ".join(args.question))
    if args.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        tag = f"[{res['kind']} · {res['backend']} · {'verified' if res['verified'] else 'UNVERIFIED'}]"
        print(tag)
        for s in res["speech"]:
            print(" ", s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
