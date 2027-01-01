#!/usr/bin/env python3
"""reply_capture.py -- every vendor reply to an IndiaMART request, from every channel (2026-11-24).

IndiaMART hands the user's requirement to many vendors, and they answer slowly by
email (directly or through IndiaMART's relay), on WhatsApp, by SMS or a call,
and DrugMaster can post what it sees in the order's Slack thread. While an
order is watched (reply_watch: started when the order is sent, stopped when
the user picks a vendor with Make Vendor, or when the order is cancelled /
received / three weeks old) this module files each reply in
marketplace_replies -- one row per vendor per order, later messages appended:

    Gmail       read-only, every GMAIL_EVERY_S, IndiaMART mail or mail naming the item
    Slack       the order's thread in #albert-to-albert, every SLACK_EVERY_S (all
                replies, not only the first)
    phone       WhatsApp / SMS / missed-call notifications POSTed by a forwarder app
                on the user's phone to /purchasing/replies/inbound (ingest_forwarded)

Nothing here sends anything to anyone. Fields are pulled with plain patterns
(no model): vendor name, phones, WhatsApp, email, price and quantity lines. The
reply page lets the user fix them; Make Vendor (choose_vendor) puts the vendor on
the Vendor list, selects them on the order, marks it ordered, stops the watch,
and returns a wa.me or Gmail-compose link starting "I would like to order ...".
"""
import datetime
import email
import email.header
import email.policy
import email.utils
import hashlib
import os
import re
import threading
import time
from urllib.parse import quote, urlencode

import psycopg
from psycopg.rows import dict_row

import purchasing_store as ps
import albert_settings

CFG = {"db": albert_settings.ask_db()}
TICK_S = float(os.environ.get("REPLY_TICK_S", "15"))
GMAIL_EVERY_S = float(os.environ.get("REPLY_GMAIL_EVERY_S", "600"))
SLACK_EVERY_S = float(os.environ.get("REPLY_SLACK_EVERY_S", "120"))
SLACK_FAST_S = 20          # a freshly sent order: DrugMaster logs in to IndiaMART and may ask for the code
FAST_WINDOW_S = 3 * 3600
OTP_ANSWER_WAIT_S = 120    # how long Albert waits for a code after DrugMaster asks
OTP_LOOKBACK_S = 180       # a code that came in shortly before the ask still counts (DrugMaster requests it first)
WATCH_MAX_DAYS = int(os.environ.get("REPLY_WATCH_MAX_DAYS", "21"))
GMAIL_MAX_PER_POLL = 60
WATCH_STATUSES = ("saved", "send_failed", "sent", "quotes_in")

_poller = None
_lock = threading.Lock()
_last = {"gmail_error": None, "slack_error": None, "ran_at": None}


def connect():
    return psycopg.connect(dbname=CFG["db"], row_factory=dict_row)


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


# ------------------------------------------------------------------ watches
def start_watch(cur, order_id):
    cur.execute("INSERT INTO reply_watch (order_id) VALUES (%s) ON CONFLICT (order_id) DO UPDATE "
                "SET stopped_at = NULL, stopped_reason = NULL", (order_id,))


def stop_watch(cur, order_id, reason):
    cur.execute("UPDATE reply_watch SET stopped_at = now(), stopped_reason = %s "
                "WHERE order_id = %s AND stopped_at IS NULL", (reason, order_id))
    return cur.rowcount


def expire_watches(cur):
    """Stop watching orders that are past choosing a vendor, closed, or too old."""
    cur.execute(
        """UPDATE reply_watch w SET stopped_at = now(), stopped_reason =
               CASE WHEN o.cancelled_at IS NOT NULL OR o.status = 'cancelled' THEN 'order cancelled'
                    WHEN o.status <> ALL(%s) THEN 'vendor chosen (' || o.status || ')'
                    ELSE 'no vendor chosen in ' || %s || ' days' END
             FROM purchase_orders o
            WHERE o.order_id = w.order_id AND w.stopped_at IS NULL
              AND (o.cancelled_at IS NOT NULL OR o.status <> ALL(%s)
                   OR w.started_at < now() - make_interval(days => %s))""",
        (list(WATCH_STATUSES), WATCH_MAX_DAYS, list(WATCH_STATUSES), WATCH_MAX_DAYS))
    return cur.rowcount


def watches(cur, active=True):
    cur.execute(f"""SELECT w.*, o.item_name, o.strength_size, o.quantity, o.slack_ts, o.status,
                           o.sent_at, o.created_at AS order_created,
                           (SELECT count(*) FROM marketplace_replies r WHERE r.order_id = w.order_id) AS replies
                      FROM reply_watch w JOIN purchase_orders o USING (order_id)
                     WHERE {'w.stopped_at IS NULL' if active else 'TRUE'}
                     ORDER BY w.stopped_at IS NOT NULL, w.started_at DESC LIMIT 30""")
    return cur.fetchall()


# ------------------------------------------------------------------ text helpers
_WA = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=)\+?(\d{8,15})", re.I)
_PHONE = re.compile(r"(?<![\w/=@.])(\+?\d[\d \t().-]{8,18}\d)(?![\w@])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PRICE = re.compile(r"(?:\busd\b|\binr\b|\brs\.?\s|₹|\$|\bprice\b|\brate\b|\bcost\b|\btotal\b|\bper (?:strip|box|tab))", re.I)
_QTY = re.compile(r"\b(?:qty|quantity|moq|minimum order)\b", re.I)
_FOOTER = re.compile(r"\n\s*(?:disclaimer|unsubscribe|download (?:the )?(?:indiamart )?app|indiamart intermesh|"
                     r"this (?:e-?mail|message) (?:was|is) sent|to stop receiving|quick replies:|need help\?|"
                     r"if you (?:want|would like) to (?:stop|unsubscribe)|buy lead through indiamart|buyer'?s contact details)", re.I)
# IndiaMART's own help lines -- in every notice, never a vendor's (would merge every vendor into one row).
_NOT_PRICE = re.compile(r"response rate|trustseal", re.I)    # IndiaMART's seller badges, not a price
_NOT_PHONE = re.compile(r"9696969696|^(?:\+?91)?96969696")
_ACK = re.compile(r"passed to drugmaster|routing to drugmaster|^\s*got hippocampus order", re.I)
_NOT_EMAIL = re.compile(r"indiamart\.com$|reply\.indiamart|noreply|no-reply|notifications@", re.I)
_NAME_DROP = {"pvt", "private", "ltd", "limited", "llp", "co", "company", "the", "and", "ms", "m", "s", "mr", "mrs"}
_ITEM_DROP = {"tablet", "tablets", "capsule", "capsules", "tabs", "caps", "powder", "liquid", "injection", "with",
              "mix", "pack", "box", "boxes", "strip", "strips", "bottle", "bottles"}


def own_addresses():
    a = set()
    for k in ("GMAIL_ADDRESS", "ALBERT_SMTP_USER", "ALBERT_EMAIL"):
        if os.environ.get(k):
            a.add(os.environ[k].strip().lower())
    return a


def norm_phone(raw):
    """E.164. A bare 10-digit number starting 6-9 is an Indian mobile (+91): these are IndiaMART vendors."""
    raw = (raw or "").strip()
    d = re.sub(r"\D", "", raw)
    if not 10 <= len(d) <= 15:
        return None
    if not raw.startswith("+") and not raw.startswith("00"):
        if len(d) == 10 and d[0] in "6789":
            return "+91" + d
        if len(d) == 12 and d.startswith("91") and d[2] in "6789":
            return "+" + d
    return ps.normalize_phone(raw) or ("+" + d if raw.startswith("+") else None)


def _uniq(xs):
    out = []
    for x in xs:
        if x and x not in out:
            out.append(x)
    return out


def body_only(text):
    """Cut IndiaMART footers (their help-line numbers are not the vendor's)."""
    m = _FOOTER.search(text or "")
    return (text or "")[:m.start()] if m else (text or "")


def whatsapp_in(text):
    hits = [norm_phone("+" + d) for d in _WA.findall(text or "")]
    for line in (text or "").splitlines():
        if re.search(r"whats\s?app", line, re.I):
            hits += [norm_phone(p) for p in _PHONE.findall(line)]
    return _uniq(hits)


_DATE = re.compile(r"\b(?:19|20)\d\d[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T_]?\d{1,6})?(?:\.\w+)?")


def phones_in(text):
    text = _DATE.sub(" ", text or "")                  # "Screenshot 2026-09-24 193244.png" is not a phone
    found = _uniq(whatsapp_in(text) + [norm_phone(p) for p in _PHONE.findall(text)])
    return [p for p in found if not _NOT_PHONE.search(re.sub(r"\D", "", p))]


def emails_in(text):
    own = own_addresses()
    return _uniq(e.lower().rstrip(".") for e in _EMAIL.findall(text or "")
                 if e.lower() not in own and not _NOT_EMAIL.search(e))


def _lines(text, pat, n=4):
    out = []
    for line in (text or "").splitlines():
        s = re.sub(r"[*_]+", "", line).strip()
        if s and pat.search(s) and re.search(r"\d", s) and len(s) <= 200 and not _NOT_PRICE.search(s):
            out.append(s)
        if len(out) >= n:
            break
    return " · ".join(out) or None


def price_text(text):
    return _lines(text, _PRICE)


def quantity_text(text):
    return _lines(text, _QTY, 2)


def name_key(name):
    w = [x for x in re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split() if x not in _NAME_DROP]
    return "".join(w)


def _clean_name(s):
    s = re.sub(r"[*_\"']+", "", s or "").strip(" .,-:")
    return s[:120] or None


# Vendor field: at least one letter, never an email or a phone / bare number.
# 'Sample Supply Co <sales@example.com>' uses the name before the address; a bare address is rejected.
_EMAIL_ONLY = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_PHONE_OR_NUMBER = re.compile(r"^[\d+\s().\-/]+$")
_ANGLE_ADDR = re.compile(r"^['\"]?([^'\"<>]*?)['\"]?\s*<\s*([^<>]+)\s*>\s*$")
_VENDOR_LINE = re.compile(r"(?im)\bVendor:\s*(.+)$")


def accept_vendor(*candidates):
    """Return (cleaned name, None) if the Vendor field is usable, else (None, reason).

    Reason is 'empty', 'email', 'phone', 'number', or 'no letter'. A display name
    in front of an email is used; if there is no name, the address is rejected.
    """
    last = "empty"
    for raw in candidates:
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        m = _ANGLE_ADDR.match(s)
        if m:
            name_part, addr = _clean_name(m.group(1)), m.group(2).strip()
            if name_part:
                s = name_part
            else:
                last = "email"
                continue
        else:
            s = _clean_name(s) or s.strip()
            if not s:
                continue
        if _EMAIL_ONLY.match(s):
            last = "email"
            continue
        if not any(c.isalpha() for c in s):
            if _PHONE_OR_NUMBER.match(s) and re.search(r"\d", s):
                digits = re.sub(r"\D", "", s)
                last = "phone" if (len(digits) >= 7 or any(ch in s for ch in "+()-. ")) else "number"
            else:
                last = "no letter"
            continue
        return s[:120], None
    return None, last


def vendor_from_text(sender_name, subject, body):
    """Best vendor name found in a message (IndiaMART phrasing, or a 'Vendor:' line)."""
    name, person = vendor_from_email(sender_name, subject, body)
    good, _ = accept_vendor(name)
    if good:
        return good, person
    m = _VENDOR_LINE.search(body or "")
    if m:
        good, _ = accept_vendor(m.group(1).split(",")[0])
        if good:
            return good, person
    return None, person


def vendor_from_email(from_name, subject, body):
    """(vendor name, contact person) from an IndiaMART-relayed or direct vendor email."""
    m = re.search(r"Dear [^,\n]+,\s*(.+?)\s+is interested in your requirement", body or "", re.S | re.I)
    if m:
        return _clean_name(m.group(1)), None
    person = None
    fn = (from_name or "").strip().strip('"')
    if " - " in fn:
        person, fn = [x.strip() for x in fn.split(" - ", 1)]
    m = re.search(r"Requirement from\s+(.+?)\s*$", subject or "", re.I)
    if m:
        return _clean_name(m.group(1)), _clean_name(person)
    if fn and not re.search(r"indiamart", fn, re.I):
        return _clean_name(fn), _clean_name(person)
    return None, _clean_name(person)


def item_words(item_name):
    return [w for w in re.findall(r"[a-z][a-z0-9-]{3,}", (item_name or "").lower()) if w not in _ITEM_DROP]


def match_order(active, text):
    """The newest watched order whose item is named in the text, else None."""
    t = (text or "").lower()
    for w in active:                                   # newest first
        if any(word in t for word in item_words(w["item_name"])):
            return w["order_id"]
    return None


def _same_vendor(row, key, phones, mails):
    digits = {re.sub(r"\D", "", p)[-10:] for p in phones if p}
    for col in ("phone", "phone_alt", "whatsapp"):
        if row.get(col) and re.sub(r"\D", "", row[col])[-10:] in digits:
            return True
    if row.get("email") and row["email"].lower() in mails:
        return True
    rk = name_key(row.get("vendor_name"))
    if key and rk:
        if key == rk:
            return True
        short, long_ = sorted((key, rk), key=len)
        return len(short) >= 8 and long_.startswith(short)
    return False


# ------------------------------------------------------------------ ingest
def ingest(cur, *, channel, text, order_id=None, sender_name=None, sender_email=None, sender_phone=None,
           subject=None, received_at=None, external_id=None, require_vendor=True, vendor_name=None,
           contact_person=None):
    """File one reply. Returns (reply_id or None, 'new' | 'merged' | 'duplicate' | why it was skipped)."""
    text = (text or "").strip()
    if not text:
        return None, "empty"
    if external_id and ps.reply_was_discarded(cur, external_id):
        return None, "already discarded"
    if external_id:
        cur.execute("SELECT reply_id FROM marketplace_replies WHERE %s = ANY(external_ids)", (external_id,))
        hit = cur.fetchone()
        if hit:
            return hit["reply_id"], "duplicate"
    channel = channel if channel in ps.REPLY_CHANNELS else "other"
    clean = body_only(text)
    blob = "\n".join(x for x in (subject, clean) if x)
    sp = norm_phone(sender_phone) if sender_phone else None
    name, why = accept_vendor(vendor_name, sender_name)
    if not name:
        extracted, person = vendor_from_text(sender_name, subject, clean)
        if extracted:
            name, why = extracted, None
            if not contact_person:
                contact_person = person
    # +63 numbers in a vendor's text are the user's own (quoted from IndiaMART's buyer details); a forwarded
    # sender's own number is kept whatever it is.
    phones = _uniq(([sp] if sp else []) + [p for p in phones_in(blob) if not p.startswith("+63")])
    was = whatsapp_in(blob)
    wa = was[0] if was else (sp if channel == "whatsapp" and sp else None)
    se = (sender_email or "").strip().lower()
    mails = _uniq(([se] if se and se not in own_addresses() and not _NOT_EMAIL.search(se) else []) + emails_in(blob))
    if require_vendor and not (name or phones or mails) and (why or "empty") == "empty":
        return None, "no vendor in it"
    when = received_at or _now()
    who = name or "unknown"
    stamp = when.astimezone().strftime("%Y-%m-%d %H:%M")
    entry = f"--- {channel} · {stamp} · {who} ---\n" + (f"Subject: {subject}\n" if subject else "") + text[:8000]
    pr, qt = price_text(clean), quantity_text(clean)
    key = name_key(name)
    cur.execute("SELECT * FROM marketplace_replies WHERE order_id IS NOT DISTINCT FROM %s "
                "AND status <> 'dismissed' ORDER BY reply_id", (order_id,))
    row = next((r for r in cur.fetchall() if _same_vendor(r, key, phones, set(mails))), None)
    ext = [external_id] if external_id else []
    if not row and not name:
        if external_id:
            ps.record_reply_discards(cur, [external_id], why or "empty", vendor_name or sender_name or who,
                                     order_id=order_id)
        print(f"reply_capture: discarded reply vendor={(vendor_name or sender_name or who)!r} "
              f"reason={why or 'empty'} channel={channel} external_id={external_id}")
        return None, f"discarded: vendor is {why or 'empty'}"
    if row:
        have = {re.sub(r"\D", "", row[c] or "")[-10:] for c in ("phone", "phone_alt", "whatsapp") if row.get(c)}
        new_phones = [p for p in phones if re.sub(r"\D", "", p)[-10:] not in have]
        phone = row["phone"] or (new_phones.pop(0) if new_phones else None)
        alt = row["phone_alt"] or (new_phones.pop(0) if new_phones else None)
        cur.execute(
            """UPDATE marketplace_replies SET
                   raw_text = raw_text || E'\\n\\n' || %s,
                   vendor_name = coalesce(vendor_name, %s), contact_person = coalesce(contact_person, %s),
                   phone = %s, phone_alt = %s, whatsapp = coalesce(whatsapp, %s), email = coalesce(email, %s),
                   subject = coalesce(subject, %s),
                   price_text = coalesce(%s, price_text), quantity_text = coalesce(%s, quantity_text),
                   message_count = message_count + 1,
                   received_at = least(received_at, %s),
                   last_received_at = greatest(coalesce(last_received_at, received_at), %s),
                   channels = CASE WHEN %s = ANY(channels) THEN channels ELSE channels || %s::text END,
                   external_ids = external_ids || %s::text[],
                   needs_review = CASE WHEN status = 'new' THEN true ELSE needs_review END
             WHERE reply_id = %s""",
            (entry, name, _clean_name(contact_person), phone, alt, wa, mails[0] if mails else None, subject,
             pr, qt, when, when, channel, channel, ext, row["reply_id"]))
        rid, how = row["reply_id"], "merged"
    else:
        cur.execute(
            """INSERT INTO marketplace_replies (order_id, marketplace, channel, received_at, last_received_at,
                   raw_text, subject, vendor_name, contact_person, phone, phone_alt, whatsapp, email,
                   price_text, quantity_text, channels, external_ids, needs_review, status)
               VALUES (%s, 'indiamart', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true, 'new')
               RETURNING reply_id""",
            (order_id, channel, when, when, entry, subject, name, _clean_name(contact_person),
             phones[0] if phones else None, phones[1] if len(phones) > 1 else None, wa,
             mails[0] if mails else None, pr, qt, [channel], ext))
        rid, how = cur.fetchone()["reply_id"], "new"
    if order_id:
        cur.execute("UPDATE reply_watch SET last_found_at = now() WHERE order_id = %s", (order_id,))
    return rid, how


# ------------------------------------------------------------------ phone forwarder (WhatsApp / SMS / calls)
_SUMMARY = re.compile(r"^\s*\d+\s+(?:new\s+)?messages?(?:\s+from\s+\d+\s+chats?)?\s*$|^checking for new messages", re.I)


def channel_for(app, hint=None):
    h = (hint or "").strip().lower()
    if h in ps.REPLY_CHANNELS:
        return h
    a = (app or "").lower()
    if "whatsapp" in a:
        return "whatsapp"
    if any(x in a for x in ("messag", "sms", "mms")):
        return "sms"
    if any(x in a for x in ("phone", "dialer", "call", "voicemail")):
        return "phone"
    if "mail" in a:
        return "email"
    return "other"


# MacroDroid sends a trigger's variables literally when that trigger didn't fire ("[sms_number]").
_PLACEHOLDER = re.compile(r"\[(?:not|sms|call|notification|lv|v|gv)(?:_[a-z0-9_]+)?\]", re.I)
_recent = []                                        # last forwards: time, app, sender, result (no text)


def strip_placeholders(v):
    return re.sub(r"[ \t]{2,}", " ", _PLACEHOLDER.sub("", str(v or ""))).strip()


def tolerant_json(raw):
    """The forwarder builds JSON by pasting text in, so a quote or newline in a message breaks it.
    Parse properly when possible, else pull "key":"value" pairs out by position."""
    import json
    raw = (raw or "").strip()
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except ValueError:
        pass
    try:
        return json.loads(raw, strict=False) if raw.startswith("{") else {}   # raw newlines inside strings
    except ValueError:
        pass
    keys = list(re.finditer(r'"([A-Za-z_]\w*)"\s*:\s*"', raw))
    out = {}
    for i, m in enumerate(keys):
        end = keys[i + 1].start() if i + 1 < len(keys) else len(raw)
        val = raw[m.end():end]
        val = re.sub(r'"\s*,?\s*$' if i + 1 < len(keys) else r'"\s*}?\s*$', "", val.rstrip())
        out[m.group(1)] = val.replace('\\"', '"').replace("\\n", "\n")
    return out


def note_forward(data, result):
    _recent.insert(0, {"at": _now(), "app": strip_placeholders(data.get("app") or data.get("package"))[:60],
                       "sender": strip_placeholders(data.get("sender") or data.get("title") or data.get("from"))[:60],
                       "result": result})
    del _recent[20:]
    print(f"reply_capture: phone forward app={_recent[0]['app']!r} sender={_recent[0]['sender']!r} -> {result}")


def recent_forwards():
    return list(_recent)


def ingest_forwarded(cur, data):
    """A notification from the phone forwarder. An IndiaMART login code is kept for the login (never
    filed). Otherwise kept only while an order is watched, and only when it looks like a vendor (names
    the item, mentions a price, comes from a foreign or already-known number), so personal chats are
    not filed. Returns (reply_id or None, why)."""
    data = {k: strip_placeholders(v) for k, v in (data or {}).items() if k != "token"}
    text = str(data.get("text") or data.get("message") or data.get("body") or "").strip()
    sender = str(data.get("sender") or data.get("title") or data.get("from") or "").strip()
    channel = channel_for(data.get("app") or data.get("package"), data.get("channel"))
    if not text or _SUMMARY.match(text):
        return None, "nothing to file"
    code = otp_in(data.get("app"), sender, text)
    if code:
        ext = "fwd:" + hashlib.sha1(f"{channel}|{sender}|{text}".encode()).hexdigest()[:20]
        store_otp(cur, code, channel if channel != "other" else "indiamart", external_id=ext)
        return None, "indiamart login code"
    expire_watches(cur)
    active = watches(cur)
    if not active:
        return None, "not watching any order"
    sp = norm_phone(data.get("phone") or (sender if norm_phone(sender) else ""))
    if not sp:
        m = re.search(r"\+?\d[\d\s-]{9,}\d", sender)
        sp = norm_phone(m.group(0)) if m else None
    order_id = match_order(active, f"{sender}\n{text}")
    known = None
    if sp:
        d = re.sub(r"\D", "", sp)[-10:]
        cur.execute("""SELECT order_id FROM marketplace_replies
                        WHERE right(regexp_replace(coalesce(phone,'') || ' ' || coalesce(whatsapp,'') || ' ' ||
                                    coalesce(phone_alt,''), '\\D', '', 'g'), 30) LIKE %s
                        ORDER BY reply_id DESC LIMIT 1""", ("%" + d + "%",))
        known = cur.fetchone()
    vendorish = bool(order_id or known or price_text(text) or (sp and not sp.startswith("+63")))
    if not vendorish:
        return None, "doesn't look like a vendor reply"
    if not order_id:
        order_id = known["order_id"] if known and known["order_id"] else (active[0]["order_id"] if len(active) == 1 else None)
    ext = "fwd:" + hashlib.sha1(f"{channel}|{sender}|{text}".encode()).hexdigest()[:20]
    return ingest(cur, channel=channel, text=text, order_id=order_id, sender_name=sender, sender_phone=sp,
                  external_id=ext, require_vendor=False)


# ------------------------------------------------------------------ IndiaMART login codes
OTP_TTL_S = 600
_OTP_WORDS = re.compile(r"\b(?:otp|one[\s-]?time|verification|verify|login|log[\s-]?in|sign[\s-]?in|passcode|code)\b",
                        re.I)
_OTP_CODE = re.compile(r"(?<![\d+])(\d{4,6})(?!\d)")


def otp_in(app, sender, text):
    """The code from an IndiaMART login message, else None. Needs 'IndiaMART' in the app, sender or
    text (so a bank's code is never taken) and an OTP / verification word."""
    blob = " ".join(str(x or "") for x in (app, sender, text))
    if not re.search(r"india\s?mart", blob, re.I) or not _OTP_WORDS.search(text or ""):
        return None
    t = _DATE.sub(" ", text or "")
    m = re.search(r"(?:otp|code|passcode)\D{0,25}?(\d{4,6})(?!\d)", t, re.I) or \
        re.search(r"(?<![\d+])(\d{4,6})(?!\d)\D{0,30}(?:is|as)\s+(?:your|the)\b", t, re.I) or _OTP_CODE.search(t)
    return m.group(1) if m else None


def _purge_otps(cur):
    cur.execute("DELETE FROM indiamart_otp WHERE received_at < now() - make_interval(secs => %s)", (OTP_TTL_S,))


def store_otp(cur, code, source, received_at=None, external_id=None):
    _purge_otps(cur)
    cur.execute("INSERT INTO indiamart_otp (code, source, received_at, external_id) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (external_id) DO NOTHING", (code, source, received_at or _now(), external_id))


def latest_otp(cur, since=None):
    """The newest unexpired code received at/after `since` (aware datetime), or None."""
    _purge_otps(cur)
    cur.execute("SELECT otp_id, code, source, received_at FROM indiamart_otp "
                "WHERE received_at >= coalesce(%s, '-infinity'::timestamptz) ORDER BY received_at DESC LIMIT 1",
                (since,))
    r = cur.fetchone()
    if r:
        cur.execute("UPDATE indiamart_otp SET fetched_at = now() WHERE otp_id = %s", (r["otp_id"],))
    return r


def gmail_otp(cur, since=None):
    """Fallback: an IndiaMART login code in Gmail (read-only). Stores and returns the newest, else None."""
    def seen(ext):
        cur.execute("SELECT 1 FROM indiamart_otp WHERE external_id = %s", (ext,))
        return cur.fetchone() is not None
    floor = since or (_now() - datetime.timedelta(seconds=OTP_TTL_S))
    for m in gmail_messages("from:indiamart.com newer_than:1d {otp verification code login}", seen, limit=10):
        when = m["when"] or _now()
        if when < floor:
            continue
        code = otp_in("indiamart", m["from_addr"], f"{m['subject']}\n{m['body']}")
        if code:
            store_otp(cur, code, "email", received_at=when, external_id=m["ext"])
    return latest_otp(cur, since)


def wait_for_otp(since=None, wait_s=0, poll_s=3, gmail_every_s=20):
    """Poll the store (and Gmail now and then) until a code at/after `since` arrives or wait_s passes."""
    deadline = time.monotonic() + max(0, min(float(wait_s or 0), 120))
    next_gmail = time.monotonic()
    while True:
        with connect() as conn, conn.cursor() as cur:
            r = latest_otp(cur, since)
            if not r and time.monotonic() >= next_gmail:
                next_gmail = time.monotonic() + gmail_every_s
                try:
                    r = gmail_otp(cur, since)
                except Exception as e:                            # noqa: BLE001 -- Gmail is only a fallback
                    print(f"reply_capture: Gmail OTP check failed: {type(e).__name__}")
            conn.commit()
        if r or time.monotonic() >= deadline:
            return r
        time.sleep(poll_s)


# ------------------------------------------------------------------ Gmail (read-only)
def _decode(v):
    try:
        return str(email.header.make_header(email.header.decode_header(v or "")))
    except Exception:                                             # noqa: BLE001
        return v or ""


def _parse_raw(raw, ext):
    import gmail_reader as gr
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(_decode(msg.get("From")))
    try:
        when = email.utils.parsedate_to_datetime(msg.get("Date"))
    except Exception:                                             # noqa: BLE001
        when = None
    return {"ext": ext, "from_name": name, "from_addr": (addr or "").lower(), "subject": _decode(msg.get("Subject")),
            "when": when, "body": gr.message_text(msg, cap=6000)}


def gmail_messages(query, seen, limit=GMAIL_MAX_PER_POLL):
    """New messages for a Gmail search, read-only (peek: nothing is marked read). `seen(ext)` skips known ones."""
    import gmail_reader as gr
    b = gr.backend()
    if b is None:
        raise gr.NotConnected("no Gmail token and no GMAIL_APP_PASSWORD")
    out = []
    if b == "api":
        import base64
        svc = gr._api()
        r = svc.users().messages().list(userId="me", q=query, maxResults=limit).execute()
        for m in r.get("messages", []):
            ext = "gmail:" + m["id"]
            if seen(ext):
                continue
            raw = svc.users().messages().get(userId="me", id=m["id"], format="raw").execute()["raw"]
            out.append(_parse_raw(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), ext))
        return out
    m = gr._connect()
    try:
        typ, data = m.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        uids = (data[0] or b"").split() if typ == "OK" else []
        for uid in uids[-limit:]:
            ext = "gmail-uid:" + uid.decode()
            if seen(ext):
                continue
            typ, d = m.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
            raw = next((p[1] for p in d or [] if isinstance(p, tuple)), None)
            if raw:
                out.append(_parse_raw(raw, ext))
    finally:
        try:
            m.logout()
        except Exception:                                         # noqa: BLE001
            pass
    return out


def gmail_query(active):
    start = min((w["sent_at"] or w["order_created"] or w["started_at"]) for w in active) - datetime.timedelta(days=1)
    words = _uniq(w for a in active for w in item_words(a["item_name"]))
    return f"after:{start.strftime('%Y/%m/%d')} {{indiamart {' '.join(words)}}} -from:me"


def _skip_indiamart_notice(m):
    """IndiaMART's own notices (requirement received, profile nags) have no vendor in them."""
    if "indiamart.com" not in m["from_addr"]:
        return False
    if re.search(r"is interested in your requirement", m["body"], re.I):
        return False
    return not re.search(r"^re:|response for|quotation|price", m["subject"] or "", re.I)


def poll_gmail(cur, active):
    found = 0

    def seen(ext):
        cur.execute("SELECT 1 FROM marketplace_replies WHERE %s = ANY(external_ids)", (ext,))
        if cur.fetchone():
            return True
        return ps.reply_was_discarded(cur, ext)
    for m in gmail_messages(gmail_query(active), seen):
        if m["from_addr"] in own_addresses() or _skip_indiamart_notice(m) or \
                otp_in("indiamart" if "indiamart" in m["from_addr"] else "", m["from_addr"],
                       f"{m['subject']}\n{m['body'][:400]}") and len(m["body"]) < 1500:
            continue
        order_id = match_order(active, f"{m['subject']}\n{m['body']}")
        if not order_id:
            continue                                   # about some other product
        name, person = vendor_from_email(m["from_name"], m["subject"], m["body"])
        via_im = "indiamart.com" in m["from_addr"]
        rid, how = ingest(cur, channel="indiamart" if via_im else "email", text=m["body"], order_id=order_id,
                          sender_email=None if via_im else m["from_addr"], subject=m["subject"],
                          received_at=m["when"], external_id=m["ext"], vendor_name=name, contact_person=person)
        found += how in ("new", "merged")
    cur.execute("UPDATE reply_watch SET gmail_checked_at = now() WHERE stopped_at IS NULL")
    return found


# ------------------------------------------------------------------ Slack (the order's thread)
def poll_slack(cur, active):
    import slack_bridge
    if not slack_bridge.token():
        return 0
    found, own = 0, slack_bridge.own_user()
    albert_channel = slack_bridge.resolve_channel()
    for w in active:
        if not w["slack_ts"]:
            continue
        cur.execute("SELECT channel FROM slack_inbox WHERE thread_ts = %s ORDER BY inbox_id DESC LIMIT 1",
                    (w["slack_ts"],))
        ch = cur.fetchone()
        channel = ch["channel"] if ch else albert_channel
        after = float(w["slack_last_ts"] or w["slack_ts"])
        last = w["slack_last_ts"]
        thread = sorted(slack_bridge._replies(channel, w["slack_ts"]), key=lambda x: float(x.get("ts") or 0))
        for msg in thread:
            ts = msg.get("ts") or "0"
            if float(ts) <= after or msg.get("user") == own or msg.get("subtype") in slack_bridge._SKIP_SUBTYPES:
                continue
            last = ts
            text = msg.get("text") or ""
            if is_code_ask(text):
                if channel == albert_channel and from_drugmaster(msg, thread, own, w["slack_ts"]):
                    queue_code_answer(cur, ts, w["order_id"], channel, w["slack_ts"])
                continue
            if _ACK.search(text):
                continue
            rid, how = ingest(cur, channel="slack", text=text, order_id=w["order_id"],
                              external_id="slack:" + ts, require_vendor=True)
            found += how in ("new", "merged")
        cur.execute("UPDATE reply_watch SET slack_last_ts = %s, slack_checked_at = now() WHERE order_id = %s",
                    (last, w["order_id"]))
    return found


# ------------------------------------------------------------------ DrugMaster asks for the IndiaMART code
_CODE_ASK = re.compile(r"\b(?:india\s?mart\s+(?:login\s+|verification\s+|otp\s+|sign[\s-]?in\s+)?code|otp|"
                       r"one[\s-]?time\s+(?:pass)?(?:code|password)|verification\s+code|login\s+code)\b", re.I)
_CODE_DONE = re.compile(r"\b(?:thanks|thank you|worked|logged in|signed in|got it|received it|all set|"
                        r"no longer need|never ?mind)\b", re.I)
_answering = set()                                   # msg_ts being answered in this process


def is_code_ask(text):
    """'IndiaMART code please', 'send the OTP', 'what's the verification code?' -- not 'thanks, logged in'."""
    t = re.sub(r"<[^>]+>", " ", text or "")
    return bool(_CODE_ASK.search(t)) and not _CODE_DONE.search(t)


def from_drugmaster(msg, thread, own, thread_ts):
    """DrugMaster is the thread's other party: a bot post, DRUGMASTER_SLACK_USER, or whoever first
    answered Albert's order post in this thread (DrugMaster's 'got it / passed to DrugMaster')."""
    if msg.get("user") == own:
        return False
    want = os.environ.get("DRUGMASTER_SLACK_USER", "").strip()
    if want:
        return msg.get("user") == want or msg.get("bot_id") == want
    if msg.get("bot_id") or msg.get("subtype") == "bot_message":
        return True
    first = next((m for m in thread if m.get("ts") != thread_ts and m.get("user") != own
                  and m.get("subtype") not in ("channel_join", "group_join")), None)
    return bool(first and first.get("user") and first.get("user") == msg.get("user"))


def queue_code_answer(cur, msg_ts, order_id, channel, thread_ts):
    """Record DrugMaster's ask once; answering happens on a background thread (it may wait 2 minutes)."""
    asked = datetime.datetime.fromtimestamp(float(msg_ts), datetime.timezone.utc)
    cur.execute("INSERT INTO slack_otp_request (msg_ts, order_id, channel, thread_ts, requested_at) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (msg_ts) DO NOTHING RETURNING msg_ts",
                (msg_ts, order_id, channel, thread_ts, asked))
    if cur.fetchone():
        cur.connection.commit()                      # the answering thread reads it on its own connection
        _start_answer(msg_ts)


def _start_answer(msg_ts):
    with _lock:
        if msg_ts in _answering:
            return
        _answering.add(msg_ts)
    threading.Thread(target=answer_code_request, args=(msg_ts,), name="indiamart-code", daemon=True).start()


def resume_code_requests():
    """After a restart: finish any ask from the last few minutes that was never answered."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT msg_ts FROM slack_otp_request WHERE answered_at IS NULL "
                    "AND requested_at > now() - make_interval(secs => %s)", (OTP_ANSWER_WAIT_S + 300,))
        pending = [r["msg_ts"] for r in cur.fetchall()]
    for ts in pending:
        _start_answer(ts)


def code_message(r):
    when = r["received_at"].astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%H:%M")
    return f"IndiaMART login code: {r['code']} (received {when} Manila time, via {r['source']})."


NO_CODE_MESSAGE = "No IndiaMART code received yet — please request a new one."


def answer_code_request(msg_ts, wait_s=None, poll_s=3):
    """Wait (up to OTP_ANSWER_WAIT_S from the ask) for a fresh code, post it -- or 'no code' -- once in
    the same #albert-to-albert thread, then delete the code. Never posts anywhere else."""
    import slack_bridge
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM slack_otp_request WHERE msg_ts = %s AND answered_at IS NULL", (msg_ts,))
            req = cur.fetchone()
        if not req:
            return
        if req["channel"] != slack_bridge.resolve_channel():
            raise ValueError("not the #albert-to-albert channel")
        since = req["requested_at"] - datetime.timedelta(seconds=OTP_LOOKBACK_S)
        left = (req["requested_at"] + datetime.timedelta(seconds=OTP_ANSWER_WAIT_S) - _now()).total_seconds()
        code = wait_for_otp(since, max(0, left) if wait_s is None else wait_s, poll_s=poll_s)
        text = code_message(code) if code else NO_CODE_MESSAGE
        with connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE slack_otp_request SET answered_at = now(), outcome = 'posting' "
                        "WHERE msg_ts = %s AND answered_at IS NULL RETURNING msg_ts", (msg_ts,))
            if not cur.fetchone():
                return                               # someone else answered it
            conn.commit()
            try:
                slack_bridge.post_in_thread(req["channel"], req["thread_ts"], text)
                outcome = "code posted" if code else "no code"
            except Exception as e:                                # noqa: BLE001
                outcome = f"post failed: {type(e).__name__}"
            if code and outcome == "code posted":
                cur.execute("DELETE FROM indiamart_otp WHERE otp_id = %s", (code["otp_id"],))
            cur.execute("UPDATE slack_otp_request SET outcome = %s WHERE msg_ts = %s", (outcome, msg_ts))
            conn.commit()
        print(f"reply_capture: IndiaMART code request in order #{req['order_id']}'s thread -> {outcome}")
    except Exception as e:                                        # noqa: BLE001
        print(f"reply_capture: IndiaMART code request failed: {type(e).__name__}: {e}")
    finally:
        with _lock:
            _answering.discard(msg_ts)


# ------------------------------------------------------------------ poller
def _due(active, col, every, force):
    if force:
        return True
    now = _now()
    return any(w[col] is None or (now - w[col]).total_seconds() >= every for w in active)


def _slack_fast_due(active):
    """Check a recently sent order's thread every SLACK_FAST_S, so a code request is answered quickly."""
    now = _now()
    return any((now - (w["sent_at"] or w["started_at"])).total_seconds() < FAST_WINDOW_S and
               (w["slack_checked_at"] is None or (now - w["slack_checked_at"]).total_seconds() >= SLACK_FAST_S)
               for w in active)


def poll_once(force=False):
    """One round. Returns {'gmail': n, 'slack': n, 'watching': n} (errors are kept in status())."""
    out = {"gmail": 0, "slack": 0, "watching": 0}
    with connect() as conn, conn.cursor() as cur:
        expire_watches(cur)
        conn.commit()
        active = watches(cur)
        out["watching"] = len(active)
        if not active:
            return out
        if _due(active, "gmail_checked_at", GMAIL_EVERY_S, force):
            try:
                out["gmail"] = poll_gmail(cur, active)
                _last["gmail_error"] = None
            except Exception as e:                                # noqa: BLE001
                conn.rollback()
                _last["gmail_error"] = f"{type(e).__name__}: {e}"
                print(f"reply_capture: Gmail check failed: {_last['gmail_error']}")
            conn.commit()
        if _due(active, "slack_checked_at", SLACK_EVERY_S, force) or _slack_fast_due(active):
            try:
                out["slack"] = poll_slack(cur, watches(cur))
                _last["slack_error"] = None
            except Exception as e:                                # noqa: BLE001
                conn.rollback()
                _last["slack_error"] = f"{type(e).__name__}: {e}"
                print(f"reply_capture: Slack check failed: {_last['slack_error']}")
            conn.commit()
    _last["ran_at"] = _now()
    return out


def status():
    return dict(_last, running=bool(_poller and _poller.is_alive()))


def _run():
    while True:
        try:
            poll_once()
        except Exception as e:                                    # noqa: BLE001
            print(f"reply_capture: round failed: {e}")
        time.sleep(TICK_S)


def ensure_watcher():
    """Start the reply watcher once per process (hippocampus_ui at launch)."""
    global _poller
    with _lock:
        started = _poller is None or not _poller.is_alive()
        if started:
            _poller = threading.Thread(target=_run, name="reply-capture", daemon=True)
            _poller.start()
    if started:
        try:
            resume_code_requests()
        except Exception as e:                                    # noqa: BLE001
            print(f"reply_capture: couldn't resume code requests: {e}")
    return True


# ------------------------------------------------------------------ Make Vendor
def order_line(o):
    """The start of the message the user finishes: 'I would like to order <quantity> of <item> <strength>'."""
    item = " ".join(x for x in (o.get("item_name"), o.get("strength_size")) if x)
    qty = (o.get("quantity") or "").strip()
    return re.sub(r"\s+", " ", f"I would like to order {qty + ' of ' if qty else ''}{item}").strip() + " "


def _price_vals(text):
    """First price in the price lines: 'USD 0.20', '0.20 usd', '$25', 'Rs 450', '₹450' -> price + currency."""
    t = text or ""
    cur_of = {"usd": "USD", "$": "USD", "inr": "INR", "rs": "INR", "rs.": "INR", "₹": "INR", "php": "PHP", "₱": "PHP"}
    m = re.search(r"(?<![a-z])(usd|inr|php|rs\.?|\$|₹|₱)\s*(\d+(?:,\d{3})*(?:\.\d+)?)", t, re.I)
    if m:
        return {"price": m.group(2).replace(",", ""), "currency": cur_of[m.group(1).lower()]}
    m = re.search(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(usd|inr|php)\b", t, re.I)
    if m:
        return {"price": m.group(1).replace(",", ""), "currency": m.group(2).upper()}
    return {}


def contact_for(r):
    """('whatsapp', number) when the vendor has WhatsApp, else ('gmail', address), else a phone, else None."""
    if r.get("whatsapp"):
        return "whatsapp", r["whatsapp"]
    if r.get("phone") and "whatsapp" in (r.get("channels") or []) + [r.get("channel")]:
        return "whatsapp", r["phone"]
    if r.get("email"):
        return "gmail", r["email"]
    if r.get("phone"):
        return "whatsapp", r["phone"]
    return None, None


def compose_url(kind, to, o, text):
    if kind == "whatsapp":
        return f"https://wa.me/{re.sub(r'[^0-9]', '', to)}?text={quote(text)}"
    if kind == "gmail":
        subject = "Order: " + " ".join(x for x in (o.get("item_name"), o.get("strength_size")) if x)
        return "https://mail.google.com/mail/?" + urlencode({"view": "cm", "fs": "1", "to": to, "su": subject,
                                                             "body": text})
    return None


def choose_vendor(cur, reply_id):
    """Make Vendor: vendor on the list (all the reply's particulars), selected on the order, order marked
    ordered, watch stopped. Returns a dict with the compose link. Sends nothing."""
    r = ps.get_marketplace_reply(cur, reply_id)
    if not r:
        raise ValueError("That reply is gone.")
    if not r.get("order_id"):
        raise ValueError("Set the Order # on this reply first, so I know what you're ordering.")
    if not r.get("phone") and r.get("whatsapp"):
        cur.execute("UPDATE marketplace_replies SET phone = whatsapp WHERE reply_id = %s", (reply_id,))
    # 2026-12-08: create OR update the vendor from the reply's particulars (stored vendor_id first,
    # then the promote matching: phone, then name). Was promote (fill blanks only).
    saved = ps.save_vendor_from_reply(cur, reply_id)
    vid, created = saved["vendor_id"], saved["created"]
    # WhatsApp and email go on the vendor's contact list too (a number already on file is left alone).
    for chan, val in (("whatsapp", ps.normalize_phone(r.get("whatsapp") or "") or r.get("whatsapp")),
                      ("email", (r.get("email") or "").strip().lower() or None)):
        if val:
            cur.execute("INSERT INTO vendor_contacts (vendor_id, channel, value, is_primary) "
                        "VALUES (%s, %s, %s, false) ON CONFLICT (channel, value) DO NOTHING", (vid, chan, val))
    if r.get("whatsapp"):
        cur.execute("UPDATE vendors SET phone = coalesce(phone, %s) WHERE vendor_id = %s", (r["whatsapp"], vid))
    extra = "; ".join(x for x in (r.get("price_text") and "Price: " + r["price_text"],
                                  r.get("quantity_text") and "Qty: " + r["quantity_text"]) if x)
    qvals = dict(_price_vals(r.get("price_text")), notes=extra or None)
    qid, _ = ps.add_quote(cur, r["order_id"], vid, qvals, status="quoted", raw_text=r.get("raw_text"))
    ps.select_quote(cur, qid)
    cur.execute("UPDATE purchase_orders SET ordered_at = coalesce(ordered_at, now()) WHERE order_id = %s",
                (r["order_id"],))
    stop_watch(cur, r["order_id"], f"vendor chosen (reply #{reply_id})")
    cur.execute("SELECT * FROM purchase_orders WHERE order_id = %s", (r["order_id"],))
    o = cur.fetchone()
    cur.execute("SELECT name FROM vendors WHERE vendor_id = %s", (vid,))
    vname = cur.fetchone()["name"]
    kind, to = contact_for(r)
    text = order_line(o)
    return {"order_id": r["order_id"], "vendor_id": vid, "vendor_created": created, "vendor_name": vname,
            "vendor_save": saved, "vendor_msg": ps.vendor_save_message(saved),
            "kind": kind, "to": to, "text": text, "url": compose_url(kind, to, o, text), "order": o}
