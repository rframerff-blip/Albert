"""Full local answers behind Albert's spoken summaries (2026-10-20).

Albert speaks a short summary of a local-database answer; the whole result
(every row, the full note / cached answer / conversation / lab values) is
saved here and opened on the Ask screen at /ask/full/<id>.
JSON files in ~/.local/state/hippocampus/full_answers (chmod 600), newest
KEEP kept. Stays on this box.
"""
import datetime
import json
import os
import re
from zoneinfo import ZoneInfo

KEEP = 300
_ID = re.compile(r"^[0-9a-f]{12}$")


def store_dir():
    return os.environ.get("FULL_ANSWERS_DIR") or os.path.expanduser("~/.local/state/hippocampus/full_answers")


def save(question, summary, source, answer=None, found=None):
    """Store one full answer; returns its id. `answer` is an ask_headless
    result (kind, display_text, table, notes, ...); `found` is my_data_lookup()."""
    rid = os.urandom(6).hex()
    rec = {"id": rid, "question": question or "", "summary": summary or "", "source": source,
           "created": datetime.datetime.now(ZoneInfo("Asia/Manila")).strftime("%Y-%m-%d %H:%M PHT"),
           "answer": answer, "found": found}
    d = store_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, rid + ".json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f, default=str)
    _prune(d)
    return rid


def _prune(d):
    files = sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".json")),
                   key=os.path.getmtime, reverse=True)
    for f in files[KEEP:]:
        try:
            os.remove(f)
        except OSError:
            pass


def load(rid):
    if not _ID.match(rid or ""):
        return None
    try:
        with open(os.path.join(store_dir(), rid + ".json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def latest():
    d = store_dir()
    try:
        files = [f for f in os.listdir(d) if f.endswith(".json")]
    except OSError:
        return None
    if not files:
        return None
    return load(max(files, key=lambda f: os.path.getmtime(os.path.join(d, f)))[:-5])
