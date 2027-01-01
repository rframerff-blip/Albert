#!/usr/bin/env python3
"""purchase_month.py -- Albert command: "List my paid/closed purchases for <Month Year>".

Closed/paid purchases are orders marked Paid in Tracking on the Order screen,
i.e. purchase_orders.paid_at is set (the Paid checkbox stores the "Paid on"
date there). Filtered by Date Paid (paid_at, Manila calendar day) in the month.

  full:        Order #, product, Vendor, Amount Sent, Currency, Date Paid
  totals only: Order #, Vendor (Selected vendor Name), Date Paid, Amount Sent, Currency
then one total per currency (never mixed). An order whose status is 'paid'
but has no paid_at can't be placed in a month: left out, and counted.

Same month phrasings as receipt_month ("December 2026", "December", "this
month", "current month", "last month", "the month of ...").
Read-only SELECT on the database named by HIPPO_DB (guest), else albert.
"""
import calendar
import datetime
import os
import re
from zoneinfo import ZoneInfo

import receipt_month as rm
import albert_settings

DB_NAME = albert_settings.hippo_db()
TZ = "Asia/Manila"

_PRE = rm._PRE
_VERB = (r"(?:(?:list|lists|list's|listed|least|liszt|lest|lyst|show|give|read|tell|"
         r"pull\s+up|get)(?:\s+(?:me|out|up))*)")
_OWNER = rm._OWNER
_PAID = r"(?:paid|payed|closed|close)"
_NOUN = r"(?:purchases?|orders?|purcheses?)"
_WHEN = rm._WHEN
_TOTALS = rm._TOTALS
_POST = rm._POST

_CMD = re.compile(
    _PRE + r"(?:" + _VERB + r"\s+)?" + _OWNER + r"(?:all\s+(?:of\s+)?)?"
    + _PAID + r"\s+" + _NOUN
    + r"(?:\s+(?:for|from|in|during|of)\s+" + _WHEN + r")?" + _TOTALS + _POST, re.I)


def parse(text, today=None):
    """{'year','month','totals_only','label'} for the command, else None.

    With no month ("list my paid purchases"), returns the dict with month None
    only if ... no: without a month it is not ours (None), so the existing
    "list my orders / purchases" answers stay as they are.
    """
    today = today or datetime.date.today()
    t = rm._fold(text).strip()
    m = _CMD.match(t)
    if not m or not m.group("when"):
        return None
    when = m.group("when").lower().strip()
    if "month" in when and not re.search(rm._MONTH_RX, when):
        if "last" in when or "previous" in when or "past" in when:
            prev = today.replace(day=1) - datetime.timedelta(days=1)
            year, month = prev.year, prev.month
        else:
            year, month = today.year, today.month
    else:
        mm = re.search(r"(" + rm._MONTH_RX + r")\.?(?:\s+(?:of\s+)?(\d{4}))?", when)
        month = rm.MONTHS[mm.group(1)]
        year = int(mm.group(2)) if mm.group(2) else today.year
    return {"year": year, "month": month, "totals_only": bool(rm._TOTALS_ONLY.search(t)),
            "label": f"{calendar.month_name[month]} {year}"}


def fetch(year, month, db=None):
    """(rows paid in the month, count of status 'paid' orders with no paid_at)."""
    import psycopg
    from psycopg.rows import dict_row
    start, end = rm.month_bounds(year, month)
    with psycopg.connect(dbname=db or DB_NAME, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(
                "SELECT o.order_id, o.item_name, o.strength_size, o.form, o.quantity, "
                "v.name AS vendor_name, o.paid_amount, o.paid_currency, o.status, "
                "(o.paid_at AT TIME ZONE %s)::date AS paid_date "
                "FROM purchase_orders o LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id "
                "WHERE o.paid_at IS NOT NULL "
                "AND (o.paid_at AT TIME ZONE %s)::date >= %s "
                "AND (o.paid_at AT TIME ZONE %s)::date < %s "
                "ORDER BY paid_date, o.order_id", (TZ, TZ, start, TZ, end))
            rows = cur.fetchall()
            cur.execute("SELECT count(*) AS n FROM purchase_orders "
                        "WHERE status = 'paid' AND paid_at IS NULL")
            undated = cur.fetchone()["n"]
    return rows, undated


def product(r):
    """Compact product text: name, strength/size and quantity when not already in the name."""
    name = " ".join((r.get("item_name") or "").split()) or "(no product)"
    low = name.lower()
    parts = [name]
    st = " ".join((r.get("strength_size") or "").split())
    if st and st.lower() not in low:
        parts.append(st)
    qty = " ".join((r.get("quantity") or "").split())
    if qty and qty.lower() not in low and qty.lower() not in st.lower():
        parts.append(qty if re.search(r"[a-z]", qty.lower()) else f"qty {qty}")
    return ", ".join(parts)


def vendor_speech(vendor):
    return vendor if vendor == "no vendor recorded" else f"from {vendor}"


def _cur(r):
    return (r.get("paid_currency") or "").strip().upper() or "?"


def totals_by_currency(rows):
    out = {}
    for r in rows:
        a = rm._amt(r.get("paid_amount"))
        if a is None:
            continue
        out[_cur(r)] = out.get(_cur(r), a * 0) + a
    return out


def _total_phrase(rows, speech=False):
    tots = totals_by_currency(rows)
    if not tots:
        return "no amounts"
    if speech:
        return rm._join(rm._money_speech(v, c) for c, v in sorted(tots.items()))
    return rm._join(f"{v:,.2f} {c}" for c, v in sorted(tots.items()))


def _undated_note(n):
    if not n:
        return ""
    return (f" ({n} paid order{'s' if n != 1 else ''} with no Date Paid not included)")


def build_reply(rows, label, totals_only=False, undated=0):
    n = len(rows)
    if not n:
        s = f"No paid purchases for {label}."
        if undated:
            s += _undated_note(undated).replace("(", ": ", 1).rstrip(")") + "."
        return s, [s]
    noun = "paid purchase" if n == 1 else "paid purchases"
    head = f"Your {noun} for {label}" + (" (totals only)" if totals_only else "") + f" ({n}):"
    lines, spoken = [], []
    for r in rows:
        oid = r.get("order_id")
        amt = rm._amt(r.get("paid_amount"))
        cur = _cur(r) if r.get("paid_currency") else ""
        amt_s = f"{amt:,.2f}" if amt is not None else "no amount"
        d = r.get("paid_date")
        d_s = d.isoformat() if d else "no date"
        amt_speech = rm._money_speech(amt, cur or "?") if amt is not None else "no amount"
        if totals_only:
            vendor = (r.get("vendor_name") or "").strip() or "no vendor recorded"
            lines.append(f"Order #{oid} | {vendor} | {d_s} | {amt_s} {cur}".rstrip())
            spoken.append(f"Order {oid}, {vendor_speech(vendor)}, paid {rm._date_speech(d)}, {amt_speech}")
        else:
            vendor = (r.get("vendor_name") or "").strip() or "no vendor recorded"
            lines.append(f"Order #{oid} | {product(r)} | {vendor} | {amt_s} {cur} | paid {d_s}".replace("  ", " "))
            spoken.append(f"Order {oid}, {product(r)}, {vendor_speech(vendor)}, {amt_speech}, paid {rm._date_speech(d)}")
    missing = sum(1 for r in rows if r.get("paid_amount") is None)
    display = head + "\n" + "\n".join(lines) + f"\nTotal paid: {_total_phrase(rows)}"
    if missing:
        display += f" ({missing} with no amount not counted)"
    display += _undated_note(undated)
    speech = (f"You have {n} {noun} for {label}. " + ". ".join(spoken)
              + f". The total paid is {_total_phrase(rows, speech=True)}.")
    if missing:
        speech += f" {missing} with no amount {'is' if missing == 1 else 'are'} not counted."
    if undated:
        speech += (f" {undated} paid order{'s' if undated != 1 else ''} "
                   f"{'has' if undated == 1 else 'have'} no Date Paid and "
                   f"{'is' if undated == 1 else 'are'} not included.")
    return display, [speech]


def answer(text, today=None, db=None):
    p = parse(text, today=today)
    if not p:
        return None
    rows, undated = fetch(p["year"], p["month"], db=db)
    display, speech = build_reply(rows, p["label"], p["totals_only"], undated)
    return display, speech, p

