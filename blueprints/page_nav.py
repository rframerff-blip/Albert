"""Albert "Go to" / "Pull up" navigation to the home page's green launchers.

The target list is read from the `btn primary` links in hippocampus_ui.HOME, so
a new green home button is a spoken target without a second registry. Extra
spoken aliases (labs, medications, purchases, …) live here.

A command is a whole utterance that starts with a navigation verb and then a
name. A name that matches a launcher opens that screen; a short unknown name
after go-to / pull-up is "I don't have a page called X" (no list). Anything
else, including ordinary questions, falls through.
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

import speech_normalize

# Query string carried so Exit can come back to Albert on screens that honor it.
RETURN_TO = "albert"

# When url_for has no app/request context (unit tests, a bare call).
FALLBACK_PATHS = {
    "ask.home": "/ask/",
    "voice.page": "/voice",
    "notes.index": "/notes/",
    "gcal.index": "/calendar/",
    "money.index": "/money",
    "purchasing.index": "/purchasing/",
    "receipts.index": "/receipts/",
    "general_documents.index": "/general-documents/",
    "patients": "/patients",
    "labs.index": "/labs/",
    "drugs.tracking": "/drugs/",
    "workouts.log": "/workouts/",
}

# Spoken forms that the button label alone would miss. Keys are Flask endpoints.
EXTRA_ALIASES = {
    "ask.home": (
        "ask", "ask a question", "ask question", "question", "questions",
        "ask page", "ask screen",
    ),
    "voice.page": ("albert", "albert page", "albert screen"),
    "notes.index": ("note", "notes", "notes page", "notes screen"),
    "gcal.index": (
        "calendar", "my calendar", "google calendar", "my google calendar", "calendar page",
        "calendar screen", "schedule", "my schedule", "agenda", "my agenda", "reminders",
    ),
    "money.index": (
        "money", "money machine", "money machines", "moneymachine",
        "money-machine", "mooney machine", "money screen", "money page",
    ),
    "purchasing.index": (
        "purchasing", "purchase", "purchases", "purchasing page",
        "purchasing screen",
    ),
    "receipts.index": (
        "receipt", "receipts", "receipts page", "receipts screen",
        "expense receipts",
    ),
    "general_documents.index": (
        "general documents", "general document", "documents", "document",
        "general documents page", "general documents screen",
        "documents page", "documents screen", "document converter",
    ),
    "patients": (
        "patient", "patients", "patient page", "patients page",
        "patients screen",
    ),
    "labs.index": (
        "lab records database", "lab record database",
        "lab report database", "lab reports database",
        "labs", "lab", "lab records", "lab record", "lab reports", "lab report",
        "labs database", "lab database", "laboratory records database",
        "laboratory report database", "laboratory records", "laboratory reports",
    ),
    "drugs.tracking": (
        "drug database", "drugs database", "drug", "drugs",
        "medication", "medications", "medication database",
        "medications database", "meds", "meds database",
        "drug records", "drugs records",
    ),
    "workouts.log": (
        "workout database", "workouts database", "workout", "workouts",
        "workout db", "workouts db", "work out database", "work outs database",
        "work-out database", "work out", "work outs",
    ),
}

# Session-end and reserved names: never treat these as a page (known or unknown).
_RESERVED = frozenset({
    "sleep", "bed", "grok", "grock", "groc", "grog", "groke", "growk",
    "gronk", "grawk",
})
_GROKISH = re.compile(
    r"^(?:grok|grock|groc|grog|groke|growk|gronk|grawk)\b", re.I)

# Extra words mean this is a sentence, not a page name: fall through.
_CLAUSE = re.compile(
    r"\b(?:and|then|because|about|whether|if|what|why|how|when|where|who|"
    r"which|whose|whom|that|for|on|in|at|from|with|of|into|onto|over|under|"
    r"by|via|without|versus|vs)\b", re.I)

_LEAD = (
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
)
# go to / go too / go 2 / goto / go2; pull up / pull of / pullup / pull-up;
# bring up; take me to. "open" and "show me" are cheaper verbs: known targets only.
_STRICT = (
    r"go\s*(?:to|too|2)|goto|go2|pull[\s-]*(?:up|of)|bring[\s-]*up|"
    r"take\s+me\s+to"
)
_SOFT = r"open(?:\s+up)?|show\s+me"
_NAV = re.compile(
    _LEAD
    + rf"(?P<verb>{_STRICT}|{_SOFT})\s+"
    + r"(?:(?:the|my|an?)\s+)?"
    + r"(?P<name>.+?)"
    + r"(?:\s+(?:screens?|pages?))?"
    + r"(?:\s+(?:please|now|for\s+me))?"
    + r"[\s,.!?]*$",
    re.I)
_STRICT_VERB = re.compile(rf"^(?:{_STRICT})$", re.I)

_BTN = re.compile(
    r'<a\s+class="btn primary"\s+href="\{\{\s*url_for\(\s*[\'"]([^\'"]+)[\'"]'
    r"\s*\)\s*\}\}\"\s*>\s*([^<]+?)\s*</a>",
    re.I,
)

_UI = Path(__file__).resolve().parents[1] / "hippocampus_ui.py"
_CACHE = {"stamp": None, "items": (), "aliases": {}}


def _clean_label(raw):
    s = html.unescape(raw or "")
    s = s.replace("→", " ").replace("\u2192", " ")
    s = re.sub(r"\s+", " ", s).strip(" \t-–—")
    return s


def _norm(s):
    s = html.unescape(s or "").lower()
    s = s.replace("→", " ")
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(?:the|my|an?)\s+", "", s)
    s = re.sub(r"\s+(?:screens?|pages?)$", "", s)
    s = re.sub(r"\bwork\s+outs\b", "workouts", s)
    s = re.sub(r"\bwork\s+out\b", "workout", s)
    return s


def _plural_variants(phrase):
    words = (phrase or "").split()
    if not words:
        return set()
    last = words[-1]
    forms = {last}
    if last.endswith("ies") and len(last) > 3:
        forms.add(last[:-3] + "y")
        forms.add(last[:-1])
    elif last.endswith("ses") and len(last) > 3:
        forms.add(last[:-2])
        forms.add(last[:-1])
    elif last.endswith("s") and not last.endswith("ss") and len(last) > 1:
        forms.add(last[:-1])
    else:
        forms.add(last + "s")
        if last.endswith("y") and len(last) > 1 and last[-2] not in "aeiou":
            forms.add(last[:-1] + "ies")
    head = words[:-1]
    return {" ".join(head + [f]) if head else f for f in forms}


def _record_report_variants(phrase):
    out = {phrase}
    if "records" in phrase:
        out.add(phrase.replace("records", "reports"))
        out.add(phrase.replace("records", "report"))
    elif re.search(r"\brecord\b", phrase):
        out.add(re.sub(r"\brecord\b", "report", phrase))
        out.add(re.sub(r"\brecord\b", "reports", phrase))
    if "reports" in phrase:
        out.add(phrase.replace("reports", "records"))
        out.add(phrase.replace("reports", "record"))
    elif re.search(r"\breport\b", phrase):
        out.add(re.sub(r"\breport\b", "record", phrase))
        out.add(re.sub(r"\breport\b", "records", phrase))
    return out


def _strip_database(phrase):
    return re.sub(r"\s+(?:databases?|dbs?)$", "", phrase).strip()


def _aliases_for(endpoint, label):
    base = _norm(label)
    aliases = {base} | _plural_variants(base)
    aliases |= {v for a in list(aliases) for v in _record_report_variants(a)}
    aliases |= {_strip_database(a) for a in list(aliases)}
    aliases |= {_norm(x) for x in EXTRA_ALIASES.get(endpoint, ())}
    aliases.discard("")
    return aliases


def _home_source(source=None):
    if source is not None:
        return source
    if getattr(sys, "frozen", False):
        # A packaged app has the module, not its .py file.
        from hippocampus_ui import HOME
        return HOME
    try:
        text = _UI.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^HOME = r?\"\"\"(.*?)\"\"\"", text, re.M | re.S)
    return m.group(1) if m else ""


def load_launchers(source=None):
    """Green home-page launchers: (endpoint, label) in HOME order."""
    items = []
    seen = set()
    for ep, raw in _BTN.findall(_home_source(source)):
        label = _clean_label(raw)
        if not ep or not label or ep in seen:
            continue
        seen.add(ep)
        items.append((ep, label))
    # 2026-12-09: the Receipts button moved from the home screen to the Purchasing New Order page.
    # Keep it as a voice launcher ("go to receipts"), right after Purchasing.
    for ep, label, after in (EXTRA_LAUNCHERS if source is None else ()):
        if ep in seen:
            continue
        idx = next((i + 1 for i, (e, _) in enumerate(items) if e == after), len(items))
        items.insert(idx, (ep, label))
        seen.add(ep)
    return tuple(items)


# (endpoint, label, insert after this endpoint) for launchers no longer on the home screen.
EXTRA_LAUNCHERS = (("receipts.index", "Receipts", "purchasing.index"),)


def _catalog(source=None):
    """Launcher list and alias -> (endpoint, label). Reloads if HOME changes."""
    if source is not None:
        items = load_launchers(source)
        aliases = {}
        for ep, label in items:
            for a in _aliases_for(ep, label):
                aliases.setdefault(a, (ep, label))
        return items, aliases
    try:
        stamp = _UI.stat().st_mtime_ns
    except OSError:
        stamp = None
    if _CACHE["items"] and _CACHE["stamp"] == stamp:
        return _CACHE["items"], _CACHE["aliases"]
    items = load_launchers()
    aliases = {}
    for ep, label in items:
        for a in _aliases_for(ep, label):
            aliases.setdefault(a, (ep, label))
    _CACHE["stamp"] = stamp
    _CACHE["items"] = items
    _CACHE["aliases"] = aliases
    return items, aliases


def launchers():
    return _catalog()[0]


def navigate_url(endpoint):
    """Same-tab path, with return_to=albert. Fallback when url_for has no app."""
    try:
        from flask import url_for
        return url_for(endpoint, return_to=RETURN_TO)
    except Exception:                                          # noqa: BLE001
        path = FALLBACK_PATHS.get(endpoint) or ("/" + endpoint.replace(".", "/"))
        sep = "&" if "?" in path else "?"
        return f"{path}{sep}return_to={RETURN_TO}"


def confirm_line(label):
    return f"Opening {label}, sir."


def unknown_line(name):
    return f"I don't have a page called {name}."


def _spoken_name(raw):
    s = re.sub(r"\s+", " ", (raw or "").strip().strip(".,!?"))
    return s


def _lookup(name, aliases):
    key = _norm(name)
    if not key:
        return None
    found = aliases.get(key)
    if found:
        return found
    stripped = _strip_database(key)
    if stripped and stripped != key:
        return aliases.get(stripped)
    return None


def _too_long_or_clausal(name):
    words = _norm(name).split()
    if len(words) > 6:
        return True
    if _CLAUSE.search(_norm(name)):
        return True
    if "?" in (name or ""):
        return True
    return False


def interpret(text, note_open=False, source=None):
    """Parse a go-to / pull-up utterance.

    Returns a dict when this command should answer (open a page, or say the
    name is unknown). None means fall through to the usual lookup.
    """
    if note_open:
        return None
    m = _NAV.match(speech_normalize.fold_command_punct(text or ""))
    if not m:
        return None
    raw = _spoken_name(m.group("name"))
    if not raw:
        return None
    key = _norm(raw)
    if not key or key in _RESERVED or _GROKISH.match(key):
        return None
    # "Go to <title> note" and "Go to my note <title>" open that note
    # (voice.note_nav). "Go to Notes" stays a page.
    words = key.split()
    if len(words) >= 2 and (words[-1] in ("note", "notes") or words[0] in ("note", "notes")):
        return None
    items, aliases = _catalog(source)
    if not items:
        return None
    found = _lookup(raw, aliases)
    if found:
        endpoint, label = found
        return {
            "ok": True,
            "endpoint": endpoint,
            "label": label,
            "name": raw,
            "line": confirm_line(label),
            "url": navigate_url(endpoint),
            "kind": "page_nav",
        }
    # "open" / "show me" without a known target stay ordinary language.
    if not _STRICT_VERB.match(m.group("verb").strip()):
        return None
    if _too_long_or_clausal(raw):
        return None
    return {
        "ok": False,
        "name": raw,
        "line": unknown_line(raw),
        "kind": "page_nav",
    }


def is_command(text, note_open=False, source=None):
    """True when interpret would handle this utterance (known or unknown)."""
    return interpret(text, note_open=note_open, source=source) is not None
