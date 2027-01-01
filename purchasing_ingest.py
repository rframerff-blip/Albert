#!/usr/bin/env python3
"""purchasing_ingest.py -- text coming in for Purchasing: a pasted Grok result, a
vendor's WhatsApp quote, a vendor's payment details, or an IndiaMart / marketplace
reply. Local Qwen (Ollama) turns each into fields; every parse is stored next to
its raw text and shown for review. The LLM never blocks anything: a failed parse
keeps the raw text and leaves the fields empty for typing.

The paste handlers are the functions a WhatsApp webhook would call later
(purchasing_quotes_spec.md section 9): ingest_vendor_message(phone, body, ts).
Also here: outbound message templates (config/purchasing_templates.md) and the
two emails of section 10.
"""
import json
import os
import re

import purchasing_store as ps

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("PURCHASING_MODEL") or os.environ.get("ALBERT_MODEL", "qwen3.6:35b")
LLM_TIMEOUT_S = float(os.environ.get("PURCHASING_LLM_TIMEOUT_S", "180"))
TEMPLATES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "purchasing_templates.md")

GROK_PROMPT = """Extract every vendor from the text below. Return JSON {"vendors": [ ... ]} where each item is
{"name", "whatsapp", "other_contact", "source_url", "price", "currency", "unit", "moq",
 "shipping_cost", "shipping_method", "lead_time_days", "notes"}.
whatsapp is E.164 (+countrycode...) or null. price is the vendor's lowest listed price as a number.
currency is INR, PHP or USD. unit is what the price is for ("kg", "box of 100", "strip").
moq is the minimum order quantity as a number. Put the vendor's city, ranges and anything
else useful in notes. Use null for anything not stated. Do not invent values.
Skip listings the text calls placeholders.

TEXT:
"""
QUOTE_PROMPT = """Extract the vendor's quote from this message. Return JSON
{"price", "currency", "unit", "moq", "qty_offered", "shipping_cost", "shipping_method",
 "lead_time_days", "notes"}.
price and shipping_cost are numbers; currency is INR, PHP or USD; moq, qty_offered and
lead_time_days are whole numbers (lead time in days). Use null for anything not stated.
Do not invent values.

MESSAGE:
"""
PAYMENT_PROMPT = """Extract payment instructions. Return JSON
{"method", "account_name", "account_no", "bank_name", "branch", "swift", "ifsc", "other"}.
method is one of bank, gcash, maya, paypal, wise, remitly, cash, other.
Null for anything not stated. Do not invent values.

MESSAGE:
"""
MARKETPLACE_REPLY_PROMPT = """Extract the vendor who sent this marketplace / IndiaMart / WhatsApp reply.
Return JSON {"vendor_name", "phone", "phone_alt", "email", "source_url", "city", "country",
 "contact_person", "address_line1", "subject", "notes"}.
phone and phone_alt are E.164 (+countrycode...) or null. Use null for anything not stated.
Do not invent values. Put product interest, price hints and anything else useful in notes.

MESSAGE:
"""


# ------------------------------------------------------------------ LLM
def loads_loose(text):
    """JSON from a model reply that may be wrapped in ```json fences or chatter."""
    s = (text or "").strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    starts = [i for i in (s.find("{"), s.find("[")) if i >= 0]
    if not starts:
        raise json.JSONDecodeError("no JSON in the reply", s, 0)
    start = min(starts)
    end = s.rfind("}" if s[start] == "{" else "]")
    return json.loads(s[start:end + 1])


def _ollama_json(prompt):
    """Qwen, constrained to JSON. Returns (dict-or-list, None) or (None, error)."""
    try:
        from ollama import Client
        client = Client(host=OLLAMA_URL, timeout=LLM_TIMEOUT_S)
        resp = client.chat(model=MODEL, messages=[{"role": "user", "content": prompt}],
                           format="json", think=False, options={"temperature": 0})
        content = resp["message"]["content"] if isinstance(resp, dict) else resp.message.content
        return loads_loose(content), None
    except Exception as e:                                         # noqa: BLE001 -- never block on the LLM
        return None, f"{type(e).__name__}: {e}"


llm_json = _ollama_json             # tests replace this


def parse_grok_result(text):
    """-> (list of vendor dicts, error). Each dict has the GROK_PROMPT keys."""
    data, err = llm_json(GROK_PROMPT + text)
    if err:
        return [], err
    items = data.get("vendors") if isinstance(data, dict) else data
    if isinstance(data, dict) and items is None and data.get("name"):
        items = [data]                                             # one vendor, not wrapped
    if not isinstance(items, list):
        return [], "the model's reply had no vendor list"
    return [i for i in items if isinstance(i, dict) and (i.get("name") or i.get("whatsapp"))], None


def parse_quote_reply(text):
    data, err = llm_json(QUOTE_PROMPT + text)
    if err or not isinstance(data, dict):
        return {}, err or "the model's reply was not an object"
    return data, None


def parse_payment_reply(text):
    data, err = llm_json(PAYMENT_PROMPT + text)
    if err or not isinstance(data, dict):
        return {}, err or "the model's reply was not an object"
    return data, None


def parse_marketplace_reply(text):
    data, err = llm_json(MARKETPLACE_REPLY_PROMPT + text)
    if err or not isinstance(data, dict):
        return {}, err or "the model's reply was not an object"
    return data, None


# ------------------------------------------------------------------ email (spec section 10)
def send_email(subject, body):
    """Mail the user with the existing SMTP settings. Returns None when sent, else why not."""
    import smtplib
    from email.message import EmailMessage
    to = os.environ.get("ALBERT_EMAIL_TO", "").strip()
    user = os.environ.get("ALBERT_SMTP_USER", "").strip()
    password = os.environ.get("ALBERT_SMTP_PASSWORD", "").strip()
    host = os.environ.get("ALBERT_SMTP_HOST", "smtp.gmail.com").strip()
    port = int(os.environ.get("ALBERT_SMTP_PORT", "587"))
    sender = os.environ.get("ALBERT_EMAIL_FROM", "").strip() or user
    if not (to and user and password):
        return "mail isn't set up"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(user, password)
            smtp.send_message(msg)
    except Exception as e:                                         # noqa: BLE001
        return f"the email didn't send ({e})"
    return None


mailer = send_email                 # tests replace this


def _mail_note(err):
    return "Email sent." if err is None else f"No email: {err}."


# ------------------------------------------------------------------ ingest
def _fields_from(parsed, keys):
    return {k: parsed.get(k) for k in keys if parsed.get(k) not in (None, "", [])}


def ingest_grok_result(cur, order_id, text):
    """Pasted Grok result -> vendors (matched by phone, else name) + 'contacted'
    quote rows with what Grok listed. Returns (message, quote_ids)."""
    text = (text or "").strip()
    if not text:
        return "Nothing pasted.", []
    ps.log_message(cur, order_id, None, "in", "grokslack", text)
    vendors, err = parse_grok_result(text)
    if err or not vendors:
        why = err or "no vendors found in it"
        return (f"Couldn't read vendors from that ({why}). The text is kept in Messages; "
                "add the vendors with Add vendor manually."), []
    ids, new_v = [], 0
    for v in vendors:
        extra = {"source_url": v.get("source_url"), "source": "grok", "vendor_type": "online"}
        if v.get("other_contact"):
            extra["notes"] = f"Contact: {v['other_contact']}"
        vid, created = ps.match_or_create_vendor(cur, v.get("name"), v.get("whatsapp"), order_id, **extra)
        new_v += created
        fields = _fields_from(v, ("price", "currency", "unit", "moq", "shipping_cost", "shipping_method",
                                  "lead_time_days", "notes"))
        qid, _ = ps.add_quote(cur, order_id, vid, fields, status="contacted", raw_text=text, parsed=v,
                              needs_review=True)
        ids.append(qid)
    return (f"Read {len(vendors)} vendor{'s' if len(vendors) != 1 else ''} from the Grok result "
            f"({new_v} new). Check each row's fields, then Confirm fields."), ids


def ingest_quote_reply(cur, quote_id, text):
    """A vendor's WhatsApp quote, pasted on its row -> fields (needs_review), status
    quoted, order to quotes_in, email. Returns the flash message."""
    q = ps.get_quote(cur, quote_id)
    if not q:
        return "That quote is gone."
    text = (text or "").strip()
    if not text:
        return "Nothing pasted."
    ps.log_message(cur, q["order_id"], q["vendor_id"], "in", "whatsapp", text)
    parsed, err = parse_quote_reply(text)
    fields = ps.clean_quote(_fields_from(parsed, ps.QUOTE_FIELDS))
    fields = {k: v for k, v in fields.items() if v is not None}
    cur.execute("UPDATE purchase_quotes SET raw_text = %s, parsed_json = %s, needs_review = true "
                "WHERE quote_id = %s", (text, json.dumps(parsed or {"error": err}, default=str), quote_id))
    ps.save_quote(cur, quote_id, fields, status="quoted" if q["status"] in ("contacted", "declined") else None)
    note = _mail_note(mailer(f"Order #{q['order_id']}: quote from {q['vendor_name']}",
                             f"{q['vendor_name']} replied about order #{q['order_id']}:\n\n{text}\n\n"
                             f"Parsed: {json.dumps(fields, default=str)}"))
    if err:
        return f"Reply saved, but it couldn't be read ({err}). Fill in the fields by hand. {note}"
    return f"Reply from {q['vendor_name']} read; check the fields and Confirm fields. {note}"


def ingest_payment_reply(cur, order_id, vendor_id, text):
    """A vendor's payment details -> a new vendor_payment_methods row (flagged if the
    account changed), email. Returns (message, pm_id)."""
    text = (text or "").strip()
    if not text:
        return "Nothing pasted.", None
    v = ps.get_vendor(cur, vendor_id)
    if not v:
        return "That vendor is gone.", None
    ps.log_message(cur, order_id, vendor_id, "in", "whatsapp", text)
    parsed, err = parse_payment_reply(text)
    vals = _fields_from(parsed, ps.PM_FIELDS)
    other = {k: val for k, val in parsed.items() if k not in ps.PM_FIELDS and val}
    if err:
        other["parse_error"] = err
    pm_id, flagged = ps.add_payment_method(cur, vendor_id, vals, raw_text=text, order_id=order_id,
                                           details=other or None)
    tag = " [CHANGED]" if flagged else ""
    note = _mail_note(mailer(f"Order #{order_id}: payment details from {v['name']}{tag}",
                             f"{v['name']} sent payment details for order #{order_id}"
                             f"{' -- DIFFERENT from the account on file' if flagged else ''}:\n\n{text}"))
    warn = " The account differs from the one on file: check it with the vendor." if flagged else ""
    if err:
        return f"Payment details saved, but they couldn't be read ({err}). Fill them in by hand.{warn} {note}", pm_id
    return f"Payment details from {v['name']} read; check them, then Looks right.{warn} {note}", pm_id


def ingest_marketplace_reply(cur, text, order_id=None, marketplace="indiamart", channel="indiamart",
                             subject=None, parse=True):
    """Paste an IndiaMart / WhatsApp marketplace reply. Always keeps raw_text.
    Optionally runs Qwen to fill vendor fields (needs_review). Returns (message, reply_id)."""
    text = (text or "").strip()
    if not text:
        return "Nothing pasted.", None
    marketplace = (marketplace or "indiamart").strip().lower() or "indiamart"
    channel = (channel or "indiamart").strip().lower()
    if channel not in ps.REPLY_CHANNELS:
        channel = "other"
    if parse:
        parsed, err = parse_marketplace_reply(text)
    else:
        parsed, err = {}, None
    fields = _fields_from(parsed, ps.REPLY_VENDOR_FIELDS + ("subject",))
    if subject:
        fields["subject"] = subject
    elif fields.get("subject"):
        pass
    vals = {
        "order_id": order_id,
        "marketplace": marketplace,
        "channel": channel,
        "subject": fields.pop("subject", None) or subject,
        **{k: fields[k] for k in ps.REPLY_VENDOR_FIELDS if k in fields},
    }
    import reply_capture as _rc
    raw_name = vals.get("vendor_name")
    if raw_name:
        good, reason = _rc.accept_vendor(raw_name)
        if not good:
            return (f"Reply not saved: the Vendor field can't be an email, a phone number, "
                    f"or a value with no letter ({raw_name!r}).", None)
        vals["vendor_name"] = good
    try:
        reply_id = ps.add_marketplace_reply(cur, text, vals, parsed=parsed or ({"error": err} if err else None),
                                            needs_review=True)
    except ValueError as e:
        return str(e), None
    if err:
        return (f"Reply saved, but it couldn't be read ({err}). Fill in the vendor fields by hand."), reply_id
    if not any(vals.get(k) for k in ("vendor_name", "phone", "email")):
        return ("Reply saved. No vendor name or phone jumped out — fill them in, then Add to Vendor list."), reply_id
    who = vals.get("vendor_name") or vals.get("phone") or "vendor"
    return (f"Reply from {who} saved; check the fields, then Add to Vendor list."), reply_id


def ingest_vendor_message(cur, phone, body, ts=None):
    """The webhook entry point: a message from a phone number. Routes to the open
    order that vendor is on -- payment details when the order is waiting on them,
    otherwise a quote. Returns (message, order_id) -- order_id None if no match."""
    v = ps.find_vendor(cur, phone=phone)
    if not v:
        return "No vendor has that number.", None
    cur.execute("""SELECT q.quote_id, o.order_id, o.status, o.selected_vendor_id
                     FROM purchase_quotes q JOIN purchase_orders o USING (order_id)
                    WHERE q.vendor_id = %s AND o.status NOT IN ('complete', 'cancelled')
                    ORDER BY o.created_at DESC LIMIT 1""", (v["vendor_id"],))
    r = cur.fetchone()
    if not r:
        ps.log_message(cur, None, v["vendor_id"], "in", "whatsapp", body)
        return f"{v['name']} isn't on an open order; message kept.", None
    if r["status"] == "awaiting_payment_info" and r["selected_vendor_id"] == v["vendor_id"]:
        return ingest_payment_reply(cur, r["order_id"], v["vendor_id"], body)[0], r["order_id"]
    return ingest_quote_reply(cur, r["quote_id"], body), r["order_id"]


# ------------------------------------------------------------------ outbound templates (spec section 8)
def load_templates(path=TEMPLATES):
    """{name: jinja source} from the '## name' sections of the templates file."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    out, name, buf = {}, None, []
    for line in text.splitlines():
        m = re.match(r"^##\s+(\w+)\s*$", line)
        if m:
            if name:
                out[name] = "\n".join(buf).strip()
            name, buf = m.group(1), []
        elif name:
            buf.append(line)
    if name:
        out[name] = "\n".join(buf).strip()
    return out


def _num(d):
    if d is None:
        return ""
    return f"{d:,.2f}".rstrip("0").rstrip(".")


def payment_request(order, vendor, quote, path=TEMPLATES):
    """The payment-details request to the selected vendor, rendered."""
    import jinja2
    src = load_templates(path)["payment_request"]
    o = dict(order, id=order["order_id"])
    item = " ".join(x for x in (order.get("item_name"), order.get("strength_size"), order.get("form")) if x)
    return jinja2.Template(src).render(
        order=o, vendor=vendor, quote=quote or {}, item=item,
        qty=(quote or {}).get("qty_offered") or order.get("quantity"),
        price=_num((quote or {}).get("price")), currency=(quote or {}).get("currency") or "",
        unit=("per " + quote["unit"]) if quote and quote.get("unit") else "",
        delivery=order.get("delivery_address") or ps.default_delivery(),
        owner=__import__("albert_settings").user_name() or "the buyer",
        location=__import__("albert_settings").user_location()).strip()
