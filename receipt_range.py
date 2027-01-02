#!/usr/bin/env python3
"""receipt_range.py -- Albert chat/voice intents for List Receipts and Totals.

Opens the /receipts/list screen with fields prefilled and results shown:
  "List my receipts by date from January 1, 2026 to December 31, 2026"
  "List my receipts by category Groceries last month"
  "List my receipts by merchant Example Market from 2026-01-01 to 2026-01-31"
  "List my receipts from 2026-01-01 to 2026-01-31"
  "List receipts and totals"

Single-month phrases without "by date / category / merchant" (e.g.
"List my receipts for December 2026") are left to receipt_month.py, and bare
"List my receipts" is left to list_catalog.py.
"""
import calendar
import datetime
import re
from urllib.parse import urlencode

import receipt_month as rm

MONTHS = rm.MONTHS
_MONTH_RX = rm._MONTH_RX

_PRE = rm._PRE
_VERB = (
    r"(?:(?:list|lists|list's|listed|least|liszt|lest|lyst|show|give|read|tell|"
    r"pull\s+up|open|get)(?:\s+(?:me|out|up))*)"
)
_OWNER = rm._OWNER
_RECEIPTS = rm._RECEIPTS
_POST = rm._POST

_OPEN_SCREEN = re.compile(
    _PRE + r"(?:" + _VERB + r"\s+)?" + _OWNER
    + _RECEIPTS + r"\s+and\s+totals?" + _POST,
    re.I,
)

_BY_MODE = re.compile(
    _PRE + r"(?:" + _VERB + r"\s+)?" + _OWNER + _RECEIPTS
    + r"\s+(?:(?:by|for|with)\s+)?(?P<mode>dates?(?:\s+range)?|categor(?:y|ies)|merchants?|vendors?)"
    + r"(?:[\s,:]+(?P<rest>.+?))?" + _POST,
    re.I,
)

_EXPLICIT_RANGE = re.compile(
    _PRE + r"(?:" + _VERB + r"\s+)?" + _OWNER + _RECEIPTS
    + r"\s+(?P<when>(?:from\s+.+?\s+(?:to|through|thru)\s+.+|between\s+.+?\s+and\s+.+|"
    + r"(?:for\s+|in\s+|during\s+|of\s+)?(?:(?:this|current|last|previous|past)\s+(?:year|week)|"
    + r"(?:the\s+)?(?:last|past)\s+\d+\s+days?|\d{4})))" + _POST,
    re.I,
)

_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.I)

_ONE_DATE = (
    r"(?:"
    r"\d{4}[-\s]\d{1,2}[-\s]\d{1,2}"
    r"|\d{1,2}[/-]\d{1,2}[/-]\d{4}"
    r"|(?:" + _MONTH_RX + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:\s*,?\s*\d{4})?"
    r"|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:" + _MONTH_RX + r")\.?(?:\s*,?\s*\d{4})?"
    r"|today|yesterday"
    r")"
)

_TAIL_RANGE = re.compile(
    r"(?:^|\s+)(?:from\s+(?P<d1>" + _ONE_DATE + r")\s+(?:to|through|thru|-)\s+(?P<d2>" + _ONE_DATE + r")"
    r"|between\s+(?P<b1>" + _ONE_DATE + r")\s+and\s+(?P<b2>" + _ONE_DATE + r")"
    r"|(?P<r1>" + _ONE_DATE + r")\s+(?:to|through|thru)\s+(?P<r2>" + _ONE_DATE + r"))\s*$",
    re.I,
)

_TAIL_PERIOD = re.compile(
    r"(?:^|\s+)(?:(?:for|in|during|of|over)\s+)?"
    r"(?P<period>"
    r"(?:the\s+)?(?:this|current|last|previous|past)\s+(?:month|year|week)"
    r"|(?:the\s+)?(?:last|past)\s+\d+\s+days?"
    r"|(?:the\s+month\s+of\s+)?(?:" + _MONTH_RX + r")\.?(?:\s+(?:of\s+)?\d{4})?"
    r"|\d{4}"
    r")\s*$",
    re.I,
)


def _fold(text):
    return rm._fold(text)


def _clean_date_text(s):
    s = _ORDINAL.sub(r"\1", (s or "").strip())
    s = re.sub(r"\s+", " ", s.replace(",", " ")).strip()
    return s


def parse_single_date(text, today=None, default_year=None):
    """Parse a single spoken or typed date expression into datetime.date or None."""
    today = today or datetime.date.today()
    s = _clean_date_text(text)
    if not s:
        return None
    low = s.lower()
    if low == "today":
        return today
    if low == "yesterday":
        return today - datetime.timedelta(days=1)

    m = re.match(r"^(\d{4})[-\s](\d{1,2})[-\s](\d{1,2})$", s)
    if m:
        y, mo, d = map(int, m.groups())
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None

    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", s)
    if m:
        mo, d, y = map(int, m.groups())
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None

    m = re.match(r"^(" + _MONTH_RX + r")\.?\s+(\d{1,2})(?:\s+(\d{4}))?$", low)
    if m:
        mo = MONTHS[m.group(1)]
        d = int(m.group(2))
        y = int(m.group(3)) if m.group(3) else (default_year or today.year)
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None

    m = re.match(r"^(\d{1,2})\s+(?:of\s+)?(" + _MONTH_RX + r")\.?(?:\s+(\d{4}))?$", low)
    if m:
        d = int(m.group(1))
        mo = MONTHS[m.group(2)]
        y = int(m.group(3)) if m.group(3) else (default_year or today.year)
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None

    return None


def _month_range(year, month):
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, 1), datetime.date(year, month, last_day)


def parse_period(text, today=None):
    """Parse a named period ('last month', 'this year', 'in December 2026', etc.) -> (d1, d2) or None."""
    today = today or datetime.date.today()
    s = re.sub(r"\s+", " ", (text or "").strip().lower())
    s = re.sub(r"^(?:for|in|during|of|over)\s+", "", s)
    s = re.sub(r"^the\s+", "", s)
    if not s:
        return None

    if s in ("this month", "current month"):
        return _month_range(today.year, today.month)
    if s in ("last month", "previous month", "past month"):
        prev = today.replace(day=1) - datetime.timedelta(days=1)
        return _month_range(prev.year, prev.month)
    if s in ("this year", "current year"):
        return datetime.date(today.year, 1, 1), datetime.date(today.year, 12, 31)
    if s in ("last year", "previous year", "past year"):
        y = today.year - 1
        return datetime.date(y, 1, 1), datetime.date(y, 12, 31)
    if s in ("this week", "current week"):
        start = today - datetime.timedelta(days=today.weekday())
        return start, start + datetime.timedelta(days=6)
    if s in ("last week", "previous week", "past week"):
        end = today - datetime.timedelta(days=today.weekday() + 1)
        return end - datetime.timedelta(days=6), end

    m = re.match(r"^(?:last|past)\s+(\d+)\s+days?$", s)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 3660:
            return today - datetime.timedelta(days=n - 1), today

    m = re.match(r"^(\d{4})$", s)
    if m:
        y = int(m.group(1))
        if 1900 <= y <= 2100:
            return datetime.date(y, 1, 1), datetime.date(y, 12, 31)

    m = re.match(r"^(?:month\s+of\s+)?(" + _MONTH_RX + r")\.?(?:\s+(?:of\s+)?(\d{4}))?$", s)
    if m:
        mo = MONTHS[m.group(1)]
        y = int(m.group(2)) if m.group(2) else today.year
        return _month_range(y, mo)

    return None


def _split_trailing_when(text, today):
    """Split (prefix, d1, d2) if text ends with a date range or named period, else (text, None, None)."""
    s = (text or "").strip()
    if not s:
        return "", None, None

    m = _TAIL_RANGE.search(s)
    if m:
        raw1 = m.group("d1") or m.group("b1") or m.group("r1")
        raw2 = m.group("d2") or m.group("b2") or m.group("r2")
        d2 = parse_single_date(raw2, today=today)
        d1 = parse_single_date(raw1, today=today, default_year=(d2.year if d2 else None))
        if d1 and d2:
            if d1 > d2:
                d1, d2 = d2, d1
            prefix = s[:m.start()].strip(" ,;:-")
            return prefix, d1, d2

    m = _TAIL_PERIOD.search(s)
    if m:
        rng = parse_period(m.group("period"), today=today)
        if rng:
            prefix = s[:m.start()].strip(" ,;:-")
            return prefix, rng[0], rng[1]

    return s, None, None


def _clean_filter_value(s):
    s = re.sub(r"^(?:named|called|is|equals?|=)\s+", "", (s or "").strip(), flags=re.I)
    s = re.sub(r"\s+(?:for|from|in|during|of)$", "", s, flags=re.I)
    return " ".join(s.strip(" \"'.,;:").split())


def parse(text, today=None):
    """Return parsed dict for a receipt list/totals screen intent, or None."""
    today = today or datetime.date.today()
    t = _fold(text).strip()
    if not t:
        return None

    if _OPEN_SCREEN.match(t):
        return {
            "mode": "",
            "date_from": None,
            "date_to": None,
            "category": "",
            "merchant": "",
        }

    m = _BY_MODE.match(t)
    if m:
        raw_mode = m.group("mode").lower()
        rest = (m.group("rest") or "").strip()
        if raw_mode.startswith("date"):
            prefix, d1, d2 = _split_trailing_when(rest, today)
            if rest and not d1 and not d2:
                single = parse_single_date(rest, today=today)
                if single:
                    d1 = d2 = single
                else:
                    return None
            elif prefix:
                return None
            return {
                "mode": "date",
                "date_from": d1,
                "date_to": d2,
                "category": "",
                "merchant": "",
            }

        if raw_mode.startswith("categor"):
            prefix, d1, d2 = _split_trailing_when(rest, today)
            cat = _clean_filter_value(prefix)
            return {
                "mode": "category",
                "date_from": d1,
                "date_to": d2,
                "category": cat,
                "merchant": "",
            }

        if raw_mode.startswith(("merchant", "vendor")):
            prefix, d1, d2 = _split_trailing_when(rest, today)
            merch = _clean_filter_value(prefix)
            return {
                "mode": "merchant",
                "date_from": d1,
                "date_to": d2,
                "category": "",
                "merchant": merch,
            }

    m = _EXPLICIT_RANGE.match(t)
    if m:
        prefix, d1, d2 = _split_trailing_when(m.group("when"), today)
        if not prefix and d1 and d2:
            return {
                "mode": "date",
                "date_from": d1,
                "date_to": d2,
                "category": "",
                "merchant": "",
            }

    return None


def build_url(parsed, return_to="albert"):
    """Build /receipts/list?... URL with prefilled parameters."""
    params = []
    mode = (parsed.get("mode") or "").strip().lower()
    d1 = parsed.get("date_from")
    d2 = parsed.get("date_to")
    cat = (parsed.get("category") or "").strip()
    merch = (parsed.get("merchant") or "").strip()

    if mode:
        params.append(("mode", mode))
    if mode == "category" and cat:
        params.append(("category", cat))
    if mode == "merchant" and merch:
        params.append(("merchant", merch))
    if d1:
        params.append(("from", d1.isoformat() if hasattr(d1, "isoformat") else str(d1)))
    if d2:
        params.append(("to", d2.isoformat() if hasattr(d2, "isoformat") else str(d2)))
    if return_to:
        params.append(("return_to", return_to))
    qs = urlencode(params)
    return "/receipts/list" + (f"?{qs}" if qs else "")


def spoken_line(parsed):
    """Short spoken/display confirmation line when opening the screen."""
    mode = parsed.get("mode") or ""
    d1 = parsed.get("date_from")
    d2 = parsed.get("date_to")
    cat = parsed.get("category") or ""
    merch = parsed.get("merchant") or ""
    span = ""
    if d1 and d2:
        span = f" from {d1.isoformat()} to {d2.isoformat()}"
    elif d1:
        span = f" from {d1.isoformat()}"
    elif d2:
        span = f" through {d2.isoformat()}"

    if mode == "category" and cat:
        return f"Opening receipts for category {cat}{span}."
    if mode == "merchant" and merch:
        return f"Opening receipts for {merch}{span}."
    if mode == "date" and span:
        return f"Opening receipts{span}."
    return "Opening List Receipts and Totals."
