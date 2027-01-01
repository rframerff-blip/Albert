#!/usr/bin/env python3
"""
receipt_store.py -- CRUD + search for personal expense receipts.

Table: receipts (see migrate_add_receipts.sql). Minimum fields plus category
and notes. Search ANDs every criterion the caller actually filled in
(merchant ILIKE, exact date, exact total, category ILIKE) — a lone merchant,
lone date, lone total, or lone category each work; combinations tighten.
"""
import datetime
import decimal
import re


def parse_date(value):
    """DATE from user input. Blank -> None. Junk raises."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)
        if not m:
            raise ValueError(f"unrecognized date {value!r} — use YYYY-MM-DD")
        mo, d, y = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f"not a real date: {value!r}")


def parse_amount(value):
    """NUMERIC(12,2) from form/OCR. Blank -> None. Junk raises."""
    if value is None or value == "":
        return None
    if isinstance(value, decimal.Decimal):
        return value
    if isinstance(value, (int, float)):
        return decimal.Decimal(str(round(float(value), 2)))
    s = str(value).strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        return decimal.Decimal(s).quantize(decimal.Decimal("0.01"))
    except (decimal.InvalidOperation, ValueError):
        raise ValueError(f"unrecognized amount {value!r}")


def parse_currency(value):
    s = (value or "").strip().upper()
    if not s:
        return "USD"
    if len(s) == 3 and s.isalpha():
        return s
    raise ValueError(f"currency must be a 3-letter code, got {value!r}")


def _blank_to_none(s):
    t = (s or "").strip()
    return t if t else None


def fields_from_form(form):
    """Normalize the verify/edit form into a dict ready for insert/update."""
    merchant = " ".join((form.get("merchant_name") or "").split())
    if not merchant:
        raise ValueError("merchant name is required")
    return {
        "merchant_name": merchant,
        "transaction_date": parse_date(form.get("transaction_date")),
        "total_amount": parse_amount(form.get("total_amount")),
        "currency": parse_currency(form.get("currency")),
        "category": _blank_to_none(form.get("category")),
        "notes": (form.get("notes") or "").replace("\r\n", "\n").strip(),
        "source_image": _blank_to_none(form.get("source_image")),
    }


def search_criteria_from_form(form):
    """Criteria for Search: only fields the user filled. Empty -> {}."""
    out = {}
    merchant = " ".join((form.get("merchant_name") or "").split())
    if merchant:
        out["merchant_name"] = merchant
    date_raw = (form.get("transaction_date") or "").strip()
    if date_raw:
        out["transaction_date"] = parse_date(date_raw)
    amount_raw = (form.get("total_amount") or "").strip()
    if amount_raw:
        out["total_amount"] = parse_amount(amount_raw)
    category = " ".join((form.get("category") or "").split())
    if category:
        out["category"] = category
    return out


def find_matching_ids(cur, criteria):
    """Ids matching AND of every present criterion, ordered by id.

    - merchant_name: case-insensitive contains
    - transaction_date: exact date
    - total_amount: exact amount
    - category: case-insensitive contains

    Empty criteria -> []. At least one criterion required.
    """
    criteria = criteria or {}
    clauses, args = [], []
    merchant = criteria.get("merchant_name")
    if merchant:
        clauses.append("merchant_name ILIKE %s")
        args.append(f"%{merchant}%")
    if criteria.get("transaction_date") is not None:
        clauses.append("transaction_date = %s")
        args.append(criteria["transaction_date"])
    if criteria.get("total_amount") is not None:
        clauses.append("total_amount = %s")
        args.append(criteria["total_amount"])
    category = criteria.get("category")
    if category:
        clauses.append("category ILIKE %s")
        args.append(f"%{category}%")
    if not clauses:
        return []
    cur.execute(
        f"SELECT id FROM receipts WHERE {' AND '.join(clauses)} ORDER BY id",
        args)
    return [r["id"] for r in cur.fetchall()]


def get_receipt(cur, receipt_id):
    cur.execute("SELECT * FROM receipts WHERE id = %s", (receipt_id,))
    return cur.fetchone()


def insert_receipt(cur, fields):
    cur.execute(
        """INSERT INTO receipts
               (merchant_name, transaction_date, total_amount, currency,
                category, notes, source_image)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (fields["merchant_name"], fields["transaction_date"],
         fields["total_amount"], fields["currency"], fields.get("category"),
         fields.get("notes") or "", fields.get("source_image")))
    return cur.fetchone()["id"]


def update_receipt(cur, receipt_id, fields):
    cur.execute(
        """UPDATE receipts SET
               merchant_name = %s,
               transaction_date = %s,
               total_amount = %s,
               currency = %s,
               category = %s,
               notes = %s,
               source_image = COALESCE(%s, source_image)
             WHERE id = %s""",
        (fields["merchant_name"], fields["transaction_date"],
         fields["total_amount"], fields["currency"], fields.get("category"),
         fields.get("notes") or "", fields.get("source_image"), receipt_id))


def delete_receipt(cur, receipt_id):
    cur.execute("DELETE FROM receipts WHERE id = %s", (receipt_id,))


def nav(cur, cur_id=None):
    """(this_or_first_id, prev_id, next_id, position, total) ordered by id."""
    cur.execute("SELECT count(*) AS n FROM receipts")
    total = cur.fetchone()["n"]
    if cur_id is None:
        cur.execute("SELECT id FROM receipts ORDER BY id LIMIT 1")
        row = cur.fetchone()
        cur_id = row["id"] if row else None
    if cur_id is None:
        return None, None, None, 0, 0
    cur.execute("SELECT count(*) AS k FROM receipts WHERE id <= %s", (cur_id,))
    pos = cur.fetchone()["k"]
    cur.execute(
        "SELECT id FROM receipts WHERE id < %s ORDER BY id DESC LIMIT 1",
        (cur_id,))
    prow = cur.fetchone()
    cur.execute(
        "SELECT id FROM receipts WHERE id > %s ORDER BY id LIMIT 1",
        (cur_id,))
    nrow = cur.fetchone()
    return (cur_id,
            (prow["id"] if prow else None),
            (nrow["id"] if nrow else None),
            pos, total)


def match_nav(matches, cur_id):
    if not matches:
        return None, None
    if cur_id not in matches:
        return None, matches[0]
    i = matches.index(cur_id)
    return (matches[i - 1] if i > 0 else None,
            matches[i + 1] if i < len(matches) - 1 else None)
