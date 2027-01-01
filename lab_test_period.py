"""lab_test_period.py -- one lab test over a period (2026-12-19)

the user: "do the same months back stuff for any given lab report test name. Like,
'List my LDL for the last 6 months'. Or, 'what was my blood sugar in October'."

lab_months.py answers "Which labs do I have in the last six months" with the
list of REPORTS, and leaves questions about readings alone. Those fell through
to "Nothing found locally. Push it?". This rule answers a question that names
one lab test and a period:
  * months back: "the last 6 months", "the past six months", "3 months ago"...
    (counted back from today, as lab_months does)
  * a named month: "in October", "during March 2025", "for last October".
    No year: the most recent occurrence of that month that is not in the
    future (in December 2026, "October" is October 2026; "March" is March 2026).
The matching results are listed newest first with the date and value. None in
the period -> say so, never "Push it?".

The test name is whatever is left of the question after the period and the
question words are taken out. It is matched against the test names stored in
lab_results, plus common aliases (blood sugar / glucose / fasting blood sugar,
A1C / HbA1c / glycosylated hemoglobin, cholesterol = total cholesterol, ...).
"""
import calendar
import datetime
import difflib
import re

import lab_months

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"])}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items()) if m != "may"})
_MONTHS["sept"] = 9
_MONTH_RX = "|".join(sorted(_MONTHS, key=len, reverse=True))
_NAMED = re.compile(
    r"\b(?:(?P<prep>in|during|for|of|from|since)\s+)?(?:the\s+)?(?:month\s+of\s+)?"
    r"(?:(?P<last>last|this|past)\s+)?(?P<mon>" + _MONTH_RX + r")\b\.?"
    r"(?:\s*,?\s*(?:of\s+)?(?P<year>(?:19|20)\d\d))?", re.I)

# Words that are never a lab test name on their own.
_GENERIC = {
    "lab", "labs", "lab report", "lab reports", "lab result", "lab results", "lab test", "lab tests",
    "lab record", "lab records", "laboratory", "report", "reports", "result", "results", "test", "tests",
    "reading", "readings", "blood work", "bloodwork", "blood test", "blood tests", "record", "records",
    "note", "notes", "receipt", "receipts", "expense", "expenses", "purchase", "purchases", "order",
    "orders", "workout", "workouts", "exercise", "exercises", "drug", "drugs", "medication",
    "medications", "medicine", "medicines", "patient", "patients", "email", "emails", "mail",
    "calendar", "appointment", "appointments", "event", "events", "schedule", "list", "lists",
    "trade", "trades", "stock", "stocks", "money", "song", "songs", "music", "playlist", "playlists",
    "news", "weather", "document", "documents", "file", "files", "photo", "photos", "picture",
    "pictures", "video", "videos", "message", "messages", "task", "tasks", "reminder", "reminders",
    "bill", "bills", "payment", "payments", "purchase order", "purchase orders", "quote", "quotes",
    "vendor", "vendors", "item", "items", "weight", "weights", "set", "sets", "workout sets",
}
_LEAD = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:albert\s+)?(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:(?:tell|show|give|list|get|find|pull|read|display|bring)\s+(?:me\s+)?)?"
    r"(?:(?:what|how)\s+(?:was|were|is|are|did|have|has)\s+)?(?:what\s+)?", re.I)
_FILLER = {
    "my", "mine", "the", "all", "of", "any", "me", "i", "have", "had", "did", "do", "was", "were",
    "is", "are", "reading", "readings", "value", "values", "level", "levels", "result", "results",
    "test", "tests", "number", "numbers", "lab", "labs", "please", "sir", "albert", "been", "for",
    "in", "on", "from", "during", "over", "recent", "latest", "last", "past", "a", "an", "and",
    "what", "which", "show", "list", "tell", "give", "get", "there", "you", "report", "reports",
}


def _clean(text):
    t = (text or "").replace("\u2019", "'")
    t = re.sub(r"[?!.,;:\"]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def find_period(text, today=None):
    """(start, end, label, span) or None. span is (a, b) in text."""
    today = today or datetime.date.today()
    for m in lab_months._PERIOD.finditer(text):
        n = lab_months._count(m.group("n1") or m.group("n2"), m.group("u1") or m.group("u2"))
        if n is not None and 1 <= n <= 600:
            start = lab_months.months_before(today, n)
            span = "month" if n == 1 else "months"
            label = f"the last {n} {span} ({lab_months._say_date(start)} to {lab_months._say_date(today)})"
            return start, today, label, m.span()
    for m in _NAMED.finditer(text):
        mon = _MONTHS[m.group("mon").lower()]
        # A bare month word needs "in / during / for / last / this" or a year,
        # so "May I ..." or a name is not taken as a month.
        if not (m.group("prep") or m.group("last") or m.group("year")
                or re.search(r"month\s+of", m.group(0), re.I)):
            continue
        if m.group("year"):
            year = int(m.group("year"))
        else:
            year = today.year
            if (m.group("last") or "").lower() in ("last", "past"):
                if mon >= today.month:
                    year -= 1
            elif mon > today.month:
                year -= 1
        start = datetime.date(year, mon, 1)
        end = datetime.date(year, mon, calendar.monthrange(year, mon)[1])
        label = f"{start.strftime('%B')} {year}"
        return start, end, label, m.span()
    return None


def test_phrase(text, span):
    a, b = span
    rest = (text[:a] + " " + text[b:]).strip()
    rest = _LEAD.sub("", rest)
    words = [w for w in rest.split() if w.lower() not in _FILLER]
    return " ".join(words).strip(" '").strip()


def _norm(s):
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9%+]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _squash(s):
    return _norm(s).replace(" ", "")


# alias phrases (normalized) -> predicate on (normalized stored name, panel)
def _has(*subs):
    return lambda n, p: any(x in n for x in subs)


ALIASES = [
    ({"blood sugar", "blood sugars", "sugar", "sugars", "glucose", "blood glucose", "fasting blood sugar",
      "fasting glucose", "fbs", "rbs", "random blood sugar", "glucose fasting", "fasting blood glucose"},
     lambda n, p: p != "urinalysis" and n not in ("sugar", "sugars")
     and ("glucose" in n or "blood sugar" in n or n in ("rbs", "fbs"))
     and "average" not in n and "estimated" not in n),
    ({"urine sugar", "urine glucose"}, lambda n, p: p == "urinalysis" and ("sugar" in n or "glucose" in n)),
    ({"a1c", "a 1 c", "hba1c", "hb a1c", "hb a 1 c", "hemoglobin a1c", "ha1c", "glycosylated hemoglobin",
      "glycated hemoglobin", "glycohemoglobin", "hgb a1c"},
     lambda n, p: bool(re.search(r"\b(?:hba1c|a1c|ha1c)\b", n)) or "glycosylated" in n or "glycated" in n),
    ({"cholesterol", "total cholesterol", "total chol"},
     lambda n, p: "cholesterol" in n and not re.search(r"\b(?:hdl|ldl|vldl|non)\b", n) and "ratio" not in n),
    ({"ldl", "ldl cholesterol", "ldl c", "bad cholesterol"},
     lambda n, p: bool(re.search(r"\bldl\b", n)) and "vldl" not in n),
    ({"hdl", "hdl cholesterol", "hdl c", "good cholesterol"},
     lambda n, p: bool(re.search(r"\bhdl\b", n)) and "ratio" not in n),
    ({"vldl", "vldl cholesterol"}, _has("vldl")),
    ({"triglyceride", "triglycerides", "trig", "trigs"}, _has("triglyceride")),
    ({"bun", "blood urea nitrogen", "urea nitrogen", "urea"},
     lambda n, p: "urea nitrogen" in n or n == "bun" or "urea" in n.split()),
    ({"uric acid", "blood uric acid"}, _has("uric acid")),
    ({"creatinine", "serum creatinine", "creatinine serum"}, _has("creatinine")),
    ({"egfr", "gfr", "estimated gfr"}, lambda n, p: "gfr" in n),
    ({"tsh", "thyroid", "thyroid stimulating hormone"}, lambda n, p: n == "tsh" or "thyroid" in n),
    ({"alt", "sgpt", "sgpt alt"}, lambda n, p: "alt" in n.split() or "sgpt" in n),
    ({"ast", "sgot", "sgot ast"}, lambda n, p: "ast" in n.split() or "sgot" in n),
    ({"alkaline phosphatase", "alp"}, lambda n, p: "alkaline phosphatase" in n or n == "alp"),
    ({"psa", "prostate specific antigen", "prostatic specific antigen", "prostatic specific ag"},
     lambda n, p: n == "psa" or "specific ag" in n or "specific antigen" in n),
    ({"potassium", "k"}, lambda n, p: n == "potassium"),
    ({"sodium", "na"}, lambda n, p: n == "sodium"),
    ({"hemoglobin", "hgb", "hb"}, lambda n, p: n in ("hemoglobin", "hemooglobin", "hgb", "hb")),
    ({"hematocrit", "hct"}, _has("hematocrit")),
    ({"platelet", "platelets", "platelet count"}, lambda n, p: "platelet" in n and "volume" not in n),
    ({"wbc", "white blood cell", "white blood cells", "white blood cell count", "white count", "leukocytes"},
     lambda n, p: n == "wbc" or n.startswith("white blood cell")),
    ({"rbc", "red blood cell", "red blood cells", "red blood cell count", "red cell count"},
     lambda n, p: n == "rbc" or n.startswith("red blood cell")),
    ({"testosterone", "total testosterone"}, lambda n, p: n == "testosterone"),
    ({"vitamin d", "vit d", "25 oh vitamin d"}, _has("vitamin d")),
    ({"bilirubin", "total bilirubin"}, lambda n, p: "bilirubin" in n and "urine" not in n and p != "urinalysis"),
]


def stored_names(connect):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT lr.test_name, lower(coalesce(rep.panel_category, '')) AS panel "
                    "FROM lab_results lr JOIN lab_reports rep ON rep.id = lr.report_id")
        return [(r["test_name"], r["panel"]) for r in cur.fetchall()]


def match_names(phrase, names):
    """Stored test names (exact strings) that the phrase asks for, or []."""
    q = _norm(phrase)
    qs = q.replace(" ", "")
    if not q:
        return []
    for aliases, pred in ALIASES:
        if q in aliases or qs in {a.replace(" ", "") for a in aliases}:
            return sorted({n for n, p in names if pred(_norm(n), p)})
    exact = {n for n, p in names if _norm(n) == q or _squash(n) == qs}
    if exact:
        # also names that are the same words with "(...)" or case differences
        return sorted(exact | {n for n, p in names if _squash(n) == qs})
    qw = set(q.split())
    sub = {n for n, p in names if qw and qw <= set(_norm(n).split())}
    if sub:
        return sorted(sub)
    if len(qs) >= 4:
        close = {n for n, p in names if difflib.SequenceMatcher(None, qs, _squash(n)).ratio() >= 0.85}
        if close:
            return sorted(close)
    return []


def parse(connect, text, today=None):
    """{"phrase", "names", "start", "end", "label"} for a one-test period
    question, else None. names may be empty when the test is not stored."""
    t = _clean(text)
    if not t or len(t.split()) > 25:
        return None
    per = find_period(t, today)
    if per is None:
        return None
    start, end, label, span = per
    phrase = test_phrase(t, span)
    if not phrase or _norm(phrase) in _GENERIC or len(phrase) > 60:
        return None
    # "how many", "when was my last" style questions keep their own routes.
    if re.search(r"\b(?:how many|count|when did|when was my last)\b", t, re.I):
        return None
    names = stored_names(connect)
    matched = match_names(phrase, names)
    if not matched:
        known_alias = any(_norm(phrase) in a or _squash(phrase) in {x.replace(" ", "") for x in a}
                          for a, _ in ALIASES)
        lab_cue = re.search(r"\b(?:labs?|readings?|values?|levels?|results?|blood|test)\b", t, re.I)
        if not (known_alias or lab_cue):
            return None
    return {"phrase": phrase, "names": matched, "start": start, "end": end, "label": label}


def results(connect, names, start, end):
    if not names:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT lr.test_name, rep.test_date, lr.value_text, lr.value_num, lr.unit, lr.flag, "
                    "rep.facility FROM lab_results lr JOIN lab_reports rep ON rep.id = lr.report_id "
                    "WHERE lr.test_name = ANY(%s) AND rep.test_date >= %s AND rep.test_date <= %s "
                    "ORDER BY rep.test_date DESC, lr.id DESC", (list(names), start, end))
        return cur.fetchall()


def _value(r):
    v = (r["value_text"] or "").strip()
    unit = (r["unit"] or "").strip()
    out = v + (f" {unit}" if unit else "")
    if (r["flag"] or "").strip():
        out += f" [{r['flag'].strip()}]"
    return out


def answer(connect, q):
    rows = results(connect, q["names"], q["start"], q["end"])
    label = q["phrase"]
    if not rows:
        line = f"No {label} results were found in {q['label']}."
        return line, [line], rows
    distinct = {r["test_name"].strip().lower() for r in rows}
    show_name = len(distinct) > 1
    k = len(rows)
    head = f"Your {label} results in {q['label']}, newest first ({k}):"
    lines = []
    for r in rows:
        s = f"{lab_months._say_date(r['test_date'])}: {_value(r)}"
        if show_name:
            s += f" ({r['test_name']})"
        lines.append(s)
    display = head + chr(10) + chr(10).join(lines)
    speech = [head] + [x + "." for x in lines]
    return display, speech, rows
