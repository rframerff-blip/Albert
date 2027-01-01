"""Albert's mail WRITES (2026-10-20): send, move to Trash, mail rules.

Kept apart from gmail_reader (which stays read-only). Nothing here is called
without an explicit confirmation from the user in blueprints/voice.py.
- send: SMTP (smtp.gmail.com, ALBERT_SMTP_USER / ALBERT_SMTP_PASSWORD).
- trash: IMAP UID MOVE from All Mail to [Gmail]/Trash -- recoverable for
  30 days in Gmail; never EXPUNGE / permanent delete.
- rules: JSON in ~/.config/hippocampus/mail_rules.json; run by hand only.
Every send and trash is appended to ~/.config/hippocampus/mail_actions.jsonl.
"""
import datetime
import email.message
import email.utils
import json
import os
import re
import smtplib
import threading
import uuid

import gmail_reader

CONF_DIR = gmail_reader.CONF_DIR
BATCH_CAP = 500
_LOCK = threading.Lock()


def log_file():
    return os.environ.get("MAIL_ACTION_LOG") or os.path.join(CONF_DIR, "mail_actions.jsonl")


def rules_file():
    return os.environ.get("MAIL_RULES_FILE") or os.path.join(CONF_DIR, "mail_rules.json")


def _private_write(path, text, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_TRUNC), 0o600)
    with os.fdopen(fd, mode) as f:
        f.write(text)


def log_action(rec):
    rec = {"at": datetime.datetime.now(gmail_reader.MANILA).isoformat(timespec="seconds"), **rec}
    with _LOCK:
        _private_write(log_file(), json.dumps(rec, default=str) + "\n", "a")


# ------------------------------------------------------------------ send
ADDR_RE = re.compile(r"^[\w.+'-]+@[\w-]+(?:\.[\w-]+)+$")


def spoken_address(t):
    """'bob at gmail dot com' -> 'bob@gmail.com' (only when it then looks like an address)."""
    x = re.sub(r"\s+at\s+", "@", t.strip(), flags=re.I)
    x = re.sub(r"\s+dot\s+", ".", x, flags=re.I)
    x = re.sub(r"\s+", "", x) if "@" in x else x
    return x.lower() if ADDR_RE.match(x) else None


def send(to, subject, body, in_reply_to="", references=""):
    user = os.environ.get("ALBERT_SMTP_USER", "").strip()
    pw = os.environ.get("ALBERT_SMTP_PASSWORD", "").replace(" ", "").strip()
    if not (user and pw):
        raise gmail_reader.NotConnected("SMTP is not set up")
    if not ADDR_RE.match(to or ""):
        raise ValueError("bad recipient address")
    msg = email.message.EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = user, to, subject or "(no subject)"
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=user.split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = (references + " " + in_reply_to).strip()
    msg.set_content(body or "")
    host = os.environ.get("ALBERT_SMTP_HOST", "smtp.gmail.com").strip()
    port = int(os.environ.get("ALBERT_SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(user, pw)
        smtp.send_message(msg)
    log_action({"action": "send", "to": to, "subject": subject, "chars": len(body or ""),
                "in_reply_to": in_reply_to or None, "message_id": msg["Message-ID"]})
    return msg["Message-ID"]


# ------------------------------------------------------------------ trash
def _trash_box(m):
    for ln in m.list()[1] or []:
        s = ln.decode(errors="replace") if isinstance(ln, bytes) else str(ln)
        if "\\Trash" in s and ' "/" ' in s:
            return s[s.rfind(' "/" ') + 5:].strip()
    return '"[Gmail]/Trash"'


def trash(uids, why="", meta=None):
    """Move All Mail UIDs to Gmail Trash (recoverable). Returns how many moved."""
    if gmail_reader.backend() != "imap":
        raise gmail_reader.NotConnected("Moving to Trash needs the IMAP app password")
    uids = [str(int(u)) for u in uids][:BATCH_CAP]
    if not uids:
        return 0
    m = gmail_reader._connect()                    # opened read-only; reopen writable below
    try:
        box = None
        for ln in m.list()[1] or []:
            s = ln.decode(errors="replace") if isinstance(ln, bytes) else str(ln)
            if "\\All" in s and ' "/" ' in s:
                box = s[s.rfind(' "/" ') + 5:].strip()
        typ, _ = m.select(box or '"[Gmail]/All Mail"', readonly=False)
        if typ != "OK":
            raise RuntimeError("cannot open All Mail for writing")
        dest = _trash_box(m)
        moved = 0
        for i in range(0, len(uids), 100):
            chunk = ",".join(uids[i:i + 100])
            typ, data = m.uid("MOVE", chunk, dest)
            if typ != "OK":
                raise RuntimeError(f"MOVE failed: {data}")
            moved += len(uids[i:i + 100])
    finally:
        try:
            m.logout()
        except Exception:                                         # noqa: BLE001
            pass
    log_action({"action": "trash", "why": why, "count": moved, "uids": uids, "messages": meta or []})
    return moved


# ------------------------------------------------------------------ rules
RULE_FIELDS = ("name", "from_contains", "subject_contains", "older_than_days", "unread_only",
               "label", "exclude_self", "enabled")


def load_rules():
    try:
        with open(rules_file()) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_rules(rules):
    with _LOCK:
        _private_write(rules_file(), json.dumps(rules, indent=2))


def clean_rule(d, rid=None):
    r = {"id": rid or d.get("id") or uuid.uuid4().hex[:8],
         "name": str(d.get("name") or "").strip()[:80],
         "from_contains": str(d.get("from_contains") or "").strip()[:200],
         "subject_contains": str(d.get("subject_contains") or "").strip()[:200],
         "older_than_days": int(d.get("older_than_days") or 0),
         "unread_only": bool(d.get("unread_only")),
         "label": str(d.get("label") or "").strip()[:100],
         "exclude_self": d.get("exclude_self", True) not in (False, "false", "0", 0, "off"),
         "enabled": d.get("enabled", True) not in (False, "false", "0", 0, "off")}
    if not r["name"]:
        raise ValueError("A rule needs a name.")
    if r["older_than_days"] < 0:
        raise ValueError("Older than must be 0 or more days.")
    if not (r["from_contains"] or r["subject_contains"] or r["older_than_days"]):
        raise ValueError("Give at least one of: from contains, subject contains, older than.")
    return r


def _q(v):
    return "(" + v.replace('"', "").replace("(", " ").replace(")", " ") + ")"


def rule_query(r):
    parts = []
    if r["from_contains"]:
        parts.append("from:" + _q(r["from_contains"]))
    if r["subject_contains"]:
        parts.append("subject:" + _q(r["subject_contains"]))
    if r["older_than_days"]:
        parts.append(f"older_than:{r['older_than_days']}d")
    if r["unread_only"]:
        parts.append("is:unread")
    if r["label"]:
        lab = r["label"].strip().lower()
        parts.append("in:" + lab if lab in ("inbox", "sent", "starred", "important") else
                     "label:" + re.sub(r"\s+", "-", r["label"].strip()))
    if r["exclude_self"]:
        parts.append("-from:me")
    return " ".join(parts)


def find_rule(name):
    n = (name or "").strip().lower()
    rules = load_rules()
    exact = [r for r in rules if r["name"].lower() == n]
    return exact or [r for r in rules if n and n in r["name"].lower()]


def preview(rule):
    """Matches for one rule, newest first, capped at BATCH_CAP."""
    items = gmail_reader.list_query(rule_query(rule), BATCH_CAP + 1)
    capped = len(items) > BATCH_CAP
    return items[:BATCH_CAP], capped
