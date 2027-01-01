"""lab_records.py -- "List my last five lab records." (2026-12-19)

the user: the question "List my last five lab records" should be answered, whether
the count is 1 or 5 or 15, or All, written as a word or a digit ("five" / "5").

Before this, the saved-query cache answered most of these with only the newest
report (date and facility), "List my last 5 lab records" fell through to
"Nothing found locally. Push it?", and "List my last one lab record" did too.

Fixed rule: when the question asks for the last N lab records / lab reports /
labs (N a number, or "all"), list the N newest stored lab reports, newest test
date first, with ID, date, facility and panel, in the same style as the
"Which labs do I have in the last six months" answer (lab_months). Fewer stored
than asked -> list what exists and say so. None stored -> say so, never
"Push it?".

Not this rule (left to their own routes):
  * "List my lab reports" / "List all my lab reports": the existing paged list.
  * "When was my last lab report?": no count.
  * "Which labs do I have in the last six months": a months-back period.
  * "List my last five LDL readings": one test's readings.
"""
import re

import spoken_math

_NUM = r"(?:\d{1,4}|[a-z]+(?:[\s-]+[a-z]+){0,3}?)"
_LAB = r"(?:(?:lab|labs|lab's|laps|lap|laboratory)\s+(?:records?|reports?|results?)|labs|lab|laboratory\s+(?:records?|reports?))"
_RX = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*?)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:(?:what|which)\s+(?:are|were)\s+)?"
    r"(?:(?:list|least|show|give|get|tell|read|display|pull|find)\s+(?:me\s+)?)?"
    r"(?:all\s+(?:of\s+)?)?(?:my|mine|the|me\s+my)?\s*"
    r"(?:last|latest|most\s+recent|recent|previous)\s+"
    r"(?:(?P<all>all)|(?P<n>" + _NUM + r"))\s+(?:of\s+)?(?:my\s+)?"
    + _LAB +
    r"(?:\s+(?:please|now|for\s+me))*(?:\s+(?:please|now))?[\s,.!?]*$", re.I)

_WORDS = {"a": 1, "an": 1, "won": 1}


def _count(raw):
    raw = re.sub(r"\s+", " ", (raw or "").strip().lower())
    if raw in _WORDS:
        return _WORDS[raw]
    if raw.isdigit():
        return int(raw)
    toks = spoken_math._tokens(raw)
    val, j = spoken_math._number_words(toks, 0)
    if val is None or j != len(toks) or val != int(val):
        return None
    return int(val)


def parse(text):
    """N (int >= 1) or "all" for "List my last N lab records", else None."""
    t = re.sub(r"\s+", " ", (text or "").replace("\u2019", "'")).strip()
    t = re.sub(r"[\s,.!]*\bdo\s+it[\s,.!]*$", "", t, flags=re.I)
    m = _RX.match(t)
    if not m:
        return None
    if m.group("all"):
        return "all"
    n = _count(m.group("n"))
    if n is None or not 1 <= n <= 1000:
        return None
    return n


def _say_date(d):
    return f"{d.strftime('%B')} {d.day}, {d.year}" if hasattr(d, "strftime") else str(d)


def reports(connect, n):
    """(rows newest first, total stored). n None = all."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM lab_reports")
        total = cur.fetchone()["n"]
        sql = ("SELECT id, test_date, facility, panel_category FROM lab_reports "
               "ORDER BY test_date DESC NULLS LAST, id DESC")
        if n is None:
            cur.execute(sql)
        else:
            cur.execute(sql + " LIMIT %s", (n,))
        return cur.fetchall(), total


def answer(connect, want):
    """(display_text, speech list, rows) for N or "all"."""
    rows, total = reports(connect, None if want == "all" else want)
    k = len(rows)
    if not rows:
        line = "No lab records were found."
        return line, [line], rows
    noun = "lab record" if k == 1 else "lab records"
    if want == "all":
        head = f"All {k} of your {noun}, newest first:" if k > 1 else "Your only lab record:"
    elif k < want:
        asked = "lab record" if want == 1 else "lab records"
        verb = "is" if k == 1 else "are"
        head = (f"You asked for your last {want} {asked}, but there {verb} only {k}. "
                f"Here {'it is' if k == 1 else 'they are'}, newest first:")
    elif want == 1:
        head = "Your last lab record:"
    else:
        head = f"Your last {want} lab records, newest first:"
    lines = []
    for r in rows:
        bits = [_say_date(r["test_date"]) if r["test_date"] else "no date"]
        if (r["facility"] or "").strip():
            bits.append(r["facility"].strip())
        if (r["panel_category"] or "").strip():
            bits.append(r["panel_category"].strip())
        lines.append(f"ID {r['id']}: " + ", ".join(bits))
    display = head + chr(10) + chr(10).join(lines)
    speech = [head.rstrip(":")] + [x.split(": ", 1)[1] + "." for x in lines]
    return display, speech, rows
