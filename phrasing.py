#!/usr/bin/env python3
"""phrasing.py -- how Albert understands more ways of saying his commands (2026-12-14).

Albert's exact command patterns (blueprints/voice.py and the parser modules) always
run first and are unchanged. This module adds two layers behind them:

Layer 2, rephrase(text): deterministic. Strips filler ("Albert", "please", "can
you", "I want to", "let me"), knows more verbs for the same thing ("take me to /
bring up / navigate to / show me / view / launch" for screens; "show me / give me /
what are / read me" for lists), fuzzy-matches screen names and voice mishearings
("receits", "blood work", "recipes" -> receipts, but only when opening a screen),
and recognizes a few new shapes ("what did I spend in November", "did I remember my
vitamin D yesterday"). It returns the canonical phrase an exact command already
accepts; voice.turn runs that phrase through the normal routing. Each rule checks
its phrase against the real parser before answering, so it never invents a command.

Layer 3, classify(text): only when nothing matched AND Albert's local Ask found no
answer. A local Ollama model (ALBERT_INTENT_MODEL, default qwen2.5:latest, temperature
0, JSON only, timeout ALBERT_INTENT_TIMEOUT s) picks ONE intent from INTENTS, or
"none", with a confidence. validate() checks the intent, its slots and the canonical
phrase it builds; decide() applies the guardrails:
  * none / confidence < ASK_AT          -> fall through to today's behavior (Push it, sir?)
  * changes data (note, add drug, add item) -> always "Did you mean ...? Say yes or no."
  * read-only, confidence >= RUN_AT and a clear margin over the runner-up -> run it
  * otherwise                            -> "Did you mean ...?" (yes runs it, no drops it)
Mail actions, exit, shutdown, bye, mute and restarts are not in the catalog at all,
and any canonical phrase that looks like one is rejected.

Every phrase that reaches layer 3 is appended to LOG_PATH (JSON lines: phrase,
intent, slots, canonical, confidence, runner-up, outcome, ms). "Show unmatched
phrases" reads it back. python phrasing.py --log prints it too.
"""
import datetime
import difflib
import json
import os
import re
import sys
import time
import albert_settings

# Next to the instance's own turn log (the guest copy sets ALBERT_LOG to its folder).
LOG_PATH = os.path.expanduser(os.environ.get("ALBERT_INTENT_LOG") or os.path.join(
    os.path.dirname(os.path.expanduser(os.environ.get("ALBERT_LOG", "~/voice/logs/turns.jsonl"))),
    "intent_fallback.jsonl"))
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
MODEL = os.environ.get("ALBERT_INTENT_MODEL", "qwen2.5:latest")
# Raised from 8 s to 120 s on 2026-12-19: a cold intent check took about 24 s on a
# machine without a graphics chip, and about 8 s was not enough on a second PC either.
TIMEOUT_S = float(os.environ.get("ALBERT_INTENT_TIMEOUT", "120"))
# Warm-up notice (2026-12-19): shown on the page when an intent check has to wait
# for the intent model to load (a cold first cycle). Not shown once it is loaded.
WARMUP_NOTICE = "the system has to warm up, please wait..."
WARMUP_AFTER_S = float(os.environ.get("ALBERT_WARMUP_NOTICE_AFTER", "3"))
DB_NAME = albert_settings.hippo_db()
RUN_AT = 0.75        # read-only intents run at or above this ...
MARGIN = 0.20        # ... when the runner-up is at least this far behind
ASK_AT = 0.45        # below this the model's pick is ignored (today's behavior)
MAX_WORDS = 30


def enabled():
    """Layer 3 on? ALBERT_INTENT_FALLBACK=0 turns it off, =force turns it on even in tests.
    A test file run directly (tests/test_*.py, pytest, python -m unittest) leaves it off,
    so the existing tests never call Ollama."""
    flag = os.environ.get("ALBERT_INTENT_FALLBACK", "1").strip().lower()
    if flag in ("0", "off", "false", "no"):
        return False
    if flag == "force":
        return True
    a = sys.argv[0] if sys.argv else ""
    b = os.path.basename(a)
    return not (b.startswith("test_") or "pytest" in a or "unittest" in a)


def _fold(text):
    try:
        import speech_normalize
        return speech_normalize.fold_command_punct(text or "")
    except Exception:                                   # noqa: BLE001
        return re.sub(r"\s+", " ", text or "").strip()


# ---------------------------------------------------------------------- filler
_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo|so|um|uh|well|alright|all\s+right)\b[\s,]*"
    r"|albert\b[\s,.:!?]*"
    r"|(?:please|kindly|just|now)\s+"
    r"|(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|i\s+(?:want|wanna|need|would\s+like|'d\s+like|d\s+like)\s+(?:you\s+)?(?:to\s+)?"
    r"|i'd\s+like\s+(?:you\s+)?(?:to\s+)?"
    r"|(?:let\s+me|let's|lets)\s+"
    r"|(?:go\s+ahead\s+and|do\s+me\s+a\s+favou?r\s+and)\s+)", re.I)
_TRAIL = re.compile(r"(?:[\s,]+(?:please|for\s+me|now|right\s+now|thanks|thank\s+you|albert|sir))+[\s.!?]*$"
                    r"|[\s.!?]+$", re.I)


def strip_filler(text):
    """'Albert, could you please bring up blood work for me?' -> 'bring up blood work'."""
    t = _fold(text).strip()
    prev = None
    while prev != t:
        prev = t
        t = _LEAD.sub("", t).strip()
        t = _TRAIL.sub("", t).strip()
    return t


# ------------------------------------------------------------------ screen names
# Extra names and mishearings -> a name page_nav already knows. "recipes" counts as
# receipts here only, because this table is used only when opening a screen.
SCREEN_WORDS = {
    "blood work": "labs", "bloodwork": "labs", "blood tests": "labs", "blood test": "labs",
    "blood test results": "labs", "lab results": "labs", "labs results": "labs", "lab work": "labs",
    "test results": "labs", "laboratory": "labs", "lab tests": "labs",
    "receits": "receipts", "reciepts": "receipts", "recipts": "receipts", "receipes": "receipts",
    "recipes": "receipts", "recipe": "receipts", "receit": "receipts", "reciept": "receipts",
    "receipt book": "receipts", "my receipts": "receipts",
    "medicine": "drugs", "medicines": "drugs", "pills": "drugs", "med list": "drugs",
    "medication list": "drugs", "drug list": "drugs", "prescriptions": "drugs", "supplements": "drugs",
    "gym": "workouts", "gym log": "workouts", "exercise": "workouts", "exercises": "workouts",
    "training": "workouts", "workout log": "workouts",
    "stocks": "money machine", "stock market": "money machine", "trading": "money machine",
    "orders": "purchasing", "purchase orders": "purchasing", "shopping": "purchasing",
    "docs": "documents", "files": "documents",
    "note": "notes", "my notes": "notes",
    "patient list": "patients",
    "google calendar": "calendar", "my calendar": "calendar", "calendars": "calendar", "schedule": "calendar",
    "my schedule": "calendar", "agenda": "calendar", "my agenda": "calendar", "reminders": "calendar",
    "calender": "calendar", "calandar": "calendar",
}
_CAL_DRUG = re.compile(r"^(?:drugs?|medications?|medicines?|meds|pills?)\s+calend[ae]rs?$", re.I)
_CAL_WORK = re.compile(r"^(?:workouts?|work\s+outs?|gym|exercises?|training)\s+calend[ae]rs?$", re.I)
_NAV_VERB = (r"(?:open(?:\s+up)?|show(?:\s+me)?|take\s+me\s+(?:to|into)|bring\s+up|pull\s+up|"
             r"go\s+(?:to|into|over\s+to)|goto|get\s+me\s+(?:to|into)|navigate\s+to|switch\s+to|jump\s+to|"
             r"head\s+(?:over\s+)?to|display|launch|load(?:\s+up)?|see|view|look\s+at|visit|get\s+me)")
_NAV = re.compile(r"^" + _NAV_VERB + r"\s+(?:(?:the|my|our|a)\s+)?(?P<area>.+?)"
                  r"(?:\s+(?:screen|page|database|section|tab|app|area|db))?$", re.I)
_NO_AREA = re.compile(r"\d|\b(?:first|second|third|fourth|fifth|last|next|previous|number|full|answer|"
                      r"one|two|three|four|five|me|how|what|why|when|where|who|about|and|for|with|in|on)\b", re.I)


def _norm(s):
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).strip()


def _nav_aliases():
    try:
        from blueprints import page_nav
        return page_nav._catalog()[1]
    except Exception:                                   # noqa: BLE001
        return {}


def resolve_screen(area):
    """Canonical command for a screen name, or None. Exact page_nav names first,
    then SCREEN_WORDS, then a close spelling of either (ratio >= 0.85)."""
    a = re.sub(r"\s+", " ", _norm(area))
    if not a or len(a.split()) > 4 or _NO_AREA.search(a):
        return None
    if _CAL_DRUG.match(a):
        return "Pull up drug calendar"
    if _CAL_WORK.match(a):
        return "Pull up workout calendar"
    aliases = _nav_aliases()
    keys = {k: k for k in aliases}
    for k, v in SCREEN_WORDS.items():
        keys.setdefault(k, v)
    name = keys.get(a)
    if name is None:
        close = difflib.get_close_matches(a, list(keys), n=1, cutoff=0.85)
        if close:
            name = keys[close[0]]
    if name is None:
        return None
    canon = f"Go to {name}"
    try:
        from blueprints import page_nav
        hit = page_nav.interpret(canon)
        if not hit or not hit.get("ok"):
            return None
        return f"Go to {hit['label']}"
    except Exception:                                   # noqa: BLE001
        return None


# --------------------------------------------------------------------- layer 2
_LISTV = (r"(?:show(?:\s+me)?|give\s+me|list|tell\s+me|read(?:\s+me)?|what\s+(?:are|were)|get(?:\s+me)?|"
          r"pull\s+up|bring\s+up|display|see|view|find)")
_RECEIPT_W = r"(?:receipts?|receits?|reciepts?|recipts?|receipes?)"
_RECEIPT_MISHEARD = r"(?:receits?|reciepts?|recipts?|receipes?)"
_TOT = r"(?P<tot>\s*,?\s*(?:totals?\s+only|only\s+(?:the\s+)?totals?|just\s+(?:the\s+)?totals?))?"
_MONTH_LIST = re.compile(
    r"^(?:" + _LISTV + r"\s+)?(?:all\s+(?:of\s+)?)?(?:(?:my|the)\s+)?"
    r"(?P<thing>" + _RECEIPT_W + r"|(?:paid|closed|completed|finished)\s+(?:purchases?|purchase\s+orders?|orders?))"
    r"\s+(?:for|from|in|during|of)\s+(?P<when>.+?)" + _TOT + r"$", re.I)
_RECEIPTS_ALL = re.compile(r"^(?:" + _LISTV + r")\s+(?:all\s+(?:of\s+)?)?(?:my|the)\s+" + _RECEIPT_MISHEARD + r"$", re.I)
_WHEN_SPEND = (r"(?P<when>(?:in|for|during|over|from)\s+.+|(?:this|last|the\s+last|the\s+current|the\s+previous)\s+month)")
_SPEND = re.compile(
    r"^(?:(?:show|tell|give)(?:\s+me)?\s+|list\s+)?(?:what|how\s+much)\s+(?:money\s+)?(?:(?:did|have|had)\s+)?i\s+"
    r"(?:spent|spend|paid|pay)(?:\s+(?:in\s+total|altogether|total|so\s+far))?(?:\s+" + _WHEN_SPEND + r")?$", re.I)
_SPEND2 = re.compile(
    r"^(?:(?:show|tell|give)(?:\s+me)?\s+|list\s+|what\s+(?:is|was|are|were)\s+|what's\s+)?(?:all\s+(?:of\s+)?)?"
    r"(?:my|the)\s+(?:spending|expenses|expences|costs|total\s+spending)\s+" + _WHEN_SPEND + r"$", re.I)
_MED = re.compile(
    r"^(?:did|have)\s+i\s+(?:already\s+)?(?:remember(?:ed)?\s+(?:to\s+take\s+)?|(?:had|have|get|got|use|used|"
    r"swallow(?:ed)?|pop(?:ped)?|do|done)\s+)(?P<rest>.+)$", re.I)
_HELP = re.compile(
    r"^(?:what\s+(?:can\s+i\s+(?:ask|tell|say\s+to)\s+you|do\s+you\s+do|are\s+you\s+able\s+to\s+do|things\s+can\s+you\s+do|"
    r"are\s+your\s+commands|commands\s+do\s+you\s+(?:have|know))|how\s+do\s+i\s+use\s+you|help\s+me(?:\s+out)?|"
    r"what\s+do\s+you\s+know\s+how\s+to\s+do)$", re.I)

_DRUG_CACHE = {"at": 0.0, "rows": None}


def _drug_rows():
    """Masterlist drugs (read-only), cached a minute. [] when the DB can't be reached."""
    now = time.time()
    if _DRUG_CACHE["rows"] is not None and now - _DRUG_CACHE["at"] < 60:
        return _DRUG_CACHE["rows"]
    rows = []
    try:
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(dbname=DB_NAME, row_factory=dict_row, connect_timeout=3) as conn:
            conn.read_only = True
            rows = conn.execute("SELECT drug_id, name, classification FROM drugs").fetchall()
    except Exception:                                   # noqa: BLE001
        rows = []
    _DRUG_CACHE.update(at=now, rows=rows)
    return rows


def _med_ok(canon):
    import med_taken
    p = med_taken.parse(canon)
    if not p:
        return False
    med_taken.resolve(p, _drug_rows())
    return p.get("resolve") in ("drug", "class", "all")


def rephrase(text):
    """{'canonical', 'rule'} when a known command was said another way, else None."""
    t = strip_filler(text)
    if not t or len(t.split()) > 16:
        return None
    m = _HELP.match(t)
    if m:
        return {"canonical": "What are the commands", "rule": "help"}
    m = _MED.match(t)
    if m:
        canon = "Did I take " + m.group("rest")
        try:
            if _med_ok(canon):
                return {"canonical": canon, "rule": "medication"}
        except Exception:                               # noqa: BLE001
            pass
        return None
    m = _SPEND.match(t) or _SPEND2.match(t)
    if m:
        import expense_report
        when = (m.group("when") or "").strip()
        when = re.sub(r"^(?:in|for|during|over|from)\s+", "", when, flags=re.I)
        canon = "List all my expenses" + (f" for {when}" if when else "")
        p = expense_report.parse(canon)
        if p and (p["month"] is not None or not when):
            return {"canonical": canon, "rule": "spending"}
        return None
    m = _MONTH_LIST.match(t)
    if m:
        thing = m.group("thing").lower()
        when = m.group("when").strip()
        tot = " totals only" if m.group("tot") else ""
        if re.match(_RECEIPT_W + r"$", thing):
            import receipt_month as mod
            canon = f"List my receipts for {when}{tot}"
        else:
            import purchase_month as mod
            canon = f"List my paid purchases for {when}{tot}"
        if mod.parse(canon):
            return {"canonical": canon, "rule": "month_list"}
        return None
    if _RECEIPTS_ALL.match(t):
        return {"canonical": "List my receipts", "rule": "receipts_word"}
    m = _NAV.match(t)
    if m:
        canon = resolve_screen(m.group("area"))
        if canon:
            return {"canonical": canon, "rule": "screen"}
    return None


# --------------------------------------------------------------------- catalog
def screen_choices():
    names = []
    try:
        from blueprints import page_nav
        for item in page_nav.launchers():
            label = item[1] if isinstance(item, (list, tuple)) else (item.get("label") if isinstance(item, dict) else str(item))
            if label and not re.search(r"exit|shut|quit|restart|reboot|power", label, re.I):
                names.append(label)
    except Exception:                                   # noqa: BLE001
        pass
    return names + ["Drug Calendar", "Workout Calendar"]


COMMAND_AREAS = ("drugs", "notes", "workouts", "labs", "receipts", "purchasing", "money", "slack", "phrasing", "calendar")
_FREE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ,.:'/&+-]{0,59}$")


def _free(v):
    v = re.sub(r"\s+", " ", str(v or "")).strip()
    return v if v and _FREE.match(v) else None


def _bool(v):
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


# name: (description, slots {name: help}, required slots, changes_data, builder)
def _b_screen(s):
    area = s.get("area")
    if area == "Drug Calendar":
        return "Pull up drug calendar"
    if area == "Workout Calendar":
        return "Pull up workout calendar"
    return f"Go to {area}"


INTENTS = {
    "open_screen": ("Open one of Albert's screens.", {"area": "one of the screen names listed"}, ("area",), False, _b_screen),
    "receipts_month": ("List receipts for one month.", {"month": "e.g. November 2026, this month, last month", "totals_only": "true or false"},
                       ("month",), False, lambda s: f"List my receipts for {s['month']}" + (" totals only" if _bool(s.get("totals_only")) else "")),
    "receipts_all": ("List all receipts.", {}, (), False, lambda s: "List my receipts"),
    "paid_purchases_month": ("List paid (closed) purchase orders for one month.", {"month": "e.g. November 2026", "totals_only": "true or false"},
                             ("month",), False, lambda s: f"List my paid purchases for {s['month']}" + (" totals only" if _bool(s.get("totals_only")) else "")),
    "expenses": ("Total expenses: receipts plus paid purchases, all time or one month (what I spent).", {"month": "optional, e.g. November 2026, last month"},
                 (), False, lambda s: "List all my expenses" + (f" for {s['month']}" if s.get("month") else "")),
    "med_taken": ("Whether I took a drug or medication on a day or over a range, from the drug log.",
                  {"drug": "drug name as said, optional", "when": "today, yesterday, on December 10, this week, last week, last 7 days, this month; optional"},
                  (), False, lambda s: f"Did I take {s.get('drug') or 'my meds'} {s.get('when') or 'today'}"),
    "meds_logged_on_day": ("Which drugs were logged on a day.", {"when": "today, yesterday, on December 10"}, (), False,
                           lambda s: f"What did I take {s.get('when') or 'today'}"),
    "what_am_i_taking": ("The drugs I am currently taking.", {}, (), False, lambda s: "What am I taking"),
    "am_i_on": ("Whether I am on a given drug.", {"drug": "drug name"}, ("drug",), False, lambda s: f"Am I on {s['drug']}"),
    "drug_masterlist": ("The drug masterlist (catalogue of drugs).", {}, (), False, lambda s: "What's in my masterlist"),
    "lab_readings": ("Recent lab readings for one test, e.g. LDL, HDL, glucose.", {"test": "lab test name"}, ("test",), False,
                     lambda s: f"List my last readings for {s['test']}"),
    "lab_highest": ("My highest reading for one lab test and when.", {"test": "lab test name"}, ("test",), False,
                    lambda s: f"What was my highest {s['test']} reading"),
    "lab_reports_list": ("List my lab reports.", {}, (), False, lambda s: "List my lab reports"),
    "last_lab_report": ("When my last lab report was.", {}, (), False, lambda s: "When was my last lab report"),
    "notes_list": ("List my notes.", {}, (), False, lambda s: "List my notes"),
    "notes_about": ("List my notes about a topic.", {"topic": "topic words"}, ("topic",), False, lambda s: f"List my notes about {s['topic']}"),
    "upcoming": ("Dated items coming up from my notes.", {}, (), False, lambda s: "What's coming up"),
    "workout_today": ("What workout I did today.", {}, (), False, lambda s: "What did I do today"),
    "workout_count": ("How many workouts in a period.", {"period": "this month, last month, this year"}, (), False,
                      lambda s: f"How many workouts {s.get('period') or 'this month'}"),
    "last_workout": ("When my last workout was.", {}, (), False, lambda s: "When was my last workout"),
    "news": ("Read the daily news digest.", {}, (), False, lambda s: "Give me the news"),
    "email_unread": ("List my unread email.", {}, (), False, lambda s: "List my email"),
    "commands_list": ("Albert's list of commands, optionally for one area.", {"area": "drugs, notes, workouts, labs, receipts, purchasing, money, slack, phrasing, calendar; optional"},
                      (), False, lambda s: f"What are the {s['area']} commands" if s.get("area") else "What are the commands"),
    "list_things": ("List items of another kind I keep, e.g. vendors, playlists, categories.", {"thing": "plural noun"}, ("thing",), False,
                    lambda s: f"List my {s['thing']}"),
    "unmatched_phrases": ("Show phrases Albert did not understand.", {}, (), False, lambda s: "Show unmatched phrases"),
    "take_note": ("Start dictating a new note.", {}, (), True, lambda s: "Take a note"),
    "add_drug": ("Add a drug to the masterlist.", {"name": "drug name, optional"}, (), True,
                 lambda s: f"Add {s['name']} to the masterlist" if s.get("name") else "Add a drug"),
    "calendar_read": ("What is on my Google Calendar (read-only), for a day or period.",
                      {"when": "today, tomorrow, this week, next week, on Friday, on December 20; default today"}, (), False,
                      lambda s: "What's on my calendar " + (s.get("when") or "today")),
    "calendar_add": ("Add an event to my Google Calendar (asks me to confirm).",
                     {"title": "what the event is", "when": "day and time, e.g. tomorrow at 3 PM, on Friday at noon"}, ("title", "when"), True,
                     lambda s: f"Add {s['title']} to my calendar {s['when']}"),
    "remind_me": ("Set a reminder for me on my Google Calendar (asks me to confirm).",
                  {"title": "what to remind me about, e.g. call Mom", "when": "e.g. tomorrow at 3 PM, in 30 minutes"}, ("title", "when"), True,
                  lambda s: f"Remind me to {s['title']} {s['when']}"),
    "add_item_to_note": ("Add an item to an existing note or list.", {"item": "what to add", "note": "note title"}, ("item", "note"), True,
                         lambda s: f"Add {s['item']} to my {s['note']}"),
}
# Never reachable from the fallback, whatever the model says.
FORBIDDEN = re.compile(
    r"\b(?:exit|shut\s*down|shutdown|power\s*off|turn\s+off|reboot|restart|quit|good\s*bye|bye|sleep|mute|unmute|"
    r"(?:send|reply|repli|forward|delet|trash|remov|eras|wip|import|unsubscrib|cancel|reschedul|renam)\w*|mov(?:e|ed|ing)|mark\s+(?:as\s+)?paid|pay|buy|"
    r"order\s+now|drop|ollama|kill|stop)\b", re.I)


def describe_catalog():
    lines = []
    for name, (desc, slots, req, changes, _b) in INTENTS.items():
        sl = ", ".join(f"{k}{'' if k in req else '?'}: {v}" for k, v in slots.items())
        lines.append(f"- {name}({sl}): {desc}" if sl else f"- {name}: {desc}")
    lines.append("- none: anything else (general questions, chit-chat, requests not listed).")
    return "\n".join(lines)


def validate(obj):
    """(result dict, None) when the model's JSON is usable, else (None, reason).

    result: intent, slots, canonical, changes_data, confidence, runner_up, runner_up_confidence."""
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except Exception:                               # noqa: BLE001
            return None, "not json"
    if not isinstance(obj, dict):
        return None, "not an object"
    intent = str(obj.get("intent") or "none").strip()
    try:
        conf = float(obj.get("confidence", 0))
    except (TypeError, ValueError):
        return None, "bad confidence"
    conf = max(0.0, min(1.0, conf))
    ru = str(obj.get("runner_up") or "none").strip()
    try:
        ru_conf = max(0.0, min(1.0, float(obj.get("runner_up_confidence", 0) or 0)))
    except (TypeError, ValueError):
        ru_conf = 0.0
    if intent == "none":
        return {"intent": "none", "slots": {}, "canonical": None, "changes_data": False, "confidence": conf,
                "runner_up": ru, "runner_up_confidence": ru_conf}, None
    if intent not in INTENTS:
        return None, f"unknown intent {intent[:40]}"
    desc, spec, req, changes, build = INTENTS[intent]
    raw = obj.get("slots") or {}
    if not isinstance(raw, dict):
        return None, "slots not an object"
    slots = {}
    for k, v in raw.items():
        if k not in spec:
            return None, f"unknown slot {str(k)[:30]}"
        if v is None or v == "" or v is False and k != "totals_only":
            continue
        if k == "totals_only":
            slots[k] = _bool(v)
            continue
        fv = _free(v)
        if fv is None:
            return None, f"bad value for {k}"
        slots[k] = fv
    for k in req:
        if not slots.get(k):
            return None, f"missing {k}"
    if intent == "open_screen":
        choices = {c.lower(): c for c in screen_choices()}
        a = choices.get(slots["area"].lower())
        if a is None:
            canon = resolve_screen(slots["area"])
            if not canon:
                return None, "unknown screen"
            slots["area"] = canon.split(" ", 2)[-1] if canon.startswith("Go to ") else (
                "Drug Calendar" if "drug" in canon else "Workout Calendar")
        else:
            slots["area"] = a
    if intent == "commands_list" and slots.get("area") and slots["area"].lower() not in COMMAND_AREAS:
        return None, "unknown command area"
    canon = build(slots)
    if FORBIDDEN.search(canon):
        return None, "forbidden action"
    ok, why = _canonical_ok(intent, canon)
    if not ok:
        return None, why
    return {"intent": intent, "slots": slots, "canonical": canon, "changes_data": changes, "confidence": conf,
            "runner_up": ru if ru in INTENTS or ru == "none" else "none", "runner_up_confidence": ru_conf}, None


def _canonical_ok(intent, canon):
    """The phrase must be one the exact layer understands (checked with its own parser)."""
    try:
        if intent == "open_screen":
            if canon.startswith("Pull up"):
                return True, None
            from blueprints import page_nav
            hit = page_nav.interpret(canon)
            return (bool(hit and hit.get("ok")), "screen not found")
        if intent == "receipts_month":
            import receipt_month
            return (receipt_month.parse(canon) is not None, "month not understood")
        if intent == "paid_purchases_month":
            import purchase_month
            return (purchase_month.parse(canon) is not None, "month not understood")
        if intent == "expenses":
            import expense_report
            p = expense_report.parse(canon)
            return (p is not None and (p["month"] is not None or canon == "List all my expenses"), "month not understood")
        if intent in ("calendar_read", "calendar_add", "remind_me"):
            import gcal_parse
            cmd = gcal_parse.parse_command(canon)
            want = {"calendar_read": "read", "calendar_add": "create", "remind_me": "remind"}[intent]
            if not cmd or cmd["op"] != want:
                return False, "calendar sentence not understood"
            if want != "read" and not (cmd.get("title") and (cmd["when"]["has_date"] or cmd["when"]["has_time"])):
                return False, "calendar day or time not understood"
            return True, None
        if intent in ("med_taken", "meds_logged_on_day"):
            import med_taken
            return (med_taken.parse(canon) is not None, "medication question not understood")
    except Exception as e:                              # noqa: BLE001
        return False, f"check failed: {e!r}"[:80]
    return True, None


def decide(v):
    """'run' | 'clarify' | 'none' for a validated result."""
    if v is None or v["intent"] == "none" or v["confidence"] < ASK_AT:
        return "none"
    if v["changes_data"]:
        return "clarify"
    close = v["runner_up"] not in ("none", v["intent"]) and v["confidence"] - v["runner_up_confidence"] < MARGIN
    if v["confidence"] >= RUN_AT and not close:
        return "run"
    return "clarify"


def clarify_line(v):
    c = v["canonical"]
    if v["changes_data"]:
        return f"Did you mean: {c}? That changes your data, so say yes to go ahead, or no."
    return f"Did you mean: {c}? Say yes or no."


_YES = re.compile(r"^\s*(?:yes|yeah|yep|yup|yea|sure|correct|right|exactly|affirmative|do\s+it|go\s+ahead|please\s+do|"
                  r"that's\s+right|that\s+is\s+right|that's\s+it|ok|okay)\b(?:[\s,.!]+(?:sir|please|albert|do\s+it|thanks))*[\s.!]*$", re.I)
_NO = re.compile(r"^\s*(?:no|nope|nah|wrong|cancel|never\s*mind|not\s+that(?:\s+one)?|no\s+thanks?|no\s+thank\s+you|don't|do\s+not)"
                 r"(?:[\s,.!]+(?:sir|albert|thanks|thank\s+you))*[\s.!]*$", re.I)


def is_yes(text):
    return bool(_YES.match(_fold(text)))


def is_no(text):
    return bool(_NO.match(_fold(text)))


# ----------------------------------------------------------------------- model
SYSTEM = """You map ONE sentence said to Albert, a personal assistant, onto ONE intent from a fixed catalog.
Reply with JSON only, exactly these keys:
{"intent": "<catalog name or none>", "slots": {...}, "confidence": <0.0-1.0>, "runner_up": "<catalog name or none>", "runner_up_confidence": <0.0-1.0>}
Rules:
- Choose "none" for general-knowledge questions, chit-chat, advice, anything about the world, or any request the catalog does not cover. When unsure, choose "none".
- Never invent intents or slots. Use only the slots listed for the chosen intent; leave out slots that were not said.
- Copy slot values from the sentence (a month like "November", a drug name, a test name like "LDL").
- confidence is how sure you are that the sentence asks for exactly that intent.
Examples:
"bring up blood work" -> {"intent": "open_screen", "slots": {"area": "Lab Records Database"}, "confidence": 0.9, "runner_up": "lab_reports_list", "runner_up_confidence": 0.3}
"what was the damage in november" -> {"intent": "expenses", "slots": {"month": "November"}, "confidence": 0.8, "runner_up": "receipts_month", "runner_up_confidence": 0.4}
"did my statin get logged yesterday" -> {"intent": "med_taken", "slots": {"drug": "statin", "when": "yesterday"}, "confidence": 0.8, "runner_up": "none", "runner_up_confidence": 0.1}
"what have I got on tomorrow" -> {"intent": "calendar_read", "slots": {"when": "tomorrow"}, "confidence": 0.85, "runner_up": "none", "runner_up_confidence": 0.1}
"don't let me forget to call mum at five tomorrow" -> {"intent": "remind_me", "slots": {"title": "call mum", "when": "tomorrow at 5 PM"}, "confidence": 0.8, "runner_up": "calendar_add", "runner_up_confidence": 0.3}
"who won the world cup in 2022" -> {"intent": "none", "slots": {}, "confidence": 0.95, "runner_up": "none", "runner_up_confidence": 0.0}
"""


def intent_model_loaded(model=None):
    """True if Ollama has the intent model in memory now; None if that can't be told."""
    import json as _json
    import urllib.request
    model = model or MODEL
    host = OLLAMA_HOST if "://" in OLLAMA_HOST else "http://" + OLLAMA_HOST
    try:
        with urllib.request.urlopen(host.rstrip("/") + "/api/ps", timeout=2) as resp:
            names = {m.get("name") or m.get("model") for m in _json.load(resp).get("models", [])}
    except Exception:                                   # noqa: BLE001
        return None
    base = model if ":" in model else model + ":latest"
    return base in names or model in names


def classify(text, client=None, model=None, today=None, on_warmup=None):
    """Ask the local model. {'obj', 'raw', 'ms', 'error', 'model'}; obj None on any failure.

    on_warmup, when given, is called once with WARMUP_NOTICE if the call is still
    waiting after WARMUP_AFTER_S and the intent model was not loaded when it began."""
    t0 = time.perf_counter()
    model = model or MODEL
    watch = None
    if on_warmup is not None:
        import threading
        cold = intent_model_loaded(model) is False
        if cold:
            def _notify():
                try:
                    on_warmup(WARMUP_NOTICE)
                except Exception:                       # noqa: BLE001
                    pass
            watch = threading.Timer(WARMUP_AFTER_S, _notify)
            watch.daemon = True
            watch.start()
    today = today or datetime.date.today()
    # The fixed part (rules, screens, catalog) is the whole system message, so Ollama can
    # reuse it between calls; only the date and the sentence change.
    system = SYSTEM + "\nScreen names: " + "; ".join(screen_choices()) + "\n\nCatalog:\n" + describe_catalog()
    user = f"Today is {today:%A, %B %d, %Y}.\nSentence: \"{text}\""
    try:
        if client is None:
            import ollama
            client = ollama.Client(host=OLLAMA_HOST, timeout=TIMEOUT_S)
        resp = client.chat(model=model, messages=[{"role": "system", "content": system},
                                                  {"role": "user", "content": user}],
                           format="json", options={"temperature": 0, "num_predict": 160},
                           keep_alive=os.environ.get("ALBERT_INTENT_KEEP_ALIVE") or -1)
        msg = resp["message"] if isinstance(resp, dict) else resp.message
        raw = msg["content"] if isinstance(msg, dict) else msg.content
    except Exception as e:                              # noqa: BLE001 -- Ollama down / timeout
        if watch is not None:
            watch.cancel()
        return {"obj": None, "raw": None, "ms": round((time.perf_counter() - t0) * 1000),
                "error": repr(e)[:200], "model": model}
    if watch is not None:
        watch.cancel()
    ms = round((time.perf_counter() - t0) * 1000)
    try:
        obj = json.loads(raw)
    except Exception:                                   # noqa: BLE001
        return {"obj": None, "raw": (raw or "")[:300], "ms": ms, "error": "not json", "model": model}
    return {"obj": obj, "raw": (raw or "")[:300], "ms": ms, "error": None, "model": model}


# ------------------------------------------------------------------------- log
def log_event(entry, path=None):
    path = path or LOG_PATH
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": datetime.datetime.now().isoformat(timespec="seconds"), **entry}) + "\n")
    except OSError:
        pass


def read_log(path=None, limit=None):
    path = path or LOG_PATH
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out[-limit:] if limit else out


def log_view(n=10, path=None):
    """(display, speech) for 'Show unmatched phrases'."""
    rows = read_log(path)
    if not rows:
        s = "No unmatched phrases logged yet."
        return s, [s]
    counts = {}
    for r in rows:
        k = _norm(r.get("phrase"))
        if k:
            counts[k] = counts.get(k, 0) + 1
    recent = rows[-n:][::-1]
    lines = [f"Unmatched phrases: {len(rows)} logged. Latest {len(recent)}:"]
    for r in recent:
        conf = r.get("confidence")
        conf_s = f"{conf:.2f}" if isinstance(conf, (int, float)) else "-"
        lines.append(f"- {r.get('ts', '')[:16].replace('T', ' ')} | \"{r.get('phrase', '')}\" -> "
                     f"{r.get('intent') or 'none'} ({conf_s}) | {r.get('outcome', '')}"
                     + (f" | {r['canonical']}" if r.get("canonical") else ""))
    common = sorted(((c, k) for k, c in counts.items() if c > 1), reverse=True)[:5]
    if common:
        lines.append("Said more than once: " + "; ".join(f"\"{k}\" x{c}" for c, k in common))
    speech = f"{len(rows)} unmatched phrases logged. The latest: " + "; ".join(
        f"{r.get('phrase', '')}, {r.get('outcome', '')}" for r in recent[:5]) + "."
    return "\n".join(lines), [speech]


if __name__ == "__main__":
    if "--log" in sys.argv:
        print(log_view(50)[0])
    elif "--catalog" in sys.argv:
        print(describe_catalog())
    else:
        for q in sys.argv[1:]:
            print(q, "->", rephrase(q))
