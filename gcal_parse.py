"""Dates, times and calendar commands for Albert's Google Calendar link (2026-12-14).

Pure functions, no network. Everything is Asia/Manila. Used by gcal.py / voice.py /
phrasing.py. The command layer only ever turns a sentence into a plain dict
({'op': 'read' | 'create' | 'remind' | 'move' | 'delete', ...}); nothing here writes anything.

    parse_command("remind me to call mom tomorrow at 3pm", now)
    -> {'op': 'remind', 'title': 'Call mom', 'when': {...}}
"""
from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

MANILA = ZoneInfo("Asia/Manila")

_NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
        "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
        "thirty": 30, "forty": 40, "forty five": 45, "sixty": 60, "couple": 2, "couple of": 2, "few": 3}
_NUMRE = r"(?:\d+(?:\.\d+)?|half\s+an?|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty[\s-]five|forty|sixty|a\s+couple\s+of|a\s+few)"
_MONTHS = {"january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
           "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9,
           "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12}
_MON = r"(?:january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)"
_WD = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3,
       "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sunday": 6}
_WDRE = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues|tue|wed|thurs|thur|thu|fri)"
DAYPART_HOUR = {"morning": 9, "afternoon": 15, "evening": 18, "night": 20, "tonight": 20}

DEFAULT_EVENT_MIN = 60
DEFAULT_REMINDER_MIN = 15
DEFAULT_REMINDER_HOUR = 9          # "remind me tomorrow" with no time


def _n(tok):
    t = re.sub(r"\s+", " ", (tok or "").strip().lower().replace("-", " "))
    if t.startswith("half"):
        return 0.5
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        return float(t)
    return float(_NUM.get(t, 1))


def _unit_min(n, u):
    u = u.lower()
    if u.startswith("min"):
        return int(round(n))
    if u.startswith(("hour", "hr")):
        return int(round(n * 60))
    if u.startswith("day"):
        return int(round(n * 1440))
    if u.startswith("week"):
        return int(round(n * 10080))
    return int(round(n))


def _now(now):
    return now.astimezone(MANILA) if now else dt.datetime.now(MANILA)


# ------------------------------------------------------------------ extraction
_REM_LEAD = re.compile(
    r"[,;]?\s*(?:and\s+)?(?:with\s+)?(?:an?\s+)?(?P<kind>(?:popup|pop-up|email|e-mail)\s+)?"
    r"(?:remind\s+me|reminder|alert\s+me|alert|notify\s+me|notification)s?\s+(?:me\s+)?"
    r"(?P<n>" + _NUMRE + r")\s*(?P<u>minutes?|mins?|hours?|hrs?|days?|weeks?)\s+(?:before|ahead|earlier|prior)\b", re.I)
_DURATION = re.compile(r"\bfor\s+(?P<n>" + _NUMRE + r")\s*(?P<u>minutes?|mins?|hours?|hrs?)\b(?:\s+long)?", re.I)
_REL = re.compile(r"\b(?:in|after)\s+(?P<n>" + _NUMRE + r")\s*(?P<u>minutes?|mins?|hours?|hrs?|days?|weeks?)\b"
                  r"(?:\s+(?:from\s+now|time))?", re.I)
_RANGE = re.compile(
    r"\b(?:from\s+)?(?P<h1>\d{1,2})(?::(?P<m1>\d{2}))?\s*(?P<ap1>a\.?m\.?|p\.?m\.?)?\s*(?:-|to|until|till|through)\s*"
    r"(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<ap2>a\.?m\.?|p\.?m\.?)\b", re.I)
_DAYAFTER = re.compile(r"\b(?:the\s+)?day\s+after\s+tomorrow\b", re.I)
_TOMORROW = re.compile(r"\btomorrow\b", re.I)
_TODAY = re.compile(r"\b(?:today|tonight)\b", re.I)
_WEEKDAY = re.compile(r"\b(?:(?P<mod>this|next|coming|on)\s+)?(?:(?:the\s+)?)(?P<wd>" + _WDRE + r")\b", re.I)
_MD = re.compile(r"\b(?:on\s+)?(?:the\s+)?(?P<mon>" + _MON + r")\.?\s+(?P<d>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<y>20\d{2}))?\b", re.I)
_DM = re.compile(r"\b(?:on\s+)?(?:the\s+)?(?P<d>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<mon>" + _MON + r")\b\.?(?:,?\s+(?P<y>20\d{2}))?", re.I)
_ISO = re.compile(r"\b(?P<y>20\d{2})-(?P<m>\d{1,2})-(?P<d>\d{1,2})\b")
_SLASH = re.compile(r"\b(?P<m>\d{1,2})/(?P<d>\d{1,2})(?:/(?P<y>\d{2,4}))?\b")
_ONTHE = re.compile(r"\bon\s+the\s+(?P<d>\d{1,2})(?:st|nd|rd|th)\b", re.I)
_NEXTWEEK = re.compile(r"\bnext\s+week\b", re.I)
_WEEKEND = re.compile(r"\b(?:this|next)\s+weekend\b|\bon\s+the\s+weekend\b", re.I)
_DAYPART = re.compile(r"\b(?:(?:this|in\s+the|at)\s+)?(?P<dp>morning|afternoon|evening|night|tonight)\b", re.I)
_AMPM = re.compile(r"\b(?:at\s+|@\s*)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?=\W|$)", re.I)
_HHMM = re.compile(r"\b(?:at\s+)?(?P<h>\d{1,2}):(?P<m>\d{2})\b(?!\s*(?:am|pm))", re.I)
_ATHOUR = re.compile(r"\bat\s+(?P<h>\d{1,2})(?:\s*o'?\s*clock)?\b(?!\s*(?::|am|pm|a\.m|p\.m|%|percent|dollars?|bucks))", re.I)
_OCLOCK = re.compile(r"\b(?P<h>\d{1,2})\s*o'?\s*clock\b", re.I)
_NOON = re.compile(r"\b(?:at\s+)?(?P<w>noon|midday|midnight)\b", re.I)
_AMWORD = re.compile(r"\b(?P<ap>in\s+the\s+morning|in\s+the\s+afternoon|in\s+the\s+evening|at\s+night|tonight|this\s+(?:morning|afternoon|evening))\b", re.I)
_TRIM_TAIL = re.compile(r"(?:[\s,;:.-]+|\b(?:on|at|by|for|in|from|until|till|this|next|the|to|and|a|an|of|with|around|about)\b)+$", re.I)
_TRIM_HEAD = re.compile(r"^(?:[\s,;:.-]+|\b(?:to|that|about|of|for|the|and|a|an|my|called|named|titled|saying|an?\s+event|an?\s+appointment|an?\s+meeting)\b)+", re.I)


def _cut(work, m):
    return work[:m.start()] + " " + work[m.end():]


def _hour24(h, m, ap=None, dp=None):
    """(hour, minute) from a spoken hour, an optional am/pm, and an optional part of the day."""
    h = int(h)
    m = int(m or 0)
    if ap:
        a = ap.lower().replace(".", "")[0]
        if a == "p" and h < 12:
            h += 12
        elif a == "a" and h == 12:
            h = 0
        return h, m
    if h > 12:
        return h, m
    if dp in ("afternoon", "evening", "night", "tonight") and h < 12:
        return h + 12, m
    if dp == "morning":
        return (0 if h == 12 else h), m
    if h == 12:
        return 12, m
    if 1 <= h <= 6:
        return h + 12, m
    return h, m


def extract(text, now=None):
    """Split free text into (title, when). 'when' is a dict:
    start (aware datetime, or None), all_day, has_date, has_time, end, duration_min, reminders
    [(method, minutes)], date (datetime.date or None), relative (True when 'in 30 minutes')."""
    now = _now(now)
    work = " " + (text or "") + " "
    when = {"start": None, "end": None, "all_day": False, "has_date": False, "has_time": False,
            "duration_min": None, "reminders": [], "date": None, "relative": False, "time_defaulted": False,
            "date_explicit": False}
    today = now.date()

    for m in list(_REM_LEAD.finditer(work))[:3]:
        method = "email" if (m.group("kind") or "").lower().startswith(("email", "e-mail")) else "popup"
        when["reminders"].append((method, _unit_min(_n(m.group("n")), m.group("u"))))
    work = _REM_LEAD.sub(" ", work)

    m = _DURATION.search(work)
    if m:
        when["duration_min"] = max(1, _unit_min(_n(m.group("n")), m.group("u")))
        work = _cut(work, m)

    d = None
    weekday_today = False
    t = None            # (hour, minute)
    dpart = None
    rel = _REL.search(work)
    if rel:
        mins = _unit_min(_n(rel.group("n")), rel.group("u"))
        base = now.replace(second=0, microsecond=0) + dt.timedelta(minutes=mins)
        if rel.group("u").lower().startswith(("day", "week")):
            d = base.date()
        else:
            d, t = base.date(), (base.hour, base.minute)
            when["relative"] = True
        work = _cut(work, rel)

    mr = _RANGE.search(work)
    end_t = None
    if mr and (mr.group("ap2")):
        ap2 = mr.group("ap2")
        ap1 = mr.group("ap1") or ap2
        t = _hour24(mr.group("h1"), mr.group("m1"), ap1)
        end_t = _hour24(mr.group("h2"), mr.group("m2"), ap2)
        work = _cut(work, mr)

    if d is None:
        for pat, kind in ((_DAYAFTER, "dat"), (_TOMORROW, "tom"), (_TODAY, "today")):
            m = pat.search(work)
            if m:
                if kind == "dat":
                    d = today + dt.timedelta(days=2)
                elif kind == "tom":
                    d = today + dt.timedelta(days=1)
                else:
                    d = today
                    if m.group(0).lower() == "tonight":
                        dpart = "tonight"
                work = _cut(work, m)
                break
    if d is None:
        for pat in (_ISO, _MD, _DM, _SLASH, _ONTHE):
            m = pat.search(work)
            if not m:
                continue
            g = m.groupdict()
            try:
                if pat is _ISO:
                    y, mo, da = int(g["y"]), int(g["m"]), int(g["d"])
                elif pat is _SLASH:
                    mo, da = int(g["m"]), int(g["d"])
                    y = int(g["y"]) if g.get("y") else None
                    if y is not None and y < 100:
                        y += 2000
                elif pat is _ONTHE:
                    da = int(g["d"])
                    mo = today.month
                    y = today.year
                    if da < today.day:
                        mo += 1
                        if mo > 12:
                            mo, y = 1, y + 1
                else:
                    mo, da = _MONTHS[g["mon"].lower()], int(g["d"])
                    y = int(g["y"]) if g.get("y") else None
                if pat is not _ONTHE and y is None:
                    y = today.year
                    if dt.date(y, mo, da) < today:
                        y += 1
                d = dt.date(y, mo, da)
                work = _cut(work, m)
                break
            except (ValueError, KeyError):
                continue
    if d is None:
        m = _WEEKDAY.search(work)
        if m and not re.match(r"^(?:mon|sun|sat)$", m.group("wd"), re.I):
            wd = _WD[m.group("wd").lower()]
            mod = (m.group("mod") or "").lower()
            ahead = (wd - today.weekday()) % 7
            if mod == "next":
                end_of_week = 6 - today.weekday()          # days until this Sunday
                if ahead <= end_of_week:
                    ahead += 7                              # "next Tuesday" is next week's Tuesday
            d = today + dt.timedelta(days=ahead)
            work = _cut(work, m)
            weekday_today = (ahead == 0)
    if d is None:
        m = _WEEKEND.search(work)
        if m:
            ahead = (5 - today.weekday()) % 7
            if ahead == 0 and "next" in m.group(0).lower():
                ahead = 7
            d = today + dt.timedelta(days=ahead)
            work = _cut(work, m)
    if d is None:
        m = _NEXTWEEK.search(work)
        if m:
            d = today + dt.timedelta(days=7 - today.weekday())
            work = _cut(work, m)

    if t is None:
        for pat in (_AMPM, _HHMM, _NOON, _OCLOCK, _ATHOUR):
            m = pat.search(work)
            if not m:
                continue
            g = m.groupdict()
            if pat is _NOON:
                w = g["w"].lower()
                t = (0, 0) if w == "midnight" else (12, 0)
                work = _cut(work, m)
                break
            ctx = _AMWORD.search(work) or _DAYPART.search(work)
            dp = dpart

            if ctx:
                dp = re.sub(r"^(?:in\s+the|at|this)\s+", "", ctx.group(0).lower()).strip()
                dp = "night" if dp == "night" else dp
            t = _hour24(g["h"], g.get("m"), g.get("ap") if pat is _AMPM else None, dp)
            if not (0 <= t[0] <= 23 and 0 <= t[1] <= 59):
                t = None
                continue
            work = _cut(work, m)
            if ctx:
                ctx2 = _AMWORD.search(work) or _DAYPART.search(work)
                if ctx2:
                    work = _cut(work, ctx2)
            break
    if t is None and dpart == "tonight":
        t = (DAYPART_HOUR["tonight"], 0)
        when["time_defaulted"] = True
    if t is None:
        m = _DAYPART.search(work)
        if m:
            dp = m.group("dp").lower()
            if dp == "tonight" and d is None:
                d = today
            t = (DAYPART_HOUR[dp], 0)
            when["time_defaulted"] = True
            work = _cut(work, m)
    else:
        m = _AMWORD.search(work) or _DAYPART.search(work)
        if m and not when["relative"]:
            work = _cut(work, m)

    # Resolve
    when["date_explicit"] = d is not None
    if t is not None and d is None:
        cand = dt.datetime.combine(today, dt.time(*t), MANILA)
        d = today if cand > now else today + dt.timedelta(days=1)
    if d is not None and weekday_today and t is not None:
        cand = dt.datetime.combine(d, dt.time(*t), MANILA)
        if cand <= now:
            d = d + dt.timedelta(days=7)
    if d is not None:
        when["has_date"] = True
        when["date"] = d
    if t is not None:
        when["has_time"] = True
        when["start"] = dt.datetime.combine(d, dt.time(*t), MANILA)
        if end_t is not None:
            e = dt.datetime.combine(d, dt.time(*end_t), MANILA)
            if e <= when["start"]:
                e += dt.timedelta(days=1)
            when["end"] = e
        elif when["duration_min"]:
            when["end"] = when["start"] + dt.timedelta(minutes=when["duration_min"])
    elif d is not None:
        when["all_day"] = True

    title = re.sub(r"\s+", " ", work).strip()
    for _ in range(3):
        title = _TRIM_TAIL.sub("", title).strip()
        title = _TRIM_HEAD.sub("", title).strip()
    title = title.strip(" ,;:.-\"'")
    return title, when


def cap(title):
    t = (title or "").strip()
    return t[:1].upper() + t[1:] if t else t


# ------------------------------------------------------------------ range for reading
def parse_range(text, now=None):
    """(start, end, label) for 'today', 'tomorrow', 'this week', 'on Friday', 'December 20', ... or None."""
    now = _now(now)
    t = " " + re.sub(r"\s+", " ", (text or "").lower()) + " "
    today = now.date()

    def day(d, label):
        s = dt.datetime.combine(d, dt.time(0, 0), MANILA)
        return s, s + dt.timedelta(days=1), label

    if re.search(r"\bnext\s+(?:7|seven)\s+days\b|\bcoming\s+(?:7|seven)\s+days\b|\bcoming\s+up\b|\bupcoming\b|\bnext\s+few\s+days\b", t):
        s = now.replace(second=0, microsecond=0)
        return s, dt.datetime.combine(today + dt.timedelta(days=7), dt.time(0), MANILA), "the next 7 days"
    if re.search(r"\bnext\s+week\b", t):
        mon = today + dt.timedelta(days=7 - today.weekday())
        return (dt.datetime.combine(mon, dt.time(0), MANILA),
                dt.datetime.combine(mon + dt.timedelta(days=7), dt.time(0), MANILA), "next week")
    if re.search(r"\bthis\s+week\b|\bthe\s+week\b|\bthis\s+week's\b", t):
        end = today + dt.timedelta(days=7 - today.weekday())
        return (now.replace(second=0, microsecond=0), dt.datetime.combine(end, dt.time(0), MANILA), "this week")
    if re.search(r"\bnext\s+month\b", t):
        y, mo = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        y2, mo2 = (y + 1, 1) if mo == 12 else (y, mo + 1)
        return (dt.datetime(y, mo, 1, tzinfo=MANILA), dt.datetime(y2, mo2, 1, tzinfo=MANILA), "next month")
    if re.search(r"\bthis\s+month\b", t):
        y2, mo2 = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        return (now.replace(second=0, microsecond=0), dt.datetime(y2, mo2, 1, tzinfo=MANILA), "this month")
    if re.search(r"\b(?:this|next)\s+weekend\b", t):
        ahead = (5 - today.weekday()) % 7
        if "next" in t:
            ahead += 7 if ahead == 0 else 0
        sat = today + dt.timedelta(days=ahead)
        return (dt.datetime.combine(sat, dt.time(0), MANILA),
                dt.datetime.combine(sat + dt.timedelta(days=2), dt.time(0), MANILA), "this weekend" if "this" in t else "next weekend")
    if re.search(r"\bday\s+after\s+tomorrow\b", t):
        return day(today + dt.timedelta(days=2), "the day after tomorrow")
    if re.search(r"\btomorrow\b", t):
        return day(today + dt.timedelta(days=1), "tomorrow")
    if re.search(r"\b(?:today|tonight)\b", t):
        if "tonight" in t and "today" not in t:
            s = dt.datetime.combine(today, dt.time(17), MANILA)
            return max(s, now.replace(second=0, microsecond=0)), dt.datetime.combine(today + dt.timedelta(days=1), dt.time(0), MANILA), "tonight"
        return (now.replace(second=0, microsecond=0) if False else dt.datetime.combine(today, dt.time(0), MANILA),
                dt.datetime.combine(today + dt.timedelta(days=1), dt.time(0), MANILA), "today")
    _, w = extract(t, now)
    if w["has_date"] and not w["relative"]:
        d = w["date"]
        label = "today" if d == today else "tomorrow" if d == today + dt.timedelta(days=1) else d.strftime("%a %b ") + str(d.day)
        return day(d, label)
    return None


# ------------------------------------------------------------------ commands
_PRE = r"^\s*(?:please\s+)?"
_WHEN_WORDS = (r"(?:today|tonight|tomorrow|this\s+(?:week|weekend|month|morning|afternoon|evening)|next\s+(?:week|weekend|month|7\s+days|seven\s+days|few\s+days)|"
               r"the\s+week|(?:on\s+)?(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|on\s+" + _MON + r"\b|" + _MON + r"\s+\d|day\s+after\s+tomorrow|coming\s+up|upcoming)")
_THING = r"(?:calendar|schedule|agenda|appointments?|events?|meetings?|plans?|reminders?)"

_READ_WHATS_ON = re.compile(
    _PRE + r"(?:what(?:'s|\s+is|s|\s+have\s+i\s+got|\s+do\s+i\s+have|\s+am\s+i\s+doing)?\s+(?:going\s+on\s+|coming\s+up\s+)?(?:on|in|for|from)?\s*(?:my|the)?\s*(?:google\s+)?" + _THING + r"|"
    r"(?:read|tell\s+me|give\s+me|show\s+me|list|check|pull\s+up|get|look\s+at|what\s+about)\s+(?:me\s+)?(?:my|the)\s+(?:google\s+)?(?:upcoming\s+)?" + _THING + r"|"
    r"(?:do\s+i\s+have|have\s+i\s+got|am\s+i\s+(?:free|busy|booked))\s+(?:anything|something|any\s+(?:plans|events|appointments|meetings))?\s*(?:on\s+my\s+(?:google\s+)?" + _THING + r")?)"
    r"(?P<rest>.*)$", re.I)
_READ_WHAT_DO_I = re.compile(
    _PRE + r"(?:what\s+(?:do\s+i\s+have|have\s+i\s+got|am\s+i\s+doing)|what's\s+my\s+day\s+look\s+like|how\s+(?:does|is)\s+my\s+(?:day|week)\s+look)"
    r"(?P<rest>.*)$", re.I)
_READ_NEXT = re.compile(_PRE + r"(?:what(?:'s|\s+is|s)\s+(?:my|the)\s+next|when(?:'s|\s+is|s)\s+my\s+next|tell\s+me\s+my\s+next|read\s+me\s+my\s+next)\s+(?:google\s+)?(?:calendar\s+)?(?:event|appointment|meeting|reminder)\b[\s.!?]*$", re.I)
_READ_SHOWBARE = re.compile(_PRE + r"(?:show(?:\s+me)?|list|give\s+me|pull\s+up|open|bring\s+up|go\s+to|take\s+me\s+to)\s+(?:my\s+|the\s+)?(?:google\s+)?" + _THING + r"[\s.!?]*$", re.I)

_ADD_TO_CAL = re.compile(
    _PRE + r"(?:add|put|schedule|book|create|set\s+up|make|enter|log|save|write|stick|pencil|slot|place)\s+(?P<body>.+?)\s+(?:to|on|in|onto|into|for)\s+(?:my\s+|the\s+)?(?:google\s+)?calend[ae]r(?P<rest>.*)$", re.I)
_ADD_EVENT = re.compile(
    _PRE + r"(?:add|create|make|set\s+up|put|new|enter)\s+(?:me\s+)?(?:(?:a|an|the|my)\s+)?(?:new\s+)?(?:calendar\s+)?(?P<noun>event|appointment|meeting|reminder|entry)\b(?P<rest>.*)$", re.I)
_SCHEDULE = re.compile(
    _PRE + r"(?:schedule|book|set\s+up|arrange|pencil\s+in)\s+(?:me\s+)?(?:(?:a|an|the|my)\s+)?(?P<body>.+)$", re.I)
_REMIND = re.compile(
    _PRE + r"(?:remind\s+me|set\s+(?:me\s+)?(?:an?\s+)?(?:(?:google\s+)?calendar\s+)?reminder|add\s+(?:an?\s+)?reminder|create\s+(?:an?\s+)?reminder|make\s+(?:an?\s+)?reminder|reminder)"
    r"(?:\s*[:,]|\s+)?(?P<body>.*)$", re.I)
_DELETE = re.compile(
    _PRE + r"(?:delete|remove|cancel|clear|drop|scrap|take\s+off)\s+(?:my\s+|the\s+|that\s+)?(?P<ref>.+?)\s+(?:event|appointment|meeting|reminder)(?P<rest>(?:\s+(?:on|from|off|at|for|this|next|tomorrow|today|in)\b.*)?)$", re.I)
_DELETE_CAL = re.compile(
    _PRE + r"(?:delete|remove|cancel|clear|take)\s+(?:my\s+|the\s+)?(?P<ref>.+?)\s+(?:from|off)\s+(?:my\s+|the\s+)?(?:google\s+)?calend[ae]r(?P<rest>.*)$", re.I)
_MOVE = re.compile(
    _PRE + r"(?:move|reschedule|push|shift|change|postpone|bump)\s+(?:my\s+|the\s+)?(?P<ref>.+?)\s*(?P<noun>event|appointment|meeting|reminder)?\s+(?:to|until|till|for|back\s+to)\s+(?P<when>.+)$", re.I)

_REPEAT = re.compile(r"\b(?:every\s+(?:day|week|month|year|other|\d+|monday|tuesday|wednesday|thursday|friday|saturday|sunday|morning|evening|night)|daily|weekly|monthly|yearly|annually|each\s+(?:day|week|month|year)|repeat(?:ing)?|recurring)\b", re.I)
_NO_GENERIC_REF = re.compile(r"^(?:it|that|this|them|those|these|one|the\s+one|everything|all|my|a)$", re.I)


def _clean_ref(ref):
    r = re.sub(r"\s+", " ", (ref or "")).strip(" ,.;:'\"")
    r = re.sub(r"^(?:my|the|that|this)\s+", "", r, flags=re.I)
    return r


def _strip(text):
    # strip_filler folds punctuation away; keep the colon in 9:30, the slash in 12/21 and a.m./p.m.
    raw = re.sub(r"\b([ap])\.m\b\.?", r"\1m", text or "", flags=re.I)
    raw = raw.replace(":", "xqcolx").replace("/", "xqslashx")
    raw = re.sub(r"(?<=\d)-(?=\d)", "xqdashx", raw)
    try:
        from phrasing import strip_filler
        t = strip_filler(raw)
    except Exception:                                   # noqa: BLE001
        t = raw
    t = t.replace("xqcolx", ":").replace("xqslashx", "/").replace("xqdashx", "-")
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"[\s.!?]+$", "", t)


def parse_command(text, now=None):
    """A calendar command as a dict, or None when the sentence is not one."""
    now = _now(now)
    t = _strip(text)
    if not t or len(t.split()) > 40:
        return None

    if _REPEAT.search(t) and re.search(r"\b(?:calendar|events?|appointments?|meetings?|reminders?|remind)\b", t, re.I) \
            and not (re.search(r"\b(?:notes?|lists?)\b", t, re.I) and not re.search(r"\bcalendar\b", t, re.I)) \
            and re.match(r"^\s*(?:remind\s+me|(?:add|put|schedule|book|create|set|make)\b)", t, re.I):
        return {"op": "repeat_unsupported", "text": t}

    # --- reminders: "remind me to call mom tomorrow at 3pm"
    m = _REMIND.match(t)
    if m and (re.match(r"^\s*remind\s+me", t, re.I) or re.match(r"^\s*(?:set|add|create|make)\b", t, re.I) or t.lower().startswith("reminder")):
        body = (m.group("body") or "").strip()
        body = re.sub(r"^(?:(?:for|on)\s+(?:me\s+)?)?", "", body, flags=re.I) if re.match(r"^(?:set|add|create|make)", t, re.I) else body
        title, when = extract(body, now)
        title = re.sub(r"^(?:to|about|that|of)\s+", "", title, flags=re.I).strip()
        return {"op": "remind", "title": cap(title), "when": when, "text": t}

    # --- delete / cancel (needs an event word or "calendar")
    m = _DELETE.match(t) or _DELETE_CAL.match(t)
    if m:
        ref = _clean_ref(m.group("ref"))
        if ref and not _NO_GENERIC_REF.match(ref):
            title, when = extract(ref + " " + (m.group("rest") or ""), now)
            return {"op": "delete", "ref": title or ref, "when": when, "text": t}

    # --- move / reschedule
    m = _MOVE.match(t)
    if m and (m.group("noun") or re.match(r"^\s*(?:reschedule|postpone)\b", t, re.I) or re.search(r"\bcalendar\b", t, re.I)):
        ref = _clean_ref(m.group("ref"))
        _, when = extract(m.group("when"), now)
        if ref and not _NO_GENERIC_REF.match(ref) and (when["has_date"] or when["has_time"]):
            return {"op": "move", "ref": ref, "when": when, "text": t}

    # --- add to the calendar
    m = _ADD_TO_CAL.match(t)
    if m:
        title, when = extract((m.group("body") or "") + " " + (m.group("rest") or ""), now)
        title = re.sub(r"^(?:an?\s+)?(?:new\s+)?(?:event|appointment|meeting|reminder)\s*(?:called|named|titled|for|about|:)?\s*", "", title, flags=re.I) or title
        return {"op": "create", "title": cap(title), "when": when, "text": t}
    m = _ADD_EVENT.match(t)
    if m:
        rest = (m.group("rest") or "")
        rest = re.sub(r"\b(?:to|on|in|onto|into)\s+(?:my\s+|the\s+)?(?:google\s+)?calend[ae]r\b", " ", rest, flags=re.I)
        rest = rest.strip()
        named = re.match(r"^(?:called|named|titled|saying|[:,-])\s*", rest, re.I)
        if named:
            body = rest[named.end():]
        elif re.match(r"^(?:for|about)\s+", rest, re.I):
            body = re.sub(r"^(?:for|about)\s+", "", rest, flags=re.I)
        else:
            body = m.group("noun") + " " + rest
        title, when = extract(body, now)
        return {"op": "create", "title": cap(title), "when": when, "text": t}
    m = _SCHEDULE.match(t)
    if m:
        title, when = extract(m.group("body"), now)
        if title and (when["has_date"] or when["has_time"]):
            return {"op": "create", "title": cap(title), "when": when, "text": t}

    # --- read
    if _READ_NEXT.match(t):
        return {"op": "read", "range": None, "next": True, "label": "next", "text": t}
    m = _READ_WHATS_ON.match(t)
    verb_read = bool(re.match(r"^\s*(?:please\s+)?(?:what|read|tell|check|do\s+i|have\s+i|am\s+i|how)", t, re.I))
    if m:
        rest = m.group("rest") or ""
        rng = parse_range(rest, now) or (parse_range(t, now) if verb_read else None)
        bare = re.match(r"^\s*(?:please\s+)?(?:show|list|give|pull|get|look|check)", t, re.I)
        if rng is None and bare and not re.match(r"^\s*(?:please\s+)?(?:read|tell)", t, re.I):
            return None             # "show me my calendar" opens the page
        rng = rng or parse_range("today", now)
        return {"op": "read", "range": rng, "label": rng[2], "text": t}
    m = _READ_WHAT_DO_I.match(t)
    if m:
        rest = m.group("rest") or ""
        left, _w = extract(rest, now)
        left = re.sub(r"\b(?:on|in|for|from|my|the|google|calendar|schedule|agenda|planned|scheduled|going\s+on|coming\s+up|up)\b", " ", left, flags=re.I).strip(" ?.!,")
        if not left and (re.search(_THING, rest, re.I) or re.search(_WHEN_WORDS, rest, re.I) or re.search(r"day\s+look|week\s+look", t, re.I)):
            rng = parse_range(rest, now) or parse_range(t, now) or parse_range("today", now)
            if re.search(r"week\s+look", t, re.I):
                rng = parse_range("this week", now)
            return {"op": "read", "range": rng, "label": rng[2], "text": t}
    return None


# ------------------------------------------------------------------ words
def fmt_day(d, now=None):
    now = _now(now)
    today = now.date()
    if d == today:
        return "today"
    if d == today + dt.timedelta(days=1):
        return "tomorrow"
    return d.strftime("%a %b ") + str(d.day)


def fmt_time(x):
    s = x.strftime("%I:%M %p").lstrip("0")
    return s.replace(":00 ", " ")


def fmt_when(start, all_day=False, end=None, now=None):
    """'Tue Dec 15, 3 PM-4 PM' / 'Tue Dec 15 (all day)'."""
    d = start.date() if isinstance(start, dt.datetime) else start
    day = d.strftime("%a %b ") + str(d.day)
    if all_day or not isinstance(start, dt.datetime):
        return f"{day} (all day)"
    s = fmt_time(start.astimezone(MANILA))
    if end is not None:
        e = fmt_time(end.astimezone(MANILA))
        return f"{day}, {s}-{e}"
    return f"{day}, {s}"
