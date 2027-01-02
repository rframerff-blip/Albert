"""Safe Exit destinations for Hippocampus screens.

Only the top-level Hippocampus Exit (POST /exit → stop_server) stops the
process. Every other Exit button goes back to the screen that opened the
current one, or to a known parent in the screen hierarchy.

Targets are a small set of keys, never a raw URL, so Exit cannot be turned
into an open redirect and cannot land on the shutdown route.
"""
from urllib.parse import urlparse

from flask import redirect, request, url_for

# key -> Flask endpoint. "albert" is Albert's page, the usual voice caller.
TARGETS = {
    "home": "home",
    "albert": "voice.page",
    "drugs": "drugs.tracking",
    "workouts": "workouts.log",
    "notes": "notes.index",
    "labs": "labs.index",
    "ask": "ask.home",
    "purchasing": "purchasing.index",
    "llm": "llm.home",
    "money": "money.index",
    "receipts": "receipts.index",
    "general_documents": "general_documents.index",
    "patients": "patients",
}

# Same-origin Referer path prefix -> key. Longer prefixes first.
REFERRER_PATHS = (
    ("/voice", "albert"),
    ("/drugs", "drugs"),
    ("/workouts", "workouts"),
    ("/notes", "notes"),
    ("/labs", "labs"),
    ("/ask", "ask"),
    ("/purchasing", "purchasing"),
    ("/llm", "llm"),
    ("/money", "money"),
    ("/receipts", "receipts"),
    ("/general-documents", "general_documents"),
    ("/patients", "patients"),
    ("/lab", "home"),
)


def normalize_key(value):
    """'' if value is missing or not a known key."""
    key = (value or "").strip().lower()
    if key == "voice":
        key = "albert"
    return key if key in TARGETS else ""


def key_from_request():
    """Explicit return_to, or labs' back=albert, on the query string or form."""
    key = normalize_key(request.values.get("return_to"))
    if key:
        return key
    back = (request.values.get("back") or "").strip().lower()
    if back == "albert":
        return "albert"
    return ""


def key_from_referrer():
    """Same-origin Referer mapped to a key, if it is not the current screen."""
    ref = request.headers.get("Referer") or request.referrer
    if not ref:
        return ""
    parsed = urlparse(ref)
    if parsed.scheme and parsed.scheme not in ("http", "https"):
        return ""
    if parsed.netloc and parsed.netloc != request.host:
        return ""
    path = parsed.path or "/"
    cur = request.path or ""
    if path.rstrip("/") == cur.rstrip("/"):
        return ""
    if path == "/" or path == "":
        return "home"
    for prefix, key in REFERRER_PATHS:
        if path == prefix or path.startswith(prefix + "/"):
            return key
    return ""


def resolve_key(default="home", module=None):
    """Pick the Exit target key.

    1. explicit return_to / back=albert
    2. same-origin referrer, but not when it is the current module's front door
       (so a tab inside Drugs does not Exit to itself after you came from
       another Drugs tab)
    3. the given default (then home)
    """
    key = key_from_request()
    if key:
        if module == "receipts" and key == "purchasing":
            return "home"
        return key
    ref = key_from_referrer()
    if module == "receipts" and ref == "purchasing":
        return "home"
    if ref and ref != module:
        return ref
    return normalize_key(default) or "home"


def keep(key):
    """Kwargs to persist a resolved key on a redirect or url_for call."""
    key = normalize_key(key)
    return {"return_to": key} if key else {}


def url(default="home", module=None):
    return url_for(TARGETS[resolve_key(default, module=module)])


def leave_redirect(default="home", module=None):
    return redirect(url(default, module=module))


def is_shutdown_confirm(value):
    """True only for a typed yes: y, yes (any case, surrounding spaces ignored)."""
    return (value or "").strip().lower() in ("y", "yes")

