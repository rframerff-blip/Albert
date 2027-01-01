#!/usr/bin/env python3
"""expense_report.py -- Albert command: "List / Compute / Give all my expenses [for <month>]".

Totals-only lines for both receipts and paid purchases:
  Receipts:  Merchant | Date | Total Currency
  Purchases: Order # | Vendor | Date Paid | Amount Sent Currency
then a subtotal per section and grand totals per currency (never mixed).

With a month (same phrasings as receipt_month / purchase_month) only that
month; with no month, all time. Month views leave out undated receipts and
paid orders with no Date Paid, and say how many. All time lists undated
receipts at the end of the Receipts section.
Read-only, on the database named by HIPPO_DB (guest), else albert.
"""
import calendar
import datetime
import os
import re

import receipt_month as rm
import purchase_month as pm
import albert_settings

DB_NAME = albert_settings.hippo_db()
TZ = pm.TZ

_VERB = (r"(?:list|lists|list's|listed|least|liszt|lest|lyst|compute|calculate|total|"
         r"show|give|read|tell|get)(?:\s+(?:me|out|up))*")
_CMD = re.compile(
    rm._PRE + r"(?:" + _VERB + r"\s+)?(?:all\s+(?:of\s+)?)?" + rm._OWNER
    + r"(?:all\s+(?:of\s+)?(?:my\s+)?)?(?:expenses?|expences?)"
    + r"(?:\s+(?:for|from|in|during|of)\s+" + rm._WHEN + r")?"
    + r"(?:\s*[,;]?\s*(?:totals?\s+only|only\s+(?:the\s+)?totals?))?"
    + rm._POST, re.I)


def parse(text, today=None):
    """{'year','month','label'}; month None means all time. None: not this command."""
    today = today or datetime.date.today()
    t = rm._fold(text).strip()
    m = _CMD.match(t)
    if not m:
        return None
    when = (m.group("when") or "").lower().strip()
    if not when:
        return {"year": None, "month": None, "label": "all time"}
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
    return {"year": year, "month": month, "label": f"{calendar.month_name[month]} {year}"}


def fetch(year=None, month=None, db=None):
    """(receipts, undated_receipts_excluded, purchases, undated_paid_excluded)."""
    import psycopg
    from psycopg.rows import dict_row
    all_time = month is None
    with psycopg.connect(dbname=db or DB_NAME, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            if all_time:
                cur.execute("SELECT id, merchant_name, transaction_date, total_amount, currency "
                            "FROM receipts ORDER BY transaction_date NULLS LAST, id")
                receipts, r_undated = cur.fetchall(), 0
                cur.execute(
                    "SELECT o.order_id, v.name AS vendor_name, o.paid_amount, o.paid_currency, "
                    "(o.paid_at AT TIME ZONE %s)::date AS paid_date "
                    "FROM purchase_orders o LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id "
                    "WHERE o.paid_at IS NOT NULL ORDER BY paid_date, o.order_id", (TZ,))
                purchases, p_undated = cur.fetchall(), 0
            else:
                start, end = rm.month_bounds(year, month)
                cur.execute("SELECT id, merchant_name, transaction_date, total_amount, currency "
                            "FROM receipts WHERE transaction_date >= %s AND transaction_date < %s "
                            "ORDER BY transaction_date, id", (start, end))
                receipts = cur.fetchall()
                cur.execute("SELECT count(*) AS n FROM receipts WHERE transaction_date IS NULL")
                r_undated = cur.fetchone()["n"]
                cur.execute(
                    "SELECT o.order_id, v.name AS vendor_name, o.paid_amount, o.paid_currency, "
                    "(o.paid_at AT TIME ZONE %s)::date AS paid_date "
                    "FROM purchase_orders o LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id "
                    "WHERE o.paid_at IS NOT NULL "
                    "AND (o.paid_at AT TIME ZONE %s)::date >= %s AND (o.paid_at AT TIME ZONE %s)::date < %s "
                    "ORDER BY paid_date, o.order_id", (TZ, TZ, start, TZ, end))
                purchases = cur.fetchall()
                cur.execute("SELECT count(*) AS n FROM purchase_orders WHERE status = 'paid' AND paid_at IS NULL")
                p_undated = cur.fetchone()["n"]
    return receipts, r_undated, purchases, p_undated


def _add(tots, amount, cur):
    a = rm._amt(amount)
    if a is None:
        return
    c = (cur or "").strip().upper() or "?"
    tots[c] = tots.get(c, a * 0) + a


def _phrase(tots, speech=False):
    if not tots:
        return "none"
    if speech:
        return rm._join(rm._money_speech(v, c) for c, v in sorted(tots.items()))
    return rm._join(f"{v:,.2f} {c}" for c, v in sorted(tots.items()))


def _excluded_notes(r_undated, p_undated):
    notes = []
    if r_undated:
        notes.append(f"{r_undated} receipt{'s' if r_undated != 1 else ''} with no date")
    if p_undated:
        notes.append(f"{p_undated} paid order{'s' if p_undated != 1 else ''} with no Date Paid")
    return notes


def build_reply(receipts, purchases, label, r_undated=0, p_undated=0):
    all_time = label == "all time"
    scope = "all time" if all_time else label
    if not receipts and not purchases:
        s = "No expenses recorded yet." if all_time else f"No expenses for {label}."
        notes = _excluded_notes(r_undated, p_undated)
        if notes:
            s += " Not included: " + rm._join(notes) + "."
        return s, [s]

    lines = [f"Your expenses, {scope}:"]
    spoken = [f"Here are your expenses for {scope}."]
    grand = {}

    # Receipts
    r_tots = {}
    lines.append(f"Receipts ({len(receipts)}):")
    if receipts:
        spoken.append(f"Receipts, {len(receipts)}:")
        for i, r in enumerate(receipts, 1):
            merchant = (r.get("merchant_name") or "(no merchant)").strip()
            d = r.get("transaction_date")
            amt = rm._amt(r.get("total_amount"))
            cur = (r.get("currency") or "").strip().upper()
            lines.append(f"{i}. {merchant} | {d.isoformat() if d else 'no date'} | "
                         + (f"{amt:,.2f}" if amt is not None else "no total") + f" {cur}".rstrip())
            spoken.append(f"{merchant}, {rm._date_speech(d) if d else 'no date'}, "
                          + (rm._money_speech(amt, cur) if amt is not None else "no total"))
            _add(r_tots, amt, cur)
            _add(grand, amt, cur)
        lines.append(f"Receipts subtotal: {_phrase(r_tots)}")
        spoken.append(f"Receipts subtotal, {_phrase(r_tots, True)}.")
    else:
        lines.append("(none)")
        spoken.append("No receipts.")

    # Purchases
    p_tots = {}
    lines.append(f"Purchases ({len(purchases)}):")
    if purchases:
        spoken.append(f"Purchases, {len(purchases)}:")
        for r in purchases:
            vendor = (r.get("vendor_name") or "").strip() or "no vendor recorded"
            d = r.get("paid_date")
            amt = rm._amt(r.get("paid_amount"))
            cur = (r.get("paid_currency") or "").strip().upper()
            lines.append(f"Order #{r.get('order_id')} | {vendor} | {d.isoformat() if d else 'no date'} | "
                         + (f"{amt:,.2f}" if amt is not None else "no amount") + f" {cur}".rstrip())
            spoken.append(f"Order {r.get('order_id')}, {pm.vendor_speech(vendor)}, "
                          f"paid {rm._date_speech(d) if d else 'no date'}, "
                          + (rm._money_speech(amt, cur) if amt is not None else "no amount"))
            _add(p_tots, amt, cur)
            _add(grand, amt, cur)
        lines.append(f"Purchases subtotal: {_phrase(p_tots)}")
        spoken.append(f"Purchases subtotal, {_phrase(p_tots, True)}.")
    else:
        lines.append("(none)")
        spoken.append("No paid purchases.")

    lines.append(f"Grand total: {_phrase(grand)}")
    spoken.append(f"The grand total is {_phrase(grand, True)}.")
    notes = _excluded_notes(r_undated, p_undated)
    if notes:
        lines.append("Not included: " + rm._join(notes) + ".")
        spoken.append("Not included: " + rm._join(notes) + ".")
    speech = " ".join(x if x.endswith((".", ":")) else x + "." for x in spoken)
    return "\n".join(lines), [speech]


def answer(text, today=None, db=None):
    p = parse(text, today=today)
    if not p:
        return None
    receipts, r_undated, purchases, p_undated = fetch(p["year"], p["month"], db=db)
    display, speech = build_reply(receipts, purchases, p["label"], r_undated, p_undated)
    return display, speech, p

