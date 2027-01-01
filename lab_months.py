"""lab_months.py -- "Which labs do I have in the last six months?" (2026-12-19)

the user: a question like "Which labs do I have in the last six months" should be
answered, where the count can be 2, 3, 4, 5, 6, 7 or any other number of months
back, written as a word or a digit.

The saved-query cache answered some of these by accident and wrongly: a count
written as a word ("six") was not read as a period, so every report came back;
"what lab reports do I have from the past 2 months" matched "When was my last
lab report?" and gave only the newest one. This is a fixed rule instead: when
the question names labs / lab reports / lab results and a months-back period,
list the stored lab reports whose test date falls in that period, newest first,
with the date, facility and panel. None found -> say so (never "Push it?").

The period is the last N months counted back from today: on December 19,
"the last six months" starts June 19. Reports dated after today are left out.
"""
import calendar
import datetime
import re

import spoken_math

_LAB_WORD = re.compile(
    r"\b(?:labs?|lab's|laps|laboratory|lab\s+(?:reports?|results?|records?|tests?|work)|"
    r"blood\s*work|blood\s+tests?)\b", re.I)
_NUM = r"(?:\d{1,3}|(?:a\s+couple\s+of|couple\s+of|a\s+few|few|a|an|[a-z]+)(?:[\s-]+(?:[a-z]+)){0,2}?)"
_PERIOD = re.compile(
    r"\b(?:(?:in|from|over|within|during|for|of)\s+)?(?:the\s+)?"
    r"(?:(?:last|past|previous|prior)\s+(?:(?P<n1>" + _NUM + r")\s+)?(?P<u1>months?)"
    r"|(?P<n2>" + _NUM + r")\s+(?P<u2>months?)\s+(?:back|ago))\b", re.I)
# Questions about one test's values keep their own routes.
_NOT_REPORTS = re.compile(r"\b(?:readings?|values?|levels?|highest|lowest|trend|average)\b", re.I)

_WORDS = {"a couple of": 2, "couple of": 2, "a few": 3, "few": 3, "a": 1, "an": 1}


def _count(raw, unit):
    raw = re.sub(r"\s+", " ", (raw or "").strip().lower())
    if not raw:
        # "in the last month" = 1 month; "in the last months" names no count.
        return 1 if unit.lower() == "month" else None
    if raw in _WORDS:
        return _WORDS[raw]
    if raw.isdigit():
        return int(raw)
    toks = spoken_math._tokens(raw)
    val, j = spoken_math._number_words(toks, 0)
    if val is None or j != len(toks) or val != int(val):
        return None
    return int(val)


def months_back(text):
    """N for a question asking which labs / lab reports there are in the last N
    months, else None."""
    t = re.sub(r"[^\w\s'-]", " ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    if not _LAB_WORD.search(t) or _NOT_REPORTS.search(t):
        return None
    for m in _PERIOD.finditer(t):
        n = _count(m.group("n1") or m.group("n2"), m.group("u1") or m.group("u2"))
        if n is not None and 1 <= n <= 600:
            return n
    return None


def months_before(day, n):
    """day minus n calendar months, clamped to the end of the month."""
    y, m = divmod(day.month - 1 - n, 12)
    y, m = day.year + y, m + 1
    return datetime.date(y, m, min(day.day, calendar.monthrange(y, m)[1]))


def _say_date(d):
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def reports_since(connect, start, end):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, test_date, facility, panel_category FROM lab_reports "
                    "WHERE test_date >= %s AND test_date <= %s "
                    "ORDER BY test_date DESC, id DESC", (start, end))
        return cur.fetchall()


def answer(connect, n, today=None):
    """(display_text, speech list, rows) for the last n months."""
    today = today or datetime.date.today()
    start = months_before(today, n)
    span = "month" if n == 1 else "months"
    period = f"the last {n} {span} ({_say_date(start)} to {_say_date(today)})"
    rows = reports_since(connect, start, today)
    if not rows:
        line = f"No lab reports were found in {period}."
        return line, [line], rows
    k = len(rows)
    head = f"You have {k} lab report{'s' if k != 1 else ''} in {period}:"
    lines = []
    for r in rows:
        bits = [_say_date(r["test_date"])]
        if (r["facility"] or "").strip():
            bits.append(r["facility"].strip())
        if (r["panel_category"] or "").strip():
            bits.append(r["panel_category"].strip())
        lines.append(f"ID {r['id']}: " + ", ".join(bits))
    display = head + chr(10) + chr(10).join(lines)
    speech = [head.rstrip(":")] + [x.split(": ", 1)[1] + "." for x in lines]
    return display, speech, rows
