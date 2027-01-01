#!/usr/bin/env python3
"""purchasing_store.py -- vendors, quotes, payment methods, receipts, messages,
marketplace replies and the order status model for Purchasing
(purchasing_quotes_spec.md).

No Flask, no LLM. Every function takes a psycopg cursor (dict_row) and leaves the
commit to the caller. Tables: migrate_add_purchasing_quotes.sql,
migrate_add_marketplace_replies.sql.

Status (purchase_orders.status), forward order:
    saved -> sent -> quotes_in -> vendor_selected -> awaiting_payment_info
          -> confirmed -> paid -> received -> complete | problem;  any -> cancelled
advance() only moves forward and never out of cancelled; set_status() is the
Tracking dropdown and goes anywhere.
"""
import datetime
import re
from decimal import Decimal, InvalidOperation

STATUSES = ("saved", "send_failed", "sent", "quotes_in", "vendor_selected", "awaiting_payment_info",
            "confirmed", "paid", "received", "complete", "problem", "cancelled")
STATUS_LABEL = {
    "saved": "saved", "send_failed": "send failed", "sent": "sent",
    "quotes_in": "quotes in", "vendor_selected": "vendor selected",
    "awaiting_payment_info": "awaiting payment info", "confirmed": "confirmed", "paid": "paid",
    "received": "received", "complete": "complete", "problem": "problem", "cancelled": "cancelled",
}
_RANK = {s: i for i, s in enumerate(STATUSES)}
_RANK["problem"] = _RANK["complete"]               # both end a receiving; neither outranks the other
# A status set from the dropdown stamps its date if it has none yet.
STATUS_STAMP = {"sent": "sent_at", "confirmed": "confirmed_at", "paid": "paid_at",
                "received": "received_at", "complete": "received_at", "problem": "received_at",
                "cancelled": "cancelled_at"}

VENDOR_TYPES = ("online", "pharmacy", "street", "market", "shop", "other")
VENDOR_SOURCES = ("indiamart", "grok", "manual", "internet", "other")
VENDOR_FIELDS = ("name", "vendor_type", "source", "source_url", "phone", "phone_alt", "email",
                 "address_line1", "address_line2", "barangay", "city", "province", "postal_code",
                 "country", "landmark", "contact_person", "hours", "notes",
                 "processing_instructions", "reliability", "reliability_grade", "category_id")
RELIABILITY_GRADES = ("A", "B", "C", "D", "F")
QUOTE_STATUSES = ("contacted", "quoted", "declined", "selected", "rejected")
QUOTE_NUM = ("price", "price_php", "shipping_cost")
QUOTE_INT = ("moq", "qty_offered", "lead_time_days")
QUOTE_TEXT = ("currency", "unit", "shipping_method", "notes")
QUOTE_FIELDS = QUOTE_NUM + QUOTE_INT + QUOTE_TEXT
CURRENCIES = ("PHP", "INR", "USD")
PM_METHODS = ("bank", "gcash", "maya", "paypal", "wise", "remitly", "cash", "other")
PM_FIELDS = ("method", "account_name", "account_no", "bank_name", "branch", "swift", "ifsc")
PAID_METHODS = ("remitly", "gcash", "maya", "wise", "paypal", "bank", "cash", "other")
CONDITIONS = ("good", "damaged", "partial", "wrong_item")
PROBLEMS = ("customs", "short", "damaged", "wrong_item", "never_arrived", "other")
CHANNELS = ("whatsapp", "email", "indiamart")
def default_delivery():
    import albert_settings
    return albert_settings.delivery_address()


DEFAULT_DELIVERY = ""

# Marketplace replies (IndiaMart / WhatsApp / email) before they land on Vendors.
REPLY_STATUSES = ("new", "reviewed", "promoted", "dismissed")
REPLY_CHANNELS = ("indiamart", "whatsapp", "email", "sms", "phone", "slack", "other")   # sms/phone/slack 2026-11-24
REPLY_MARKETPLACES = ("indiamart",)
REPLY_VENDOR_FIELDS = ("vendor_name", "phone", "phone_alt", "email", "source_url",
                       "city", "country", "contact_person", "address_line1", "notes",
                       "whatsapp", "price_text", "quantity_text")          # last three: migrate_add_reply_capture.sql
REPLY_META_FIELDS = ("order_id", "marketplace", "channel", "subject", "status", "needs_review",
                      "entry_source", "entry_source_detail")  # last two: migrate_add_reply_not_listed.sql
REPLY_FIELDS = REPLY_VENDOR_FIELDS + REPLY_META_FIELDS


# ------------------------------------------------------------------ small parsers
def normalize_phone(raw):
    """A phone number as E.164 ('+639171234567'), or None when it can't be one.
    '+'/'00' prefixes are kept; Philippine 09xx mobiles become +63; bare 63.../91...
    with a full length get their '+'. Anything shorter than 10 digits is not a phone."""
    s = (raw or "").strip()
    if not s:
        return None
    plus = s.startswith("+") or s.startswith("00")
    digits = re.sub(r"\D", "", s)
    if s.startswith("00"):
        digits = digits[2:]
    if plus:
        return "+" + digits if 8 <= len(digits) <= 15 else None
    if len(digits) == 11 and digits.startswith("09"):
        return "+63" + digits[1:]                                  # PH mobile 0917...
    if len(digits) == 12 and digits[:2] in ("63", "91"):
        return "+" + digits                                        # 63917..., 91987...
    if len(digits) == 10 and digits[0] in "6789":
        return "+91" + digits                                      # Indian mobile, no prefix
    return "+" + digits if 11 <= len(digits) <= 15 else None


def to_decimal(v):
    """'₹6,775/kg' -> Decimal('6775'); None for anything without a number."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v))
    if not m:
        return None
    try:
        return Decimal(m.group(0).replace(",", "")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def to_int(v):
    d = to_decimal(v)
    return int(d) if d is not None else None


def to_currency(v):
    """'₹' / 'rs' / 'inr' -> 'INR'; '₱' / 'php' / 'peso' -> 'PHP'; '$' / 'usd' -> 'USD'."""
    s = (str(v or "")).strip().lower()
    if not s:
        return None
    if "₹" in s or s in ("inr", "rs", "rs.", "rupee", "rupees"):
        return "INR"
    if "₱" in s or s in ("php", "peso", "pesos", "p"):
        return "PHP"
    if "$" in s or s in ("usd", "dollar", "dollars"):
        return "USD"
    return s.upper()[:6]


def _blank(v):
    v = (v if not isinstance(v, str) else v.strip())
    return None if v in ("", None) else v


def clean_quote(vals):
    """Typed or parsed quote fields -> column values (unknown keys dropped)."""
    out = {}
    for k in QUOTE_NUM:
        if k in vals:
            out[k] = to_decimal(vals[k])
    for k in QUOTE_INT:
        if k in vals:
            out[k] = to_int(vals[k])
    for k in QUOTE_TEXT:
        if k in vals:
            out[k] = _blank(vals[k])
    if "currency" in out:
        out["currency"] = to_currency(out["currency"])
    if out.get("currency") == "PHP" and out.get("price") is not None and out.get("price_php") is None:
        out["price_php"] = out["price"]
    return out


def parse_dt(v):
    """'2026-10-07T09:30' (datetime-local) or '2026-10-07' -> aware datetime; None if blank."""
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(v, fmt).astimezone()
        except ValueError:
            continue
    raise ValueError(f"not a date: {v}")


# ------------------------------------------------------------------ status
def _status_of(cur, order_id):
    cur.execute("SELECT status FROM purchase_orders WHERE order_id = %s", (order_id,))
    r = cur.fetchone()
    return r["status"] if r else None


def set_status(cur, order_id, status, stamp=False):
    """Set the status outright (the Tracking dropdown). stamp=True also fills that
    status's date if it is still empty. Returns rows changed."""
    if status not in STATUSES:
        raise ValueError(status)
    col = STATUS_STAMP.get(status) if stamp else None
    extra = f", {col} = coalesce({col}, now())" if col else ""        # column names from STATUS_STAMP only
    cur.execute("UPDATE purchase_orders SET status = %s, status_changed_at = CASE WHEN status = %s "
                f"THEN status_changed_at ELSE now() END{extra} WHERE order_id = %s",
                (status, status, order_id))
    return cur.rowcount


def advance(cur, order_id, status):
    """Move forward to `status` if the order is behind it. Never leaves cancelled."""
    cur_status = _status_of(cur, order_id)
    if cur_status is None or cur_status == "cancelled":
        return False
    if _RANK[status] > _RANK[cur_status]:
        set_status(cur, order_id, status)
        return True
    return False


def derive_status(cur, order_id):
    """What the facts on record say the status is (for Undo cancel / Clear paid)."""
    cur.execute("SELECT * FROM purchase_orders WHERE order_id = %s", (order_id,))
    o = cur.fetchone()
    if not o:
        return None
    cur.execute("SELECT is_complete FROM purchase_receipts WHERE order_id = %s "
                "ORDER BY created_at DESC, receipt_id DESC LIMIT 1", (order_id,))
    rec = cur.fetchone()
    if rec:
        return "complete" if rec["is_complete"] else "problem"
    if o.get("received_at"):
        return "complete"
    if o.get("paid_at"):
        return "paid"
    if o.get("confirmed_at"):
        return "confirmed"
    if o.get("selected_vendor_id"):
        cur.execute("SELECT 1 FROM purchase_messages WHERE order_id = %s AND vendor_id = %s "
                    "AND direction = 'out' AND channel = 'whatsapp' LIMIT 1",
                    (order_id, o["selected_vendor_id"]))
        return "awaiting_payment_info" if cur.fetchone() else "vendor_selected"
    cur.execute("SELECT 1 FROM purchase_quotes WHERE order_id = %s AND status <> 'contacted' LIMIT 1",
                (order_id,))
    if cur.fetchone() or o.get("replied_at"):
        return "quotes_in"
    if o.get("sent_at"):
        return "sent"
    return "send_failed" if o.get("send_error") else "saved"


# ------------------------------------------------------------------ vendors
def get_vendor(cur, vendor_id):
    cur.execute("SELECT * FROM vendors WHERE vendor_id = %s", (vendor_id,))
    return cur.fetchone()


def vendor_choices(cur):
    cur.execute("SELECT vendor_id, name, vendor_type, phone, city FROM vendors "
                "WHERE active ORDER BY lower(name)")
    return cur.fetchall()


def list_vendor_picker(cur):
    """Active vendors for a type-to-search picker, with contact fields for prefill."""
    cur.execute("""SELECT vendor_id, name, phone, email, contact_person,
                          (SELECT c.value FROM vendor_contacts c
                            WHERE c.vendor_id = vendors.vendor_id AND c.channel = 'whatsapp'
                            ORDER BY c.is_primary DESC, c.contact_id LIMIT 1) AS whatsapp
                     FROM vendors
                    WHERE active
                    ORDER BY lower(name)""")
    out = []
    for r in cur.fetchall():
        phone = (r.get("phone") or "").strip()
        wa = (r.get("whatsapp") or "").strip() or phone
        out.append({
            "vendor_id": r["vendor_id"],
            "name": r["name"],
            "phone": phone,
            "whatsapp": wa,
            "email": (r.get("email") or "").strip(),
            "contact_person": (r.get("contact_person") or "").strip(),
        })
    return out


def clean_vendor(form):
    vals = {k: _blank(form.get(k)) for k in VENDOR_FIELDS if k in form}
    if "phone" in vals and vals["phone"]:
        vals["phone"] = normalize_phone(vals["phone"]) or vals["phone"]
    if "phone_alt" in vals and vals["phone_alt"]:
        vals["phone_alt"] = normalize_phone(vals["phone_alt"]) or vals["phone_alt"]
    if "category_id" in vals:
        vals["category_id"] = to_int(vals["category_id"])
    if "reliability_grade" in vals:
        grade = vals["reliability_grade"]
        vals["reliability_grade"] = grade if grade in RELIABILITY_GRADES else None
    return vals


def _sync_phone(cur, vendor_id, phone):
    """Mirror the primary phone into vendor_contacts as the WhatsApp match key."""
    e164 = normalize_phone(phone)
    if not e164:
        return
    cur.execute("SELECT vendor_id FROM vendor_contacts WHERE channel = 'whatsapp' AND value = %s", (e164,))
    r = cur.fetchone()
    if r and r["vendor_id"] != vendor_id:
        return                                   # that number already belongs to another vendor
    if not r:
        cur.execute("INSERT INTO vendor_contacts (vendor_id, channel, value, is_primary) "
                    "VALUES (%s, 'whatsapp', %s, true)", (vendor_id, e164))


def save_vendor(cur, vals, vendor_id=None, first_seen_order_id=None):
    """Insert or update a vendor from clean_vendor() values. Returns vendor_id."""
    vals = {k: v for k, v in vals.items() if k in VENDOR_FIELDS or k == "active"}
    if vendor_id:
        if vals:
            cols = list(vals)
            cur.execute(f"UPDATE vendors SET {', '.join(c + ' = %s' for c in cols)} WHERE vendor_id = %s",
                        [vals[c] for c in cols] + [vendor_id])
    else:
        if not vals.get("name"):
            raise ValueError("A vendor needs a name.")
        vals["first_seen_order_id"] = first_seen_order_id
        cols = list(vals)
        cur.execute(f"INSERT INTO vendors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                    "RETURNING vendor_id", [vals[c] for c in cols])
        vendor_id = cur.fetchone()["vendor_id"]
    if vals.get("phone"):
        _sync_phone(cur, vendor_id, vals["phone"])
    return vendor_id


def find_vendor(cur, phone=None, name=None):
    """Phone first (E.164 in vendor_contacts, then vendors.phone); else an exact
    name match, case and spacing ignored. Returns the vendor row or None."""
    e164 = normalize_phone(phone)
    if e164:
        cur.execute("SELECT v.* FROM vendor_contacts c JOIN vendors v USING (vendor_id) "
                    "WHERE c.value = %s ORDER BY c.is_primary DESC LIMIT 1", (e164,))
        r = cur.fetchone()
        if r:
            return r
        cur.execute("SELECT * FROM vendors WHERE phone = %s OR phone_alt = %s LIMIT 1", (e164, e164))
        r = cur.fetchone()
        if r:
            return r
        return None                              # a number that matches nobody is a new vendor
    key = re.sub(r"\s+", " ", (name or "").strip().lower())
    if key:
        cur.execute("SELECT * FROM vendors WHERE regexp_replace(lower(trim(name)), '\\s+', ' ', 'g') = %s "
                    "ORDER BY vendor_id LIMIT 1", (key,))
        return cur.fetchone()
    return None


def match_or_create_vendor(cur, name, phone=None, order_id=None, **extra):
    """(vendor_id, created). An existing vendor gets a missing phone filled in."""
    v = find_vendor(cur, phone=phone, name=name)
    if v:
        if phone and not v.get("phone") and normalize_phone(phone):
            save_vendor(cur, {"phone": normalize_phone(phone)}, v["vendor_id"])
        return v["vendor_id"], False
    vals = {"name": (name or "").strip() or (normalize_phone(phone) or "Unknown vendor")}
    if phone:
        vals["phone"] = normalize_phone(phone) or phone
    vals.update({k: v for k, v in extra.items() if k in VENDOR_FIELDS and v})
    return save_vendor(cur, vals, first_seen_order_id=order_id), True


def contacts(cur, vendor_id):
    cur.execute("SELECT * FROM vendor_contacts WHERE vendor_id = %s ORDER BY is_primary DESC, contact_id",
                (vendor_id,))
    return cur.fetchall()


def add_contact(cur, vendor_id, channel, value, is_primary=False):
    value = (value or "").strip()
    if channel == "whatsapp":
        value = normalize_phone(value) or value
    if not value:
        raise ValueError("A contact needs a value.")
    cur.execute("INSERT INTO vendor_contacts (vendor_id, channel, value, is_primary) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (channel, value) DO NOTHING RETURNING contact_id",
                (vendor_id, channel, value, is_primary))
    r = cur.fetchone()
    if not r:
        raise ValueError(f"{value} is already on file for a vendor.")
    return r["contact_id"]


def delete_contact(cur, contact_id):
    cur.execute("DELETE FROM vendor_contacts WHERE contact_id = %s RETURNING vendor_id", (contact_id,))
    r = cur.fetchone()
    return r["vendor_id"] if r else None


# ------------------------------------------------------------------ quotes
def quotes_for(cur, order_id):
    cur.execute("""SELECT q.*, v.name AS vendor_name, v.phone AS vendor_phone, v.vendor_type
                     FROM purchase_quotes q JOIN vendors v USING (vendor_id)
                    WHERE q.order_id = %s
                    ORDER BY (q.status = 'selected') DESC, q.price_php NULLS LAST, q.quote_id""", (order_id,))
    return cur.fetchall()


def get_quote(cur, quote_id):
    cur.execute("SELECT q.*, v.name AS vendor_name FROM purchase_quotes q JOIN vendors v USING (vendor_id) "
                "WHERE q.quote_id = %s", (quote_id,))
    return cur.fetchone()


def quote_counts(cur):
    """{order_id: (quoted, total)} -- 'quotes in (2/3)' on the Recent orders list."""
    cur.execute("SELECT order_id, count(*) FILTER (WHERE status <> 'contacted') AS quoted, count(*) AS total "
                "FROM purchase_quotes GROUP BY order_id")
    return {r["order_id"]: (r["quoted"], r["total"]) for r in cur.fetchall()}


def add_quote(cur, order_id, vendor_id, vals=None, status="contacted", raw_text=None, parsed=None,
              needs_review=False):
    """One vendor on one order. A vendor already on the order keeps its row (fields
    it lacks are filled in). Returns (quote_id, created)."""
    import json
    vals = clean_quote(vals or {})
    if status not in QUOTE_STATUSES:
        raise ValueError(status)
    cur.execute("SELECT quote_id FROM purchase_quotes WHERE order_id = %s AND vendor_id = %s",
                (order_id, vendor_id))
    r = cur.fetchone()
    if r:
        fill = {k: v for k, v in vals.items() if v is not None}
        if fill:
            cur.execute(f"UPDATE purchase_quotes SET {', '.join(f'{c} = coalesce({c}, %s)' for c in fill)} "
                        "WHERE quote_id = %s", [*fill.values(), r["quote_id"]])
        return r["quote_id"], False
    cols = ["order_id", "vendor_id", "status", "raw_text", "parsed_json", "needs_review", *vals]
    args = [order_id, vendor_id, status, raw_text, json.dumps(parsed, default=str) if parsed is not None else None,
            needs_review, *vals.values()]
    if status == "quoted":
        cols.append("quoted_at")
        args.append(datetime.datetime.now().astimezone())
    cur.execute(f"INSERT INTO purchase_quotes ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                "RETURNING quote_id", args)
    qid = cur.fetchone()["quote_id"]
    if status == "quoted":
        advance(cur, order_id, "quotes_in")
    return qid, True


def save_quote(cur, quote_id, vals, status=None, confirm=False):
    """Edit a quote row. confirm=True clears needs_review. Moving to 'quoted' stamps
    quoted_at and moves the order to quotes_in. Returns the order_id."""
    vals = clean_quote(vals)
    sets, args = [f"{c} = %s" for c in vals], list(vals.values())
    if status:
        if status not in QUOTE_STATUSES:
            raise ValueError(status)
        sets.append("status = %s"); args.append(status)
        if status in ("quoted", "selected"):
            sets.append("quoted_at = coalesce(quoted_at, now())")
    if confirm:
        sets.append("needs_review = false")
    if not sets:
        q = get_quote(cur, quote_id)
        return q["order_id"] if q else None
    cur.execute(f"UPDATE purchase_quotes SET {', '.join(sets)} WHERE quote_id = %s RETURNING order_id",
                args + [quote_id])
    r = cur.fetchone()
    if r and status == "quoted":
        advance(cur, r["order_id"], "quotes_in")
    return r["order_id"] if r else None


def select_quote(cur, quote_id):
    """The one winner: this quote selected, the others rejected, vendor on the order."""
    q = get_quote(cur, quote_id)
    if not q:
        return None
    cur.execute("UPDATE purchase_quotes SET status = 'rejected' WHERE order_id = %s AND quote_id <> %s "
                "AND status IN ('quoted', 'selected', 'contacted')", (q["order_id"], quote_id))
    cur.execute("UPDATE purchase_quotes SET status = 'selected', quoted_at = coalesce(quoted_at, now()) "
                "WHERE quote_id = %s", (quote_id,))
    cur.execute("UPDATE purchase_orders SET selected_vendor_id = %s WHERE order_id = %s",
                (q["vendor_id"], q["order_id"]))
    advance(cur, q["order_id"], "quotes_in")
    advance(cur, q["order_id"], "vendor_selected")
    return q["order_id"]


def delete_quote(cur, quote_id):
    q = get_quote(cur, quote_id)
    if not q:
        return None
    cur.execute("DELETE FROM purchase_quotes WHERE quote_id = %s", (quote_id,))
    if q["status"] == "selected":
        cur.execute("UPDATE purchase_orders SET selected_vendor_id = NULL WHERE order_id = %s "
                    "AND selected_vendor_id = %s", (q["order_id"], q["vendor_id"]))
    return q["order_id"]


# ------------------------------------------------------------------ payment methods
def payment_methods(cur, vendor_id):
    cur.execute("SELECT * FROM vendor_payment_methods WHERE vendor_id = %s ORDER BY created_at DESC, pm_id DESC",
                (vendor_id,))
    return cur.fetchall()


def clean_pm(form):
    vals = {k: _blank(form.get(k)) for k in PM_FIELDS if k in form}
    m = (vals.get("method") or "other").lower()
    vals["method"] = m if m in PM_METHODS else "other"
    return vals


def _differs(a, b):
    norm = lambda s: re.sub(r"[\s\-]", "", (s or "")).lower()
    return bool(a) and bool(b) and norm(a) != norm(b)


def add_payment_method(cur, vendor_id, vals, raw_text=None, order_id=None, details=None, verified=False):
    """Append a payment method. flagged_changed when the account number or bank
    differs from the vendor's previous record. Returns (pm_id, flagged)."""
    import json
    vals = clean_pm(vals)
    prior = payment_methods(cur, vendor_id)
    prev = next((p for p in prior if p["account_no"] or p["bank_name"]), None)
    flagged = bool(prev) and (_differs(vals.get("account_no"), prev["account_no"])
                              or _differs(vals.get("bank_name"), prev["bank_name"]))
    cols = ["vendor_id", *vals, "raw_text", "details_json", "received_order_id", "flagged_changed", "verified_at"]
    args = [vendor_id, *vals.values(), _blank(raw_text),
            json.dumps(details, default=str) if details else None, order_id, flagged,
            datetime.datetime.now().astimezone() if verified else None]
    cur.execute(f"INSERT INTO vendor_payment_methods ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))}) RETURNING pm_id", args)
    return cur.fetchone()["pm_id"], flagged


def save_payment_method(cur, pm_id, vals):
    vals = clean_pm(vals)
    cur.execute(f"UPDATE vendor_payment_methods SET {', '.join(c + ' = %s' for c in vals)} "
                "WHERE pm_id = %s RETURNING vendor_id", [*vals.values(), pm_id])
    r = cur.fetchone()
    return r["vendor_id"] if r else None


def verify_payment_method(cur, pm_id, undo=False):
    cur.execute("UPDATE vendor_payment_methods SET verified_at = " + ("NULL" if undo else "now()")
                + " WHERE pm_id = %s RETURNING vendor_id", (pm_id,))
    r = cur.fetchone()
    return r["vendor_id"] if r else None


def verified_method(cur, vendor_id):
    """The newest verified payment method for a vendor, or None."""
    cur.execute("SELECT * FROM vendor_payment_methods WHERE vendor_id = %s AND verified_at IS NOT NULL "
                "ORDER BY created_at DESC, pm_id DESC LIMIT 1", (vendor_id,))
    return cur.fetchone()


# ------------------------------------------------------------------ messages
def log_message(cur, order_id, vendor_id, direction, channel, body):
    cur.execute("INSERT INTO purchase_messages (order_id, vendor_id, direction, channel, body) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING msg_id", (order_id, vendor_id, direction, channel, body))
    return cur.fetchone()["msg_id"]


def messages_for(cur, order_id):
    cur.execute("SELECT m.*, v.name AS vendor_name FROM purchase_messages m "
                "LEFT JOIN vendors v USING (vendor_id) WHERE m.order_id = %s ORDER BY m.sent_at, m.msg_id",
                (order_id,))
    return cur.fetchall()


def last_out_whatsapp(cur, order_id, vendor_id):
    cur.execute("SELECT * FROM purchase_messages WHERE order_id = %s AND vendor_id = %s AND direction = 'out' "
                "AND channel = 'whatsapp' ORDER BY sent_at DESC, msg_id DESC LIMIT 1", (order_id, vendor_id))
    return cur.fetchone()


# ------------------------------------------------------------------ confirm / paid / receiving
def confirm_order(cur, order_id, pdf_path):
    cur.execute("UPDATE purchase_orders SET pdf_path = %s, confirmed_at = coalesce(confirmed_at, now()), "
                "ordered_at = coalesce(ordered_at, now()) WHERE order_id = %s", (pdf_path, order_id))
    advance(cur, order_id, "confirmed")


def set_paid(cur, order_id, vals):
    """Paid checkbox: method / reference / amount / currency (+ PHP amount, date)."""
    amount = to_decimal(vals.get("paid_amount"))
    currency = to_currency(vals.get("paid_currency")) or "PHP"
    php = to_decimal(vals.get("paid_php"))
    if php is None and currency == "PHP":
        php = amount
    paid_at = parse_dt(vals.get("paid_at")) if vals.get("paid_at") else datetime.datetime.now().astimezone()
    method = (vals.get("paid_method") or "").strip().lower() or None
    cur.execute("UPDATE purchase_orders SET paid_at = %s, paid_method = %s, paid_ref = %s, paid_amount = %s, "
                "paid_currency = %s, paid_php = %s WHERE order_id = %s",
                (paid_at, method, _blank(vals.get("paid_ref")), amount, currency, php, order_id))
    advance(cur, order_id, "paid")


def clear_paid(cur, order_id):
    cur.execute("UPDATE purchase_orders SET paid_at = NULL, paid_method = NULL, paid_ref = NULL, "
                "paid_amount = NULL, paid_currency = NULL, paid_php = NULL WHERE order_id = %s", (order_id,))
    if _status_of(cur, order_id) == "paid":
        set_status(cur, order_id, derive_status(cur, order_id))


def receipts_for(cur, order_id):
    cur.execute("SELECT * FROM purchase_receipts WHERE order_id = %s ORDER BY created_at DESC, receipt_id DESC",
                (order_id,))
    return cur.fetchall()


def clean_receipt(form):
    received = (form.get("received_at") or "").strip() or datetime.date.today().isoformat()
    complete = (form.get("is_complete") or "yes") in ("yes", "1", "true", "on")
    cond = (form.get("condition") or "").strip() or None
    cat = (form.get("problem_category") or "").strip() or None
    return {"received_at": datetime.date.fromisoformat(received), "qty_received": to_int(form.get("qty_received")),
            "condition": cond if cond in CONDITIONS else None, "is_complete": complete,
            "problem_category": None if complete else (cat if cat in PROBLEMS else "other"),
            "problem_note": None if complete else _blank(form.get("problem_note"))}


def add_receipt(cur, order_id, vals):
    """Receiving form: a new receipts row (history is kept); status complete or problem."""
    cols = list(vals)
    cur.execute(f"INSERT INTO purchase_receipts (order_id, {', '.join(cols)}) "
                f"VALUES (%s, {', '.join(['%s'] * len(cols))}) RETURNING receipt_id",
                [order_id, *vals.values()])
    rid = cur.fetchone()["receipt_id"]
    cur.execute("UPDATE purchase_orders SET received_at = coalesce(received_at, %s::date::timestamptz) "
                "WHERE order_id = %s", (vals["received_at"], order_id))
    set_status(cur, order_id, "complete" if vals["is_complete"] else "problem")
    return rid


def save_receipt(cur, receipt_id, vals):
    cols = list(vals)
    cur.execute(f"UPDATE purchase_receipts SET {', '.join(c + ' = %s' for c in cols)} WHERE receipt_id = %s "
                "RETURNING order_id", [*vals.values(), receipt_id])
    r = cur.fetchone()
    if not r:
        return None
    cur.execute("SELECT receipt_id FROM purchase_receipts WHERE order_id = %s "
                "ORDER BY created_at DESC, receipt_id DESC LIMIT 1", (r["order_id"],))
    if cur.fetchone()["receipt_id"] == receipt_id and _status_of(cur, r["order_id"]) in ("complete", "problem", "received"):
        set_status(cur, r["order_id"], "complete" if vals["is_complete"] else "problem")
    return r["order_id"]


EDITABLE_TIMES = ("sent_at", "confirmed_at", "paid_at", "received_at", "cancelled_at")


def save_times(cur, order_id, form):
    """The Tracking card's Edit dates: each blank field clears that date."""
    vals = {c: parse_dt(form.get(c)) for c in EDITABLE_TIMES if c in form}
    if vals:
        cur.execute(f"UPDATE purchase_orders SET {', '.join(c + ' = %s' for c in vals)} WHERE order_id = %s",
                    [*vals.values(), order_id])
    return cur.rowcount


# ------------------------------------------------------------------ reports
def open_orders(cur):
    cur.execute("""SELECT o.order_id, o.item_name, o.quantity, o.status, o.source, o.created_at,
                          coalesce(o.status_changed_at, o.created_at) AS since,
                          (current_date - coalesce(o.status_changed_at, o.created_at)::date) AS days,
                          v.name AS vendor_name
                     FROM purchase_orders o LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id
                    WHERE o.status NOT IN ('complete', 'cancelled')
                    ORDER BY array_position(%s::text[], o.status), o.created_at""", (list(STATUSES),))
    return cur.fetchall()


def problems(cur):
    cur.execute("""SELECT o.order_id, o.item_name, v.name AS vendor_name, r.received_at,
                          r.problem_category, r.problem_note, r.qty_received
                     FROM purchase_orders o
                     LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id
                     LEFT JOIN LATERAL (SELECT * FROM purchase_receipts r WHERE r.order_id = o.order_id
                                        ORDER BY created_at DESC, receipt_id DESC LIMIT 1) r ON true
                    WHERE o.status = 'problem' ORDER BY r.received_at NULLS LAST, o.order_id""")
    return cur.fetchall()


def spend_by_vendor(cur):
    cur.execute("""SELECT v.vendor_id, v.name, v.vendor_type,
                          count(*) AS orders,
                          sum(o.paid_php) AS spent_php,
                          count(*) FILTER (WHERE o.paid_at IS NOT NULL AND o.paid_php IS NULL) AS unconverted,
                          count(*) FILTER (WHERE o.status = 'problem') AS problems,
                          max(coalesce(o.paid_at, o.confirmed_at, o.created_at)) AS last_used
                     FROM purchase_orders o JOIN vendors v ON v.vendor_id = o.selected_vendor_id
                    WHERE o.status <> 'cancelled'
                    GROUP BY v.vendor_id ORDER BY sum(o.paid_php) DESC NULLS LAST, lower(v.name)""")
    return cur.fetchall()


def quoted_items(cur):
    cur.execute("SELECT DISTINCT o.item_name FROM purchase_quotes q JOIN purchase_orders o USING (order_id) "
                "ORDER BY o.item_name")
    return [r["item_name"] for r in cur.fetchall()]


def price_history(cur, item):
    cur.execute("""SELECT q.quote_id, o.order_id, o.item_name, v.vendor_id, v.name AS vendor_name,
                          coalesce(q.quoted_at, q.created_at) AS quoted_on, q.price, q.currency, q.unit,
                          q.price_php, q.status
                     FROM purchase_quotes q JOIN purchase_orders o USING (order_id) JOIN vendors v USING (vendor_id)
                    WHERE lower(o.item_name) = lower(%s) AND (q.price IS NOT NULL OR q.price_php IS NOT NULL)
                    ORDER BY coalesce(q.quoted_at, q.created_at) DESC""", (item,))
    return cur.fetchall()


def vendor_rows(cur, vtype=None):
    cur.execute("""SELECT v.vendor_id, v.name, v.vendor_type, v.phone, v.city, v.active,
                          v.reliability_grade, pt.name AS category_name,
                          (SELECT count(DISTINCT q.order_id) FROM purchase_quotes q WHERE q.vendor_id = v.vendor_id) AS quoted_orders,
                          (SELECT count(*) FROM purchase_orders o WHERE o.selected_vendor_id = v.vendor_id
                              AND o.status <> 'cancelled') AS orders,
                          (SELECT max(coalesce(o.paid_at, o.confirmed_at, o.created_at)) FROM purchase_orders o
                            WHERE o.selected_vendor_id = v.vendor_id) AS last_used,
                          (SELECT count(*) FROM vendor_payment_methods p WHERE p.vendor_id = v.vendor_id
                              AND p.flagged_changed) AS flagged
                     FROM vendors v
                    LEFT JOIN purchase_type pt ON pt.type_id = v.category_id
                    WHERE (%s::text IS NULL OR v.vendor_type = %s)
                    ORDER BY v.active DESC, lower(v.name)""", (vtype, vtype))
    return cur.fetchall()


def vendor_quotes(cur, vendor_id):
    cur.execute("""SELECT q.*, o.item_name, o.quantity, o.status AS order_status
                     FROM purchase_quotes q JOIN purchase_orders o USING (order_id)
                    WHERE q.vendor_id = %s ORDER BY coalesce(q.quoted_at, q.created_at) DESC""", (vendor_id,))
    return cur.fetchall()


def vendor_orders(cur, vendor_id):
    cur.execute("SELECT order_id, item_name, quantity, status, created_at, confirmed_at, paid_at, paid_php "
                "FROM purchase_orders WHERE selected_vendor_id = %s ORDER BY created_at DESC", (vendor_id,))
    return cur.fetchall()


# ------------------------------------------------------------------ marketplace replies
def clean_marketplace_reply(form):
    """Typed or parsed reply fields -> column values (unknown keys dropped)."""
    vals = {}
    for k in REPLY_VENDOR_FIELDS:
        if k in form:
            vals[k] = _blank(form.get(k))
    if vals.get("phone"):
        vals["phone"] = normalize_phone(vals["phone"]) or vals["phone"]
    if vals.get("phone_alt"):
        vals["phone_alt"] = normalize_phone(vals["phone_alt"]) or vals["phone_alt"]
    if vals.get("whatsapp"):
        vals["whatsapp"] = normalize_phone(vals["whatsapp"]) or vals["whatsapp"]
    if "order_id" in form:
        vals["order_id"] = to_int(form.get("order_id"))
    if "marketplace" in form:
        mp = _blank(form.get("marketplace")) or "indiamart"
        vals["marketplace"] = mp.lower()
    if "channel" in form:
        ch = (_blank(form.get("channel")) or "indiamart").lower()
        vals["channel"] = ch if ch in REPLY_CHANNELS else "other"
    if "subject" in form:
        vals["subject"] = _blank(form.get("subject"))
    if "status" in form:
        st = _blank(form.get("status"))
        if st in REPLY_STATUSES:
            vals["status"] = st
    if "needs_review" in form:
        vals["needs_review"] = bool(form.get("needs_review"))
    if "entry_source" in form:
        src = (_blank(form.get("entry_source")) or "").lower()
        vals["entry_source"] = src if src in ("internet", "other") else None
    if "entry_source_detail" in form:
        vals["entry_source_detail"] = _blank(form.get("entry_source_detail"))
    return vals


def list_order_choices(cur):
    """Purchase orders for a <select>: number plus a short label, newest first."""
    cur.execute("""SELECT order_id, item_name, strength_size, quantity, status
                     FROM purchase_orders
                    ORDER BY order_id DESC""")
    out = []
    for r in cur.fetchall():
        name = " ".join(x for x in ((r.get("item_name") or "").strip(),
                                    (r.get("strength_size") or "").strip()) if x)
        bits = [f"#{r['order_id']}"]
        if name:
            bits.append(name)
        if (r.get("quantity") or "").strip():
            bits.append(r["quantity"].strip())
        out.append({"order_id": r["order_id"], "label": " · ".join(bits), "status": r["status"]})
    return out


def list_marketplace_replies(cur, status=None, marketplace=None, channel=None, limit=200, order_id=None, entry_source=None):
    """Newest first (last message). Optional filters; snippet is the first ~120 chars of raw_text."""
    cur.execute("""SELECT r.reply_id, r.order_id, r.marketplace, r.channel, r.received_at,
                          r.raw_text, r.subject, r.vendor_name, r.phone, r.email, r.city,
                          r.status, r.needs_review, r.vendor_id, r.promoted_at, r.created_at,
                          r.whatsapp, r.price_text, r.quantity_text, r.message_count, r.channels,
                          r.entry_source, r.entry_source_detail,
                          coalesce(r.last_received_at, r.received_at) AS last_at,
                          left(r.raw_text, 120) AS snippet,
                          v.name AS linked_vendor_name,
                          o.item_name AS order_item
                     FROM marketplace_replies r
                     LEFT JOIN vendors v ON v.vendor_id = r.vendor_id
                     LEFT JOIN purchase_orders o ON o.order_id = r.order_id
                    WHERE (%s::text IS NULL OR r.status = %s)
                      AND (%s::text IS NULL OR r.marketplace = %s)
                      AND (%s::text IS NULL OR r.channel = %s)
                      AND (%s::bigint IS NULL OR r.order_id = %s)
                      AND (%s::text IS NULL OR r.entry_source = %s)
                    ORDER BY coalesce(r.last_received_at, r.received_at) DESC, r.reply_id DESC
                    LIMIT %s""",
                (status, status, marketplace, marketplace, channel, channel, order_id, order_id,
                 entry_source, entry_source, limit))
    return cur.fetchall()


def get_marketplace_reply(cur, reply_id):
    cur.execute("""SELECT r.*, v.name AS linked_vendor_name, o.item_name AS order_item
                     FROM marketplace_replies r
                     LEFT JOIN vendors v ON v.vendor_id = r.vendor_id
                     LEFT JOIN purchase_orders o ON o.order_id = r.order_id
                    WHERE r.reply_id = %s""", (reply_id,))
    return cur.fetchone()


def add_marketplace_reply(cur, raw_text, vals=None, parsed=None, needs_review=True):
    """Insert a pasted / received marketplace reply. Returns reply_id.
    raw_text is required and never dropped — even when parse fails."""
    import json
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("A reply needs the pasted text.")
    vals = clean_marketplace_reply(vals or {})
    marketplace = vals.pop("marketplace", None) or "indiamart"
    channel = vals.pop("channel", None) or "indiamart"
    if channel not in REPLY_CHANNELS:
        channel = "other"
    status = vals.pop("status", None) or "new"
    if status not in REPLY_STATUSES:
        status = "new"
    order_id = vals.pop("order_id", None)
    subject = vals.pop("subject", None)
    needs_review = bool(needs_review if "needs_review" not in vals else vals.pop("needs_review"))
    entry_source = vals.pop("entry_source", None)
    if entry_source not in ("internet", "other"):
        entry_source = None
    entry_source_detail = vals.pop("entry_source_detail", None)
    if entry_source != "other":
        entry_source_detail = None
    vendor_cols = {k: vals[k] for k in REPLY_VENDOR_FIELDS if k in vals and vals[k] is not None}
    cols = ["marketplace", "channel", "raw_text", "subject", "order_id", "parsed_json",
            "needs_review", "status", "entry_source", "entry_source_detail", *vendor_cols]
    args = [marketplace, channel, text, subject, order_id,
            json.dumps(parsed, default=str) if parsed is not None else None,
            needs_review, status, entry_source, entry_source_detail, *vendor_cols.values()]
    cur.execute(f"INSERT INTO marketplace_replies ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))}) RETURNING reply_id", args)
    return cur.fetchone()["reply_id"]


def update_marketplace_reply(cur, reply_id, vals, confirm=False):
    """Edit reply fields by hand. confirm=True clears needs_review and moves
    'new' -> 'reviewed' (does not touch promoted / dismissed)."""
    vals = clean_marketplace_reply(vals)
    if confirm:
        vals["needs_review"] = False
        cur.execute("SELECT status FROM marketplace_replies WHERE reply_id = %s", (reply_id,))
        row = cur.fetchone()
        if row and row["status"] == "new":
            vals["status"] = "reviewed"
    if not vals:
        return reply_id
    cols = list(vals)
    cur.execute(f"UPDATE marketplace_replies SET {', '.join(c + ' = %s' for c in cols)} "
                "WHERE reply_id = %s RETURNING reply_id", [*vals.values(), reply_id])
    r = cur.fetchone()
    return r["reply_id"] if r else None


def dismiss_marketplace_reply(cur, reply_id):
    cur.execute("UPDATE marketplace_replies SET status = 'dismissed', needs_review = false "
                "WHERE reply_id = %s AND status <> 'promoted' RETURNING reply_id", (reply_id,))
    r = cur.fetchone()
    return r["reply_id"] if r else None


def reply_was_discarded(cur, external_id):
    """True when this message id was deleted or failed the vendor filter."""
    if not external_id:
        return False
    cur.execute("SELECT 1 FROM marketplace_reply_discards WHERE external_id = %s", (external_id,))
    return cur.fetchone() is not None


def discard_source(external_id):
    """gmail, slack, phone (MacroDroid/WhatsApp forward), or other."""
    e = str(external_id or "")
    if e.startswith("gmail:") or e.startswith("gmail-uid:"):
        return "gmail"
    if e.startswith("slack:"):
        return "slack"
    if e.startswith("fwd:"):
        return "phone"
    return "other"


def record_reply_discards(cur, external_ids, reason=None, vendor_value=None, order_id=None):
    """Remember message ids so a later poll will not file the same reply again.
    Only the id is stored, plus source, order_id and discarded_at for the nightly check."""
    for ext in external_ids or []:
        if not ext:
            continue
        cur.execute("""INSERT INTO marketplace_reply_discards (external_id, source, order_id)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (external_id) DO NOTHING""",
                    (str(ext), discard_source(ext), order_id))


def delete_marketplace_reply(cur, reply_id):
    """Permanently delete one reply row. The purchase order is not touched.
    Message ids are recorded so a later poll will not recapture it."""
    cur.execute("SELECT reply_id, vendor_name, external_ids, order_id FROM marketplace_replies "
                "WHERE reply_id = %s", (reply_id,))
    row = cur.fetchone()
    if not row:
        return None
    record_reply_discards(cur, row["external_ids"], "deleted", row["vendor_name"],
                          order_id=row["order_id"])
    cur.execute("DELETE FROM marketplace_replies WHERE reply_id = %s RETURNING reply_id", (reply_id,))
    r = cur.fetchone()
    return r["reply_id"] if r else None


def order_delete_confirm(order_id, item_name, reply_count):
    """Confirm prompt for deleting an order. Names the order and how many replies go."""
    who = f"order #{order_id}"
    name = (item_name or "").strip()
    if name:
        who += f" ({name})"
    n = int(reply_count or 0)
    if n == 0:
        extra = "No replies are attached."
    elif n == 1:
        extra = "This also deletes 1 reply."
    else:
        extra = f"This also deletes {n} replies."
    return (f"Delete {who}?\n\n{extra} Quotes, watch, and other records for this order "
            "are removed too. The vendor list is not changed.\n\nOK = Yes\nCancel = No")


def delete_purchase_order(cur, order_id):
    """Permanently delete an order and its child records in the current transaction.

    Removes marketplace replies, discarded message ids, the reply watch, IndiaMART
    code-request rows, quotes, receipts, and message log. Vendor list entries
    (and their contacts / payment methods) are kept; first_seen_order_id and
    received_order_id are cleared. Does not touch Slack or Gmail.
    Returns {order_id, item_name, replies, pdf_path} or None if the order is gone.
    """
    cur.execute("SELECT order_id, item_name, pdf_path FROM purchase_orders WHERE order_id = %s",
                (order_id,))
    o = cur.fetchone()
    if not o:
        return None
    cur.execute("SELECT count(*) AS n FROM marketplace_replies WHERE order_id = %s", (order_id,))
    n_replies = cur.fetchone()["n"]
    # Explicit deletes (some FKs are ON DELETE SET NULL and would leave orphans).
    cur.execute("DELETE FROM marketplace_reply_discards WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM marketplace_replies WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM reply_watch WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM slack_otp_request WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM purchase_quotes WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM purchase_receipts WHERE order_id = %s", (order_id,))
    cur.execute("DELETE FROM purchase_messages WHERE order_id = %s", (order_id,))
    cur.execute("UPDATE vendors SET first_seen_order_id = NULL WHERE first_seen_order_id = %s",
                (order_id,))
    cur.execute("UPDATE vendor_payment_methods SET received_order_id = NULL WHERE received_order_id = %s",
                (order_id,))
    cur.execute("DELETE FROM purchase_orders WHERE order_id = %s RETURNING order_id", (order_id,))
    if not cur.fetchone():
        return None
    return {"order_id": o["order_id"], "item_name": o["item_name"],
            "replies": n_replies, "pdf_path": o["pdf_path"]}


def _fill_missing_vendor(cur, vendor_id, fields):
    """Write only blanks on an existing vendor — never overwrite what the user typed."""
    if not fields:
        return
    sets, args = [], []
    for col, val in fields.items():
        if val in (None, ""):
            continue
        sets.append(f"{col} = coalesce({col}, %s)")
        args.append(val)
    if not sets:
        return
    cur.execute(f"UPDATE vendors SET {', '.join(sets)} WHERE vendor_id = %s", [*args, vendor_id])
    if fields.get("phone"):
        _sync_phone(cur, vendor_id, fields["phone"])


# Reply-page field -> Vendor-list column, for "Make Vendor/Place Order" (2026-12-08).
# Only fields that exist on both the reply screen and the vendors table. Reply-only fields
# (price_text, quantity_text, subject, order #, marketplace, channel, source, status) are not
# copied; the reply's Notes are not copied either, so vendor notes (e.g. shipping research) stay.
REPLY_TO_VENDOR = (("vendor_name", "name"), ("phone", "phone"), ("phone_alt", "phone_alt"),
                   ("email", "email"), ("source_url", "source_url"), ("address_line1", "address_line1"),
                   ("city", "city"), ("country", "country"), ("contact_person", "contact_person"))
VENDOR_FIELD_LABEL = {"name": "name", "phone": "phone", "phone_alt": "other phone", "email": "email",
                      "source_url": "listing URL", "address_line1": "address", "city": "city",
                      "country": "country", "contact_person": "contact person", "whatsapp": "WhatsApp"}


def _same_vendor_value(col, a, b):
    a = (a or "").strip() if isinstance(a, str) else a
    b = (b or "").strip() if isinstance(b, str) else b
    if col in ("phone", "phone_alt"):
        return (normalize_phone(a) or a) == (normalize_phone(b) or b)
    if col == "email":
        return (a or "").lower() == (b or "").lower()
    if col == "name":                                   # same name matching rule: case and spacing ignored
        norm = lambda x: re.sub(r"\s+", " ", (x or "").strip().lower())
        return norm(a) == norm(b)
    return (a or None) == (b or None)


def save_vendor_from_reply(cur, reply_id):
    """"Make Vendor/Place Order": create or update the Vendor-list entry from the reply's particulars.

    Matching: the reply's stored vendor_id first; else the existing promote matching
    (find_vendor: phone / WhatsApp, then exact name ignoring case and spacing; then name again).
    Existing vendor: each mapped field that is filled in on the reply and differs is overwritten;
    blank reply fields and vendor columns not on the reply screen are left alone.
    WhatsApp goes on the vendor's contact list (added when missing).
    Links the reply to the vendor (vendor_id, promoted_at, status='promoted').
    Returns {"vendor_id", "vendor_name", "created", "changed": [labels]}.
    """
    r = get_marketplace_reply(cur, reply_id)
    if not r:
        raise ValueError("That reply is gone.")
    name = (r.get("vendor_name") or "").strip() or None
    phone = r.get("phone") or r.get("whatsapp")
    if not name and not phone:
        raise ValueError("Give the reply a vendor name or phone before adding it to Vendors.")

    existing = get_vendor(cur, r["vendor_id"]) if r.get("vendor_id") else None
    if not existing:
        existing = find_vendor(cur, phone=phone, name=name)
        if not existing and name:
            existing = find_vendor(cur, name=name)

    wanted = {}
    for rk, vk in REPLY_TO_VENDOR:
        val = r.get(rk)
        if isinstance(val, str):
            val = val.strip()
        if val in (None, ""):
            continue
        if vk in ("phone", "phone_alt"):
            val = normalize_phone(val) or val
        wanted[vk] = val

    changed = []
    if existing:
        vid = existing["vendor_id"]
        updates = {vk: val for vk, val in wanted.items()
                   if not _same_vendor_value(vk, existing.get(vk), val)}
        if updates:
            save_vendor(cur, updates, vid)
            changed = [VENDOR_FIELD_LABEL.get(k, k) for k in updates]
        created = False
    else:
        src = (r.get("entry_source") or "").strip().lower()
        vals = dict(wanted)
        vals["name"] = name or (normalize_phone(phone) or phone or "Unknown vendor")
        if phone and not vals.get("phone"):
            vals["phone"] = normalize_phone(phone) or phone
        vals["source"] = src if src in ("internet", "other") else "indiamart"
        vals["vendor_type"] = "online"
        vid = save_vendor(cur, vals, first_seen_order_id=r.get("order_id"))
        created = True

    wa = normalize_phone(r.get("whatsapp") or "") or (r.get("whatsapp") or "").strip() or None
    if wa:
        cur.execute("SELECT vendor_id FROM vendor_contacts WHERE channel = 'whatsapp' AND value = %s", (wa,))
        c = cur.fetchone()
        if not c:
            cur.execute("INSERT INTO vendor_contacts (vendor_id, channel, value, is_primary) "
                        "VALUES (%s, 'whatsapp', %s, false)", (vid, wa))
            if not created:
                changed.append("WhatsApp")
        # a WhatsApp number already on another vendor's contact list is left with that vendor

    cur.execute("UPDATE marketplace_replies SET vendor_id = %s, promoted_at = coalesce(promoted_at, now()), "
                "status = 'promoted', needs_review = false WHERE reply_id = %s", (vid, reply_id))
    cur.execute("SELECT name FROM vendors WHERE vendor_id = %s", (vid,))
    return {"vendor_id": vid, "vendor_name": cur.fetchone()["name"], "created": created, "changed": changed}


def vendor_save_message(res):
    """'Vendor created' / 'Vendor updated (changed: city, phone)' / 'No changes'."""
    if res.get("created"):
        return f"Vendor created: {res['vendor_name']}."
    if res.get("changed"):
        return f"Vendor updated (changed: {', '.join(res['changed'])})."
    return f"No changes: {res['vendor_name']} is already on the Vendor list as shown."


def promote_marketplace_reply_to_vendor(cur, reply_id):
    """Take the vendor particulars on a reply and put them on the Vendor list.
    Matches by phone, then name — no duplicates. Fills missing vendor fields.
    Sets vendor_id, promoted_at, status='promoted'. Returns (vendor_id, created)."""
    r = get_marketplace_reply(cur, reply_id)
    if not r:
        raise ValueError("That reply is gone.")
    if r.get("vendor_id") and r.get("status") == "promoted":
        return r["vendor_id"], False

    name = (r.get("vendor_name") or "").strip() or None
    phone = r.get("phone")
    if not name and not phone:
        raise ValueError("Give the reply a vendor name or phone before adding it to Vendors.")

    # Map reply columns onto vendor columns (vendor_name -> name).
    # Not Listed replies (Internet / Other) keep that source on the vendor.
    src = (r.get("entry_source") or "").strip().lower()
    vendor_source = src if src in ("internet", "other") else "indiamart"
    extra = {
        "source": vendor_source,
        "vendor_type": "online",
        "source_url": r.get("source_url"),
        "phone_alt": r.get("phone_alt"),
        "email": r.get("email"),
        "city": r.get("city"),
        "country": r.get("country"),
        "contact_person": r.get("contact_person"),
        "address_line1": r.get("address_line1"),
        "notes": r.get("notes"),
    }
    extra = {k: v for k, v in extra.items() if v not in (None, "")}

    existing = find_vendor(cur, phone=phone, name=name)
    # Phone that matches nobody would otherwise create a new row; still reuse the same name.
    if not existing and name:
        existing = find_vendor(cur, name=name)
    if existing:
        vid = existing["vendor_id"]
        fill = dict(extra)
        if phone and not existing.get("phone"):
            fill["phone"] = normalize_phone(phone) or phone
        if name and not existing.get("name"):
            fill["name"] = name
        # source stays whatever it was unless blank
        if not existing.get("source"):
            fill["source"] = vendor_source
        _fill_missing_vendor(cur, vid, {k: v for k, v in fill.items() if k in VENDOR_FIELDS})
        created = False
    else:
        vals = {"name": name or (normalize_phone(phone) or "Unknown vendor"),
                "phone": normalize_phone(phone) or phone if phone else None}
        vals.update(extra)
        vals = {k: v for k, v in vals.items() if v is not None}
        vid = save_vendor(cur, vals, first_seen_order_id=r.get("order_id"))
        created = True

    cur.execute("UPDATE marketplace_replies SET vendor_id = %s, promoted_at = coalesce(promoted_at, now()), "
                "status = 'promoted', needs_review = false WHERE reply_id = %s", (vid, reply_id))
    return vid, created
