"""Read-only Gmail for Albert (2026-10-20).

Two ways in, whichever is configured (the API wins):
1. Gmail API, OAuth scope gmail.readonly only. Token at
   ~/.config/hippocampus/gmail_token.json (chmod 600, refreshes itself),
   made once by scripts/gmail_auth.py from the user's own Desktop OAuth client
   (~/.config/hippocampus/gmail_client_secret.json).
2. IMAP over SSL with a Gmail App Password:
    GMAIL_ADDRESS        (optional; falls back to ALBERT_SMTP_USER)
    GMAIL_APP_PASSWORD   (16 characters from https://myaccount.google.com/apppasswords)
in ~/.config/hippocampus/secrets.env.

Never sends, deletes, moves or flags anything: the mailbox is opened with
EXAMINE (readonly) and bodies are fetched with BODY.PEEK, so \\Seen is untouched.
"""
import datetime
import email
import email.header
import email.policy
import email.utils
import imaplib
import os
import re
from zoneinfo import ZoneInfo

MANILA = ZoneInfo("Asia/Manila")
HOST = os.environ.get("GMAIL_IMAP_HOST", "imap.gmail.com")
MAX_LIST = 200
BODY_CAP = 3000

# group -> (Gmail search, window in days, label)
GROUPS = {
    "unread": ("in:inbox is:unread newer_than:3d", 3, "unread emails from the last 3 days"),
    "daily": ("from:me to:me newer_than:7d", 7, "daily mail updates from the last 7 days"),
}


class NotConnected(Exception):
    """No usable Gmail credential."""


def address():
    return (os.environ.get("GMAIL_ADDRESS") or os.environ.get("ALBERT_SMTP_USER") or "").strip()


CONF_DIR = os.path.expanduser("~/.config/hippocampus")
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def token_file():
    return os.environ.get("GMAIL_TOKEN_FILE") or os.path.join(CONF_DIR, "gmail_token.json")


def client_file():
    return os.environ.get("GMAIL_CLIENT_FILE") or os.path.join(CONF_DIR, "gmail_client_secret.json")


def backend():
    """'api', 'imap', or None."""
    if os.path.isfile(token_file()):
        return "api"
    if address() and os.environ.get("GMAIL_APP_PASSWORD", "").strip():
        return "imap"
    return None


def configured():
    return backend() is not None


def save_token(creds):
    path = token_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)


def _api():
    """Gmail API service with gmail.readonly; refreshes and re-saves the token."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    try:
        creds = Credentials.from_authorized_user_file(token_file(), SCOPES)
    except Exception as e:                                        # noqa: BLE001
        raise NotConnected(f"bad Gmail token file: {e}") from e
    if not creds.valid:
        if not creds.refresh_token:
            raise NotConnected("Gmail token has no refresh token; run scripts/gmail_auth.py")
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise NotConnected(f"Gmail token refresh failed (run scripts/gmail_auth.py again): {e}") from e
        save_token(creds)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _api_list(query):
    svc = _api()
    ids, page = [], None
    while len(ids) < MAX_LIST:
        r = svc.users().messages().list(userId="me", q=query, maxResults=100, pageToken=page).execute()
        ids += [m["id"] for m in r.get("messages", [])]
        page = r.get("nextPageToken")
        if not page:
            break
    ids = ids[:MAX_LIST]
    out = []

    def got(_rid, resp, exc):
        if exc is not None:
            return
        h = {x["name"].lower(): x["value"] for x in resp.get("payload", {}).get("headers", [])}
        d = manila_date(h.get("date"))
        ts = d.timestamp() if d else int(resp.get("internalDate", 0)) / 1000
        out.append({"uid": resp["id"], "from": sender_name(h.get("from")),
                    "subject": _dec(h.get("subject")) or "(no subject)", "date": fmt_date(d), "ts": ts})
    for i in range(0, len(ids), 50):
        batch = svc.new_batch_http_request(callback=got)
        for mid in ids[i:i + 50]:
            batch.add(svc.users().messages().get(userId="me", id=mid, format="metadata",
                                                 metadataHeaders=["From", "Subject", "Date"]))
        batch.execute()
    out.sort(key=lambda x: x["ts"], reverse=True)
    return out


def _api_body(mid, cap=BODY_CAP, links=False):
    import base64
    r = _api().users().messages().get(userId="me", id=mid, format="raw").execute()
    raw = base64.urlsafe_b64decode(r["raw"] + "=" * (-len(r["raw"]) % 4))
    return message_text(email.message_from_bytes(raw, policy=email.policy.default), cap=cap, links=links)


def api_labels(mid):
    """Label ids of one message (UNREAD shows whether it is still unread)."""
    return _api().users().messages().get(userId="me", id=mid, format="minimal").execute().get("labelIds", [])


def list_messages(group):
    """Headers for a group, newest first: [{uid, from, subject, date, ts}]."""
    b = backend()
    if b == "api":
        return _api_list(GROUPS[group][0])
    if b == "imap":
        return _imap_list(GROUPS[group][0])
    raise NotConnected("no Gmail token and no GMAIL_APP_PASSWORD")


def fetch_body(uid, cap=BODY_CAP, links=False):
    """Cleaned plain text of one message, without marking it read. `links`
    keeps long URLs (news "Source:" lines) instead of writing "(link)"."""
    if backend() == "api":
        return _api_body(uid, cap=cap, links=links)
    return _imap_body(uid, cap=cap, links=links)


def _connect():
    if not (address() and os.environ.get("GMAIL_APP_PASSWORD", "").strip()):
        raise NotConnected("GMAIL_APP_PASSWORD is not set")
    m = imaplib.IMAP4_SSL(HOST, timeout=20)
    try:
        m.login(address(), os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip())
    except imaplib.IMAP4.error as e:
        raise NotConnected(f"Gmail login failed: {e}") from e
    box = '"[Gmail]/All Mail"'
    typ, lines = m.list()
    for ln in lines or []:
        s = ln.decode(errors="replace") if isinstance(ln, bytes) else str(ln)
        if "\\All" in s:
            box = s[s.rfind(' "/" ') + 5:].strip() if ' "/" ' in s else box
            break
    typ, _ = m.select(box, readonly=True)          # EXAMINE: nothing can change
    if typ != "OK":
        raise NotConnected("cannot open All Mail")
    return m


def _dec(v):
    if not v:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(v))).strip()
    except Exception:                                             # noqa: BLE001
        return str(v).strip()


def sender_name(v):
    name, addr = email.utils.parseaddr(_dec(v))
    return name or addr or "Unknown sender"


def manila_date(v):
    try:
        d = email.utils.parsedate_to_datetime(v)
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return d.astimezone(MANILA)
    except Exception:                                             # noqa: BLE001
        return None


def fmt_date(d):
    return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M %p} PHT" if d else ""


def _imap_list(query, limit=MAX_LIST):
    m = _connect()
    try:
        typ, data = m.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        uids = (data[0] or b"").split() if typ == "OK" else []
        uids = uids[-limit:]
        out = []
        if uids:
            typ, data = m.uid("FETCH", b",".join(uids).decode(),
                              "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            for part in data or []:
                if not isinstance(part, tuple):
                    continue
                uid = re.search(rb"UID (\d+)", part[0])
                h = email.message_from_bytes(part[1])
                d = manila_date(h.get("Date"))
                out.append({"uid": int(uid.group(1)) if uid else 0, "from": sender_name(h.get("From")),
                            "subject": _dec(h.get("Subject")) or "(no subject)",
                            "date": fmt_date(d), "ts": d.timestamp() if d else 0})
        out.sort(key=lambda x: (x["ts"], x["uid"]), reverse=True)
        return out
    finally:
        try:
            m.logout()
        except Exception:                                         # noqa: BLE001
            pass


def list_query(query, limit=MAX_LIST):
    """Any Gmail search (rules preview), newest first, at most `limit`. IMAP only."""
    return _imap_list(query, limit)


def fetch_reply_headers(uid):
    """From address, Reply-To, Subject, Message-ID, References of one message (peek)."""
    m = _connect()
    try:
        typ, data = m.uid("FETCH", str(uid),
                          "(BODY.PEEK[HEADER.FIELDS (FROM REPLY-TO SUBJECT MESSAGE-ID REFERENCES)])")
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), b"")
    finally:
        m.logout()
    h = email.message_from_bytes(raw)
    addr = email.utils.parseaddr(_dec(h.get("Reply-To") or h.get("From")))[1]
    return {"to": addr, "subject": _dec(h.get("Subject")), "message_id": (h.get("Message-ID") or "").strip(),
            "references": " ".join((h.get("References") or "").split())}


def addresses_for(name, limit=150):
    """Addresses seen in his mail (From/To/Cc) whose name or address contains `name`.
    Returns [(display name, address)], most frequent first."""
    name = (name or "").strip().lower()
    if len(name) < 2:
        return []
    q = name.replace('"', "")
    m = _connect()
    seen = {}
    try:
        typ, data = m.uid("SEARCH", "X-GM-RAW", f'"{{from:({q}) to:({q}) cc:({q})}} newer_than:3y"')
        uids = ((data[0] or b"").split() if typ == "OK" else [])[-limit:]
        if uids:
            typ, data = m.uid("FETCH", b",".join(uids).decode(), "(BODY.PEEK[HEADER.FIELDS (FROM TO CC)])")
            for part in data or []:
                if not isinstance(part, tuple):
                    continue
                h = email.message_from_bytes(part[1])
                vals = [_dec(v) for k in ("From", "To", "Cc") for v in h.get_all(k, [])]
                for disp, addr in email.utils.getaddresses(vals):
                    a = addr.lower()
                    if a and (name in a or name in disp.lower()):
                        d, n = seen.get(a, (disp, 0))
                        seen[a] = (d or disp, n + 1)
    finally:
        m.logout()
    return [(d, a) for a, (d, n) in sorted(seen.items(), key=lambda kv: -kv[1][1])]


def fetch_flags(uid):
    m = _connect()
    try:
        typ, data = m.uid("FETCH", str(uid), "(FLAGS)")
        return (data[0] or b"").decode(errors="replace") if data and data[0] else ""
    finally:
        m.logout()


def _imap_body(uid, cap=BODY_CAP, links=False):
    """BODY.PEEK: stays unread."""
    m = _connect()
    try:
        typ, data = m.uid("FETCH", str(uid), "(BODY.PEEK[])")
        raw = next((p[1] for p in data or [] if isinstance(p, tuple)), b"")
    finally:
        try:
            m.logout()
        except Exception:                                         # noqa: BLE001
            pass
    return message_text(email.message_from_bytes(raw, policy=email.policy.default), cap=cap, links=links)


def message_text(msg, cap=BODY_CAP, links=False):
    plain = html = None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_disposition() == "attachment":
            continue
        ct = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:                                         # noqa: BLE001
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(errors="replace")
        if ct == "text/plain" and plain is None:
            plain = content
        elif ct == "text/html" and html is None:
            html = content
    if plain and plain.strip():
        return clean_text(plain, cap=cap, links=links)
    return clean_text(html or "", html=True, cap=cap, links=links)


_QUOTE_HDR = re.compile(r"^\s*(On .{4,200}wrote:|-{2,}\s*Original Message\s*-{2,}|-{5,}\s*Forwarded message|Sent from my \w+.*)\s*$", re.I)


def clean_text(text, html=False, cap=BODY_CAP, links=False):
    """Body text for screen and speech: no HTML, quoted replies or signature."""
    if html:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(text, "html.parser")
        for t in soup(["style", "script", "head", "title"]):
            t.decompose()
        for t in soup.find_all("blockquote"):
            t.decompose()
        for br in soup.find_all(["br", "p", "div", "tr", "li", "h1", "h2", "h3"]):
            br.insert_after("\n")
        text = soup.get_text()
    lines = []
    for ln in (text or "").replace("\r\n", "\n").replace("\xa0", " ").split("\n"):
        if ln.rstrip() in ("--", "-- ", "__"):
            break                                                  # signature
        if _QUOTE_HDR.match(ln) and lines:
            break                                                  # the quoted reply below
        if ln.lstrip().startswith(">"):
            continue
        lines.append(re.sub(r"[ \t]+", " ", ln).strip())
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not links:
        out = re.sub(r"https?://\S{40,}", "(link)", out)
    if len(out) > cap:
        cut = out.rfind(" ", 0, cap)
        out = out[:cut if cut > 0 else cap].rstrip() + "\n\nMessage truncated."
    return out


def sentence_chunks(text, size=280):
    """Sentences grouped up to ~size chars, for the TTS one piece at a time."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    out, cur = [], ""
    for p in (x.strip() for x in parts):
        if not p:
            continue
        while len(p) > size:                                      # a run-on: split at a space
            cut = p.rfind(" ", 0, size)
            cut = cut if cut > 0 else size
            if cur:
                out.append(cur)
                cur = ""
            out.append(p[:cut])
            p = p[cut:].strip()
        if cur and len(cur) + 1 + len(p) > size:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur} {p}".strip()
    if cur:
        out.append(cur)
    return out
