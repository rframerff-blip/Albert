#!/usr/bin/env python3
"""receipt_month.py -- Albert command: "List my receipts for <Month Year>".

  "List my receipts for December 2026"  -> every receipt dated in that month,
      each with Merchant, Total, Currency and Category, then the total.
  "... totals only"                    -> Merchant, Date, Total and Currency
      per receipt, then the total.
  "this month" / "current month" / "last month" / a bare month name (current
      year) work too, as do "show / give me / read me / tell me ... receipts".

Mixed currencies are never added together: one total per currency.
Read-only: one SELECT on receipts, as the app's own DB user, on the database
named by HIPPO_DB (the guest instance sets it), else albert.
"""
import calendar
import datetime
import decimal
import os
import re
import albert_settings

DB_NAME = albert_settings.hippo_db()

MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH_RX = "|".join(sorted(MONTHS, key=len, reverse=True))

_PRE = (r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
        r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?")
_VERB = (r"(?:(?:list|lists|list's|listed|least|liszt|lest|lyst|show|give|read|tell|"
         r"pull\s+up|get)(?:\s+(?:me|out|up))*)")
_OWNER = r"(?:(?:all\s+(?:of\s+)?)?(?:my|mine|by|buy|bye|mai|the|all\s+the|our)\s+)?"
# Voice mishearings of "receipt(s)".
_RECEIPTS = r"(?:receipts?|reciepts?|receites?|recietes?|receipes?\s+slips?)"
_WHEN = (r"(?P<when>(?:(?:the\s+)?(?:current|this)\s+month)|(?:(?:the\s+)?last\s+month)|"
         r"(?:(?:the\s+)?(?:previous|past)\s+month)|"
         r"(?:(?:the\s+)?month\s+of\s+)?(?:" + _MONTH_RX + r")\.?(?:\s+(?:of\s+)?\d{4})?)")
_TOTALS = r"(?:\s*[,;]?\s*(?:totals?\s+only|only\s+(?:the\s+)?totals?|just\s+(?:the\s+)?totals?))?"
_POST = r"(?:[\s,]+(?:please|sir|for\s+me))*[\s.!?]*$"

_CMD = re.compile(
    _PRE + r"(?:" + _VERB + r"\s+)?" + _OWNER + _RECEIPTS
    + r"\s+(?:for|from|in|during|of)\s+" + _WHEN + _TOTALS + _POST, re.I)
_TOTALS_ONLY = re.compile(r"\btotals?\s+only\b|\bonly\s+(?:the\s+)?totals?\b|\bjust\s+(?:the\s+)?totals?\b", re.I)


def _fold(text):
    try:
        import speech_normalize
        return speech_normalize.fold_command_punct(text or "")
    except Exception:                                   # noqa: BLE001
        return text or ""


def parse(text, today=None):
    """{'year', 'month', 'totals_only', 'label'} for a receipts-by-month command, else None."""
    today = today or datetime.date.today()
    t = _fold(text).strip()
    m = _CMD.match(t)
    if not m:
        return None
    when = m.group("when").lower().strip()
    if "month" in when and not re.search(_MONTH_RX, when):
        if "last" in when or "previous" in when or "past" in when:
            first = today.replace(day=1)
            prev = first - datetime.timedelta(days=1)
            year, month = prev.year, prev.month
        else:
            year, month = today.year, today.month
    else:
        mm = re.search(r"(" + _MONTH_RX + r")\.?(?:\s+(?:of\s+)?(\d{4}))?", when)
        month = MONTHS[mm.group(1)]
        year = int(mm.group(2)) if mm.group(2) else today.year
    return {"year": year, "month": month, "totals_only": bool(_TOTALS_ONLY.search(t)),
            "label": f"{calendar.month_name[month]} {year}"}


def month_bounds(year, month):
    start = datetime.date(year, month, 1)
    end = datetime.date(year + (month == 12), month % 12 + 1, 1)
    return start, end


def fetch(year, month, db=None):
    import psycopg
    from psycopg.rows import dict_row
    start, end = month_bounds(year, month)
    with psycopg.connect(dbname=db or DB_NAME, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, merchant_name, transaction_date, total_amount, currency, category "
                "FROM receipts WHERE transaction_date >= %s AND transaction_date < %s "
                "ORDER BY transaction_date, id", (start, end))
            return cur.fetchall()


def _amt(v):
    if v is None:
        return None
    return decimal.Decimal(v).quantize(decimal.Decimal("0.01"))


def totals_by_currency(rows):
    out = {}
    for r in rows:
        a = _amt(r.get("total_amount"))
        if a is None:
            continue
        c = (r.get("currency") or "").strip().upper() or "?"
        out[c] = out.get(c, decimal.Decimal("0.00")) + a
    return out


_SPOKEN_CUR = {
    "PHP": ("peso", "pesos"), "USD": ("dollar", "dollars"), "EUR": ("euro", "euros"),
    "GBP": ("pound", "pounds"), "INR": ("rupee", "rupees"), "JPY": ("yen", "yen"),
    "AUD": ("Australian dollar", "Australian dollars"),
    "CAD": ("Canadian dollar", "Canadian dollars"),
}


def _money_speech(amount, cur):
    a = _amt(amount) or decimal.Decimal("0.00")
    whole = int(a)
    cents = int((a - whole) * 100)
    names = _SPOKEN_CUR.get(cur)
    unit = (names[0] if a == 1 else names[1]) if names else cur
    s = f"{whole:,} {unit}"
    if cents:
        s += f" and {cents} centavo{'s' if cents != 1 else ''}" if cur == "PHP" \
            else f" and {cents} cent{'s' if cents != 1 else ''}"
    return s


def _date_speech(d):
    if not d:
        return "no date"
    return f"{calendar.month_name[d.month]} {d.day}"


def _join(parts):
    parts = list(parts)
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _total_phrase(rows, speech=False):
    tots = totals_by_currency(rows)
    if not tots:
        return "no totals"
    if speech:
        return _join(f"{_money_speech(v, c)}" for c, v in sorted(tots.items()))
    return _join(f"{v:,.2f} {c}" for c, v in sorted(tots.items()))


def build_reply(rows, label, totals_only=False):
    """(display_text, speech) for the receipts of one month."""
    n = len(rows)
    if not n:
        s = f"No receipts for {label}."
        return s, [s]
    noun = "receipt" if n == 1 else "receipts"
    head = f"Your {noun} for {label}" + (" (totals only)" if totals_only else "") + f" ({n}):"
    lines = []
    spoken = []
    for i, r in enumerate(rows, 1):
        merchant = (r.get("merchant_name") or "(no merchant)").strip()
        amt = _amt(r.get("total_amount"))
        cur = (r.get("currency") or "").strip().upper()
        amt_s = f"{amt:,.2f}" if amt is not None else "no total"
        d = r.get("transaction_date")
        if totals_only:
            lines.append(f"{i}. {merchant} | {d.isoformat() if d else 'no date'} | {amt_s} {cur}".rstrip())
            spoken.append(f"{merchant}, {_date_speech(d)}, "
                          + (_money_speech(amt, cur) if amt is not None else "no total"))
        else:
            cat = (r.get("category") or "").strip() or "no category"
            lines.append(f"{i}. {merchant} | {amt_s} {cur} | {cat}".rstrip())
            spoken.append(f"{merchant}, " + (_money_speech(amt, cur) if amt is not None else "no total")
                          + (f", {cat}" if cat != "no category" else ", no category"))
    missing = sum(1 for r in rows if r.get("total_amount") is None)
    display = head + "\n" + "\n".join(lines) + f"\nTotal: {_total_phrase(rows)}"
    if missing:
        display += f" ({missing} with no total not counted)"
    speech = (f"You have {n} {noun} for {label}. " + ". ".join(spoken)
              + f". The total is {_total_phrase(rows, speech=True)}.")
    if missing:
        speech += f" {missing} with no total {'is' if missing == 1 else 'are'} not counted."
    return display, [speech]


def answer(text, today=None, db=None):
    """(display, speech, parsed) or None if text isn't this command."""
    p = parse(text, today=today)
    if not p:
        return None
    rows = fetch(p["year"], p["month"], db=db)
    display, speech = build_reply(rows, p["label"], p["totals_only"])
    return display, speech, p

