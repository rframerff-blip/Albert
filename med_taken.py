#!/usr/bin/env python3
"""med_taken.py -- Albert command: "Did I take <drug> <when>?"

Answers from the drug daily log (the same data as the Drug Calendar: a drug_log
row for a course on a date means "taken" that day). Typed or spoken.

  "Did I take Vitamin D yesterday?"        -> yes / no for that day
  "Have I taken my multivitamin today?"
  "Did I take <drug> on December 10?"         -> also "on the 10th", "on Monday", "3 days ago"
  "Did I take <drug> this week / last week / last 7 days / this month / last month / in November?"
        -> "5 of 7 days; missed Dec 9, Dec 11"
  "What did I take yesterday?"                -> everything logged that day
  "What did I take this week?"                -> per drug: days taken of days counted
  "Did I take my meds today?"                 -> logged, and the active drugs not logged yet
  "Did I miss Vitamin D last week?" / "Which days did I miss <drug> this month?"
  "Did I take my vitamins / peptides / steroids / prescription meds today?"
        -> the masterlist classification is real data, so these work as groups

Drug names match case-insensitively: exact, start of the name, any words of the
name ("fish oil", "co q10"), or a close spelling. The drug data has no alias or
"what it is for" field, so "my heart medicine" is NOT guessed: Albert says so and
lists the drugs. No day given means today. Dates are Asia/Manila.

A day counts toward "of N days" only when the drug was on an active course that
day (start date through end date, no end date = ongoing) or was logged anyway.
Today, if not logged yet, is "not yet", not "missed".
Read-only: SELECTs only, as the app's own DB user, on the database named by
HIPPO_DB (the guest instance sets it), else albert.
"""
import calendar
import datetime
import difflib
import os
import re
from zoneinfo import ZoneInfo
import albert_settings

DB_NAME = albert_settings.hippo_db()
TZ = "Asia/Manila"

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH_RX = "|".join(sorted(MONTHS, key=len, reverse=True))
WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2,
            "thursday": 3, "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4,
            "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
_WD_RX = "|".join(sorted(WEEKDAYS, key=len, reverse=True))
_NUMW = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fourteen": 14,
         "fifteen": 15, "twenty": 20, "thirty": 30}
_NUM_RX = r"(?:\d{1,3}|" + "|".join(sorted(_NUMW, key=len, reverse=True)) + r")"

CLASS_WORDS = (
    ("Vitamin/Mineral", r"(?:vitamins?|minerals?|vitamins?\s+and\s+minerals?|multi\s*vitamins?)"),
    ("Peptide", r"peptides?"),
    ("Steroid", r"steroids?"),
    ("Non-Prescription", r"(?:non\s*prescription|over\s+the\s+counter|otc)"),
    ("Prescription", r"(?:prescriptions?|rx)"),
)
_GENERIC_NOUN = r"(?:medicines?|medications?|meds?|pills?|drugs?|tablets?|capsules?|supplements?)"
_GENERIC_ALL = re.compile(
    r"^(?:" + _GENERIC_NOUN + r"|everything|anything|all|all\s+of\s+them|all\s+of\s+it|"
    r"anything\s+else|everything\s+else|(?:all\s+)?(?:of\s+)?(?:my\s+)?" + _GENERIC_NOUN + r"\s+and\s+" + _GENERIC_NOUN
    + r"|daily\s+" + _GENERIC_NOUN + r"|(?:all\s+)?(?:my\s+)?daily\s+" + _GENERIC_NOUN + r")$", re.I)
# Words that mean this was another kind of "take", never a drug ("take out the trash").
_NOT_A_DRUG_START = re.compile(r"^(?:out|off|up|down|care|part|place|over|back|a\s+(?:nap|shower|bath|walk|break|look|photo|picture|trip|rest|day)|"
                               r"(?:my\s+)?(?:dog|car|kids?|wife|shower|bath|nap|walk|trash|garbage)\b)", re.I)

_PRE = (r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
        r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:check\s+)?)?(?:please\s+)?"
        r"(?:(?:tell|let)\s+me\s+(?:if|whether)\s+)?")
_TAKE = r"(?:taken|taking|took|take)\b"
_MISS = r"(?:missed|miss|forgotten|forgot|forget|skipped|skip)\b(?:\s+to\s+take\b)?"
_ADV = r"(?:(?:ever|already|actually|just|really)\s+)*"
_YESNO = re.compile(_PRE + r"(?:did|have)\s+i\s+" + _ADV
                    + r"(?P<verb>" + _TAKE + r"|" + _MISS + r")\s*(?P<rest>.*)$", re.I)
_WHAT = re.compile(_PRE + r"(?:what|which)\s+(?:(?P<kind>[a-z/ ]+?)\s+)?(?:did|have)\s+i\s+" + _ADV
                   + r"(?P<verb>" + _TAKE + r")\s*(?P<rest>.*)$", re.I)
_HOWMANY = re.compile(_PRE + r"(?:how\s+many\s+(?:days|times)|(?:what|which)\s+days)\s+(?:did|have)\s+i\s+" + _ADV
                      + r"(?P<verb>" + _TAKE + r"|" + _MISS + r")\s*(?P<rest>.*)$", re.I)
_POST = re.compile(r"(?:[\s,]+(?:please|sir|for\s+me|albert))*[\s.!?]*$", re.I)


def manila_today():
    return datetime.datetime.now(ZoneInfo(TZ)).date()


def _fold(text):
    try:
        import speech_normalize
        return speech_normalize.fold_command_punct(text or "")
    except Exception:                                   # noqa: BLE001
        return re.sub(r"\s+", " ", text or "").strip()


def _num(tok):
    tok = tok.lower()
    return int(tok) if tok.isdigit() else _NUMW[tok]


# --------------------------------------------------------------------------- when
_P = r"(?:(?:on|for|during|in|over|within|throughout|from|at|since)\s+)?(?:the\s+)?"


def _month_day_ok(month, day, year, today):
    """Most recent such date not after today when no year was said."""
    try:
        if year is not None:
            return datetime.date(year, month, day)
        d = datetime.date(today.year, month, day)
        if d > today:
            d = datetime.date(today.year - 1, month, day)
        return d
    except ValueError:
        return None


def _year(s):
    if s is None:
        return None
    y = int(s)
    return y + 2000 if y < 100 else y


def _month_bounds(y, m):
    return datetime.date(y, m, 1), datetime.date(y, m, calendar.monthrange(y, m)[1])


def _single(d, label, kind="date"):
    return {"start": d, "end": d, "label": label, "kind": kind, "single": True}


def _range(a, b, label, kind="range"):
    return {"start": a, "end": b, "label": label, "kind": kind, "single": a == b}


def _find_when(rest, today):
    """(period or None, rest with the time phrase cut out)."""
    r = rest

    def cut(m):
        return (r[:m.start()] + " " + r[m.end():]).strip()

    m = re.search(r"\b" + _P + r"day\s+before\s+yesterday\b", r, re.I)
    if m:
        return _single(today - datetime.timedelta(days=2), "the day before yesterday", "daybefore"), cut(m)
    m = re.search(r"\b" + _P + r"yesterday\b", r, re.I)
    if m:
        return _single(today - datetime.timedelta(days=1), "yesterday", "yesterday"), cut(m)
    m = re.search(r"\b(?:(?:on|for|during)\s+)?(?:so\s+far\s+)?(?:today|this\s+(?:morning|afternoon|evening))\b", r, re.I)
    if m:
        return _single(today, "today", "today"), cut(m)
    m = re.search(r"\b(" + _NUM_RX + r")\s+days?\s+ago\b", r, re.I)
    if m:
        n = _num(m.group(1))
        d = today - datetime.timedelta(days=n)
        return _single(d, f"{n} day{'s' if n != 1 else ''} ago"), cut(m)
    m = re.search(r"\b(" + _NUM_RX + r")\s+weeks?\s+ago\b", r, re.I)
    if m:
        n = _num(m.group(1))
        d = today - datetime.timedelta(days=7 * n)
        return _single(d, f"{n} week{'s' if n != 1 else ''} ago"), cut(m)
    m = re.search(r"\b(?:(?:in|over|during|for|within|throughout)\s+)?(?:the\s+)?(?:last|past|previous)\s+(" + _NUM_RX
                  + r")\s+(day|week)s?\b", r, re.I)
    if m:
        n = _num(m.group(1)) * (7 if m.group(2).lower() == "week" else 1)
        if n > 366:
            n = 366
        return _range(today - datetime.timedelta(days=n - 1), today,
                      f"the last {n} days"), cut(m)
    m = re.search(r"\b(?:(?:in|over|during|for|within|throughout)\s+)?(?:the\s+)?past\s+week\b", r, re.I)
    if m:
        return _range(today - datetime.timedelta(days=6), today, "the last 7 days"), cut(m)
    m = re.search(r"\b(?:(?:in|during|for|over|throughout)\s+)?this\s+week\b", r, re.I)
    if m:
        mon = today - datetime.timedelta(days=today.weekday())
        return _range(mon, mon + datetime.timedelta(days=6), "this week"), cut(m)
    m = re.search(r"\b(?:(?:in|during|for|over|throughout)\s+)?(?:the\s+)?(?:last|previous)\s+week\b", r, re.I)
    if m:
        mon = today - datetime.timedelta(days=today.weekday() + 7)
        return _range(mon, mon + datetime.timedelta(days=6), "last week"), cut(m)
    m = re.search(r"\b(?:(?:in|during|for|over|throughout)\s+)?(?:this|the\s+current)\s+month\b", r, re.I)
    if m:
        a, b = _month_bounds(today.year, today.month)
        return _range(a, b, "this month"), cut(m)
    m = re.search(r"\b(?:(?:in|during|for|over|throughout)\s+)?(?:the\s+)?(?:last|previous)\s+month\b", r, re.I)
    if m:
        prev = today.replace(day=1) - datetime.timedelta(days=1)
        a, b = _month_bounds(prev.year, prev.month)
        return _range(a, b, "last month"), cut(m)
    m = re.search(r"\bisodate(\d{4})_(\d{1,2})_(\d{1,2})\b", r)
    if m:
        try:
            d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return _single(d, d.isoformat()), cut(m)
        except ValueError:
            pass
    m = re.search(r"\b" + _P + r"mdate(\d{1,2})_(\d{1,2})_(\d*)\b", r, re.I)
    if m:
        d = _month_day_ok(int(m.group(1)), int(m.group(2)), _year(m.group(3) or None), today)
        if d:
            return _single(d, d.isoformat()), cut(m)
    m = re.search(r"\b" + _P + r"(" + _MONTH_RX + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(\d{4}))?\b", r, re.I)
    if m:
        d = _month_day_ok(MONTHS[m.group(1).lower()], int(m.group(2)), _year(m.group(3)), today)
        if d:
            return _single(d, d.isoformat()), cut(m)
    m = re.search(r"\b" + _P + r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + _MONTH_RX + r")\b\.?(?:\s*,?\s*(\d{4}))?", r, re.I)
    if m:
        d = _month_day_ok(MONTHS[m.group(2).lower()], int(m.group(1)), _year(m.group(3)), today)
        if d:
            return _single(d, d.isoformat()), cut(m)
    m = re.search(r"\b(?:on\s+)?the\s+(\d{1,2})(?:st|nd|rd|th)\b", r, re.I)
    if m:
        day = int(m.group(1))
        d = None
        for back in range(0, 3):
            y, mo = today.year, today.month - back
            while mo < 1:
                mo += 12
                y -= 1
            try:
                c = datetime.date(y, mo, day)
            except ValueError:
                continue
            if c <= today:
                d = c
                break
        if d:
            return _single(d, d.isoformat()), cut(m)
    m = re.search(r"\b(?:(?:on|this\s+past|last)\s+)?(" + _WD_RX + r")\b", r, re.I)
    if m and re.search(r"\b(?:on|last|past)\s+" + _WD_RX + r"\b|^" + _WD_RX + r"\b|\b" + _WD_RX + r"$", r, re.I):
        wd = WEEKDAYS[m.group(1).lower()]
        lastw = bool(re.match(r"(?:this\s+past|last)\s", m.group(0), re.I))
        back = (today.weekday() - wd) % 7
        if lastw and back == 0:
            back = 7
        d = today - datetime.timedelta(days=back)
        return _single(d, d.isoformat()), cut(m)
    m = re.search(r"\b(?:(?:in|during|for|over|throughout|of)\s+(?:the\s+month\s+of\s+)?|the\s+month\s+of\s+)(" + _MONTH_RX
                  + r")\.?(?:\s*,?\s*(\d{4}))?\b", r, re.I)
    if not m:
        m = re.search(r"\b(" + _MONTH_RX + r")\.?(?:\s*,?\s*(\d{4}))?$", r, re.I)
        if m and m.group(1).lower() in ("may", "mar", "sat", "sun"):
            m = None
    if m:
        mo = MONTHS[m.group(1).lower()]
        y = int(m.group(2)) if m.group(2) else (today.year if mo <= today.month else today.year - 1)
        a, b = _month_bounds(y, mo)
        return _range(a, b, f"{calendar.month_name[mo]} {y}"), cut(m)
    return None, rest


# -------------------------------------------------------------------------- parse
def _clean_phrase(s):
    s = re.sub(r"\b(?:yet|already|ever|at\s+all|so\s+far|also|again|then)\b", " ", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" ,.;:")
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"^(?:(?:on|for|in|during|of|any|some|an|a|the|my|mine|any\s+of\s+(?:the|my)|all\s+(?:of\s+)?(?:the|my))\s+)+", "", s, flags=re.I)
        s = re.sub(r"^(?:(?:dose|doses|pill|pills|tablet|tablets|capsule|capsules|shot|injection)\s+of\s+)+", "", s, flags=re.I)
        s = re.sub(r"^(?:drug|medication|medicine|supplement)s?\s+(?:called|named)\s+", "", s, flags=re.I)
        s = re.sub(r"\s+(?:on|for|in|during|at|of|the|my)$", "", s, flags=re.I).strip(" ,.;:")
    return s.strip()


def parse(text, today=None):
    """Parsed question dict, or None if this is not the command.

    keys: ask ('taken' | 'missed' | 'list' | 'count'), phrase, start, end, label,
    kind, single, when_given, kind_hint (a class word said in 'what vitamins did I take')."""
    today = today or manila_today()
    raw = re.sub(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", r"isodate\1_\2_\3", text or "")
    raw = re.sub(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", lambda m: "mdate%s_%s_%s" % (m.group(1), m.group(2), m.group(3) or ""), raw)
    t = _fold(raw).strip()
    t = re.sub(r"\b(?:tell|let)\s+me\s+(?:if|whether)\s+i\s+(?:have\s+|did\s+)?(?=(?:took|taken|take|missed|miss)\b)",
               "did I ", t, flags=re.I)
    t = _POST.sub("", t)
    if not t:
        return None
    ask, verb, rest, hint = None, "", "", None
    m = _YESNO.match(t)
    if m:
        verb, rest = m.group("verb").lower(), m.group("rest")
        ask = "missed" if re.match(_MISS, verb) else "taken"
    else:
        m = _HOWMANY.match(t)
        if m:
            verb, rest = m.group("verb").lower(), m.group("rest")
            ask = "count_missed" if re.match(_MISS, verb) else "count"
        else:
            m = _WHAT.match(t)
            if m:
                verb, rest = m.group("verb").lower(), m.group("rest")
                ask = "list"
                hint = (m.group("kind") or "").strip().lower() or None
                if hint and not re.fullmatch(_GENERIC_NOUN + r"|(?:" + "|".join(p for _, p in CLASS_WORDS) + r")(?:\s+" + _GENERIC_NOUN + r")?", hint):
                    return None            # "what dogs did I take" -> not ours
    if ask is None:
        return None
    rest = rest.strip()
    when, leftover = _find_when(rest, today)
    raw_phrase = leftover.strip(" ,.;:")
    phrase = _clean_phrase(raw_phrase)
    if hint and not phrase:
        phrase = hint
    elif hint and not re.fullmatch(_GENERIC_NOUN, hint, re.I):
        phrase = phrase or hint
    if not phrase and when is None and ask in ("taken", "missed", "count", "count_missed"):
        return None                       # "did I take" with nothing after it
    if ask == "list" and not phrase:
        phrase = "everything"
    if ask in ("taken", "missed", "count", "count_missed") and not phrase:
        phrase = "everything"
    out = {"ask": ask, "phrase": phrase, "raw_phrase": raw_phrase, "when_given": when is not None}
    if when is None:
        when = _single(today, "today", "today")
    out.update(when)
    return out


# ----------------------------------------------------------------------- matching
def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


_DOSE_TOK = re.compile(r"^(?:\d+(?:\.\d+)?|mg|mcg|ml|iu|g|units?)$")


def match_drugs(phrase, drugs):
    """Drugs from the masterlist that the spoken name points at, best level only."""
    p = _norm(phrase)
    if not p:
        return []
    ptoks = p.split()
    tries = [ptoks]
    stripped = [x for x in ptoks if not _DOSE_TOK.match(x)]
    if stripped and stripped != ptoks:
        tries.append(stripped)
    named = [(d, _norm(d["name"]), _norm(d["name"]).split()) for d in drugs]
    for toks in tries:
        joined = " ".join(toks)
        lvl = [d for d, n, _ in named if n == joined]
        if lvl:
            return lvl
        lvl = [d for d, n, nt in named if nt[:len(toks)] == toks]
        if lvl:
            return lvl
        lvl = [d for d, n, nt in named
               if all(any(nt_ == x or (len(x) >= 3 and nt_.startswith(x)) for nt_ in nt) for x in toks)]
        if lvl:
            return lvl
        lvl = []
        for d, n, nt in named:
            ok = True
            for x in toks:
                best = max([difflib.SequenceMatcher(None, x, y).ratio() for y in nt] or [0])
                if len(x) < 5 or best < 0.84:
                    if not any(y == x for y in nt):
                        ok = False
                        break
            if ok:
                lvl.append(d)
        if lvl:
            return lvl
        glued = "".join(toks)
        if len(glued) >= 6:
            lvl = [d for d, n, nt in named
                   if any(difflib.SequenceMatcher(None, glued, y).ratio() >= 0.8 for y in nt if len(y) >= 5)]
            if lvl:
                return lvl
    return []


def _class_of(phrase):
    p = _norm(phrase)
    for cls, rx in CLASS_WORDS:
        if re.fullmatch(r"(?:(?:all|my|the)\s+)*" + rx + r"(?:\s+" + _GENERIC_NOUN + r")?", p, re.I):
            return cls
    return None


def _close_names(phrase, drugs, n=3):
    names = {_norm(d["name"]): d["name"] for d in drugs}
    flat = {}
    for key, nm in names.items():
        flat[key] = nm
        for tok in key.split():
            if len(tok) >= 4:
                flat.setdefault(tok, nm)
    got = difflib.get_close_matches(_norm(phrase), list(flat), n=n * 2, cutoff=0.6)
    out = []
    for g in got:
        if flat[g] not in out:
            out.append(flat[g])
    return out[:n]


def _disp(name):
    return re.sub(r"\s+", " ", name or "").strip()


# -------------------------------------------------------------------------- fetch
def fetch(start, end, db=None):
    """{'patients': n, 'patient': {...}, 'drugs': [...], 'courses': [...], 'logs': [...]}.

    The first patient by name, the same one the Drug Calendar opens on. Logs are only
    the [start, end] window. SELECTs only."""
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dbname=db or DB_NAME, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT patient_id, first_name, last_name FROM patients "
                        "ORDER BY lower(last_name), lower(first_name), patient_id")
            pats = cur.fetchall()
            if not pats:
                return {"patients": 0, "patient": None, "drugs": [], "courses": [], "logs": []}
            pat = pats[0]
            cur.execute("SELECT drug_id, name, classification FROM drugs ORDER BY lower(name)")
            drugs = cur.fetchall()
            cur.execute("SELECT course_id, drug_id, start_date, end_date FROM drug_courses "
                        "WHERE patient_id = %s", (pat["patient_id"],))
            courses = cur.fetchall()
            logs = []
            if courses and start <= end:
                cur.execute("SELECT course_id, entry_date, dosage, note FROM drug_log "
                            "WHERE course_id = ANY(%s) AND entry_date BETWEEN %s AND %s "
                            "ORDER BY entry_date, log_id",
                            ([c["course_id"] for c in courses], start, end))
                logs = cur.fetchall()
    return {"patients": len(pats), "patient": pat, "drugs": drugs, "courses": courses, "logs": logs}


# --------------------------------------------------------------------------- reply
def _long(d, today):
    s = f"{d.strftime('%A')}, {calendar.month_name[d.month]} {d.day}"
    return s + (f", {d.year}" if d.year != today.year else "")


def _short(d, today):
    s = f"{d.strftime('%a')}, {calendar.month_abbr[d.month]} {d.day}"
    return s + (f", {d.year}" if d.year != today.year else "")


def _md(d, today, speech):
    if speech:
        s = f"{calendar.month_name[d.month]} {d.day}"
    else:
        s = f"{calendar.month_abbr[d.month]} {d.day}"
    return s + (f", {d.year}" if d.year != today.year else "")


def _join(items, speech):
    items = list(items)
    if not speech or len(items) < 2:
        return ", ".join(items)
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def _days(start, end, today):
    end = min(end, today)
    out, d = [], start
    while d <= end:
        out.append(d)
        d += datetime.timedelta(days=1)
    return out


def _stats(drug, data, days, today):
    cs = [c for c in data["courses"] if c["drug_id"] == drug["drug_id"]]
    cids = {c["course_id"] for c in cs}
    logged = {}
    for l in data["logs"]:
        if l["course_id"] in cids:
            logged.setdefault(l["entry_date"], []).append(l)
    taken, missed, uncounted, pending = [], [], 0, False
    for d in days:
        if d in logged:
            taken.append(d)
        elif any(c["start_date"] <= d and (c["end_date"] is None or d <= c["end_date"]) for c in cs):
            if d == today:
                pending = True
            else:
                missed.append(d)
        else:
            uncounted += 1
    return {"drug": drug, "courses": cs, "logged": logged, "taken": taken, "missed": missed,
            "uncounted": uncounted, "pending_today": pending, "counted": len(taken) + len(missed)}


def _detail(rows):
    bits = []
    for l in rows:
        for v in (l.get("dosage"), l.get("note")):
            v = re.sub(r"\s+", " ", v or "").strip()
            if v and v.lower() != "taken" and v not in bits:
                bits.append(v)
    return "; ".join(bits)


def _daylabel(p, today, speech):
    d = p["start"]
    dd = _long(d, today) if speech else _short(d, today)
    if p["kind"] == "today":
        return f"today ({dd})"
    if p["kind"] == "yesterday":
        return f"yesterday ({dd})"
    if p["kind"] == "daybefore":
        return f"the day before yesterday ({dd})"
    return f"on {dd}"


def _span(p, today, speech):
    end = min(p["end"], today)
    a, b = _md(p["start"], today, speech), _md(end, today, speech)
    s = f"{p['label']} ({a} to {b}"
    if p["end"] > today:
        s += ", so far"
    return s + ")"


def _missed_text(missed, today, speech, cap=None):
    items = [_md(d, today, speech) for d in missed]
    if cap and len(items) > cap:
        more = len(items) - cap
        items = items[:cap] + [f"and {more} more"]
        return ", ".join(items)
    return _join(items, speech)


def _one_drug(st, p, today, speech):
    name = _disp(st["drug"]["name"])
    if p["single"]:
        d = p["start"]
        where = _daylabel(p, today, speech)
        ask = p["ask"]
        if st["taken"]:
            det = _detail(st["logged"][d])
            base = f"{'No, you took' if ask == 'missed' else 'Yes, you took'} {name} {where}."
            return base + (f" Logged: {det}." if det else "")
        if st["pending_today"]:
            return f"Not yet. I don't see {name} logged for {where}."
        if st["counted"]:
            return (f"{'Yes, you missed' if ask == 'missed' else 'No. I don'}"
                    + (f" {name} {where}. Nothing is logged." if ask == "missed"
                       else f"'t see {name} logged {where}."))
        cs = st["courses"]
        if not cs:
            return f"No. {name} has no course on file for you, and nothing is logged {where}."
        first = min(c["start_date"] for c in cs)
        if d < first:
            return f"No. {name} wasn't started yet {where}; its course begins {_md(first, d, speech)}."
        return f"No. {name} wasn't on an active course {where}, and nothing is logged."
    n, t = st["counted"], len(st["taken"])
    span = _span(p, today, speech)
    if n == 0:
        if st["pending_today"]:
            return f"{name}, {span}: nothing to count yet, today isn't logged yet."
        return f"{name} wasn't on an active course in {span}, and nothing is logged."
    if st["missed"] and p["ask"] in ("missed", "count_missed"):
        head = f"{name}, {span}: missed {len(st['missed'])} of {n} days; {_missed_text(st['missed'], today, speech, 12 if speech else None)}."
    elif st["missed"]:
        head = f"{name}, {span}: {t} of {n} days; missed {_missed_text(st['missed'], today, speech, 12 if speech else None)}."
    elif t == n:
        head = f"{name}, {span}: {t} of {n} days. None missed."
    else:
        head = f"{name}, {span}: {t} of {n} days."
    extra = []
    if st["pending_today"]:
        extra.append("Today isn't logged yet, so it isn't counted.")
    if st["uncounted"]:
        extra.append(f"{st['uncounted']} day{'s' if st['uncounted'] != 1 else ''} before the course started "
                     f"or after it ended aren't counted.")
    return " ".join([head] + extra)


def _scope(p, data, drugs_all):
    """(drugs in scope, note) for the no-name and class forms."""
    cls = p.get("cls")
    ids = {c["drug_id"] for c in data["courses"]}
    ids |= {c["drug_id"] for c in data["courses"] if any(l["course_id"] == c["course_id"] for l in data["logs"])}
    ds = [d for d in drugs_all if d["drug_id"] in ids]
    if cls:
        ds = [d for d in ds if d.get("classification") == cls]
    return ds


def _all_form(p, data, today, speech):
    days = _days(p["start"], p["end"], today)
    scope = _scope(p, data, data["drugs"])
    sts = [_stats(d, data, days, today) for d in scope]
    cls = p.get("cls")
    who = f"{cls} drugs" if cls else "drugs"
    if p["single"]:
        d = p["start"]
        where = _daylabel(p, today, speech)
        got = [s for s in sts if s["taken"]]
        pend = [s for s in sts if not s["taken"] and (s["pending_today"] or s["missed"])]
        items = []
        for s in got:
            det = _detail(s["logged"][d])
            items.append(_disp(s["drug"]["name"]) + (f" ({det})" if det else ""))
        if not got:
            line = f"Nothing is logged {where if where.startswith('on ') else 'for ' + where}" + (f" among your {who}." if cls else ".")
        elif speech:
            line = f"For {where} you took {len(got)} {'drug' if len(got) == 1 else 'drugs'}: {_join(items, True)}."
        else:
            line = f"Logged {where}, {len(got)} {'drug' if len(got) == 1 else 'drugs'}:\n" + "\n".join("- " + i for i in items)
        if p["ask"] in ("taken", "missed", "count", "count_missed") and pend:
            names = [_disp(s["drug"]["name"]) for s in pend]
            tag = "Not logged yet" if d == today else "Not logged"
            line += (" " if speech else "\n") + f"{tag}: {_join(names, speech)}."
        return line
    span = _span(p, today, speech)
    rows = [s for s in sts if s["counted"] or s["taken"]]
    if not rows:
        return f"Nothing is logged for {span}" + (f" among your {who}." if cls else ".")
    parts = []
    for s in rows:
        parts.append(f"{_disp(s['drug']['name'])}: {len(s['taken'])} of {s['counted']} days")
    if speech:
        return f"For {span}: " + "; ".join(parts) + "."
    return f"Your {who}, {span}:\n" + "\n".join("- " + x for x in parts) \
        + "\nAsk about one drug to hear which days were missed."


def build_reply(p, data, today, speech=False):
    """Text for a parsed question. speech=True spells dates out for the voice."""
    if p["start"] > today:
        return (f"That's {_daylabel(p, today, speech) if p['single'] else p['label']}, which hasn't happened yet, "
                f"so nothing is logged.")
    if not data.get("patient"):
        return "I don't have a patient on file, so there's no drug log to check."
    prefix = ""
    if data.get("patients", 1) > 1:
        prefix = f"For {data['patient']['first_name']} {data['patient']['last_name']}: "
    drugs = data["drugs"]
    phrase = p["phrase"]
    days = _days(p["start"], p["end"], today)

    kind = p.get("resolve")
    if kind == "all":
        return prefix + _all_form(p, data, today, speech)
    if kind == "class":
        return prefix + _all_form(p, data, today, speech)
    if kind == "drug":
        sts = [_stats(d, data, days, today) for d in p["matches"]]
        return prefix + (" " if speech else "\n").join(_one_drug(s, p, today, speech) for s in sts)
    active = sorted({_disp(d["name"]) for d in drugs
                     if any(c["drug_id"] == d["drug_id"] and c["start_date"] <= today
                            and (c["end_date"] is None or c["end_date"] >= today) for c in data["courses"])},
                    key=str.lower)
    if kind == "unmapped":
        q = p.get("qualifier") or phrase
        base = (f"I can't tell which drug is your {q} medicine. The drug list doesn't record what each drug is for, "
                f"so I won't guess. Which drug do you mean?")
        if active:
            base += f" You're taking: {_join(active, speech)}."
        return prefix + base
    # not found
    base = f"I don't have a drug called {phrase} on your drug list."
    close = _close_names(phrase, drugs)
    if close:
        base += f" Did you mean {_join(close, speech).replace(', and ', ' or ') if speech else ' or '.join(close)}?"
    elif active:
        base += f" You're taking: {_join(active, speech)}."
    return prefix + base


def resolve(p, drugs):
    """Add p['resolve'] ('all'|'class'|'drug'|'unmapped'|'notfound'), and matches/cls/qualifier."""
    phrase = p["phrase"]
    if _GENERIC_ALL.match(phrase):
        p["resolve"] = "all"
        return p
    cls = _class_of(phrase)
    if cls:
        p.update(resolve="class", cls=cls)
        return p
    ms = match_drugs(phrase, drugs)
    q = None
    mm = re.match(r"^(?P<q>.+?)\s+" + _GENERIC_NOUN + r"$", phrase, re.I)
    if mm:
        q = mm.group("q").strip()
        if not ms:
            ms = match_drugs(q, drugs)
    if ms and len(ms) <= 4:
        p.update(resolve="drug", matches=ms)
        return p
    if ms:
        p.update(resolve="notfound")
        p["phrase"] = phrase + " (several drugs match: " + ", ".join(_disp(d["name"]) for d in ms[:6]) + ")"
        return p
    if q and _class_of(q):
        p.update(resolve="class", cls=_class_of(q))
        return p
    if q:
        p.update(resolve="unmapped", qualifier=q)
        return p
    p["resolve"] = "notfound"
    return p


def answer(text, today=None, db=None):
    """(display, [speech], parsed) for a did-I-take question; None when it isn't one."""
    today = today or manila_today()
    p = parse(text, today=today)
    if not p:
        return None
    data = fetch(p["start"], min(p["end"], today), db=db)
    resolve(p, data["drugs"])
    if p["resolve"] in ("notfound", "unmapped") and _NOT_A_DRUG_START.match(p["raw_phrase"] or ""):
        return None                                    # "did I take out the trash" -> not ours
    if p["resolve"] == "notfound" and not p["when_given"] and not data["drugs"]:
        return None
    display = build_reply(p, data, today, speech=False)
    spoken = build_reply(p, data, today, speech=True)
    return display, [spoken], p
