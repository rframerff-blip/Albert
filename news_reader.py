"""Daily news for Albert: the latest Morning Digest or secondary daily
briefing, split into sections Albert reads one at a time. Read-only.

Morning Digest -- email ("Morning digest -- Tuesday, ...") via gmail_reader
(IMAP, BODY.PEEK: stays unread).
Secondary daily briefing ("Daily Briefing: ...") is checked in order: an email
copy; SLACK_USER_TOKEN (im:read + im:history) in a Slack DM; any channel the
bot is in (or BRIEFING_SLACK_CHANNEL). Only read methods
are called.
"""
import datetime
import html
import json
import os
import re
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import gmail_reader

MANILA = ZoneInfo("Asia/Manila")
PACIFIC = ZoneInfo("America/Los_Angeles")
# The secondary briefing is identified by a configurable name (sender/subject),
# default "Daily Briefing". Set ALBERT_BRIEFING_NAME to match a different
# subject, and ALBERT_BRIEFING_TRIGGER for an extra spoken name.
BRIEFING_NAME = os.environ.get("ALBERT_BRIEFING_NAME", "").strip() or "Daily Briefing"
BRIEFING_TRIGGER = os.environ.get("ALBERT_BRIEFING_TRIGGER", "").strip()


def _name_pattern(name):
    return r"\s+".join(re.escape(w) for w in name.split())


BRIEFING_SUBJECT = re.compile(r"^\s*(?:" + _name_pattern(BRIEFING_NAME) + r"|" + _name_pattern("Daily Briefing")
                              + r")\s*[-\u2013\u2014:]\s*(\d{4})-(\d{2})-(\d{2})\b", re.I)
DIGEST_SUBJECT = re.compile(r"^\s*morning\s+digest\b", re.I)
CAP = 40000
SOURCES = {
    "digest": {"label": "Morning Digest",
               "gmail": "from:me subject:(Morning digest) newer_than:10d"},
    "briefing": {"label": BRIEFING_NAME,
                 "gmail": "newer_than:10d {subject:(" + BRIEFING_NAME + ") subject:(Daily Briefing) subject:(AI Tech VC Briefing)}"},
}
BRIEF_RE = re.compile(r"(?:" + _name_pattern(BRIEFING_NAME) + r"|" + _name_pattern("Daily Briefing")
                      + r")|(?:ai\s*/\s*tech\s*/\s*vc|tech\s*/\s*vc)\s+briefing", re.I)


def _is_briefing_subject(subject):
    low = (subject or "").lower()
    names = {BRIEFING_NAME.lower(), "daily briefing"}
    return any(n in low for n in names)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_TITLE_DATE = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?,?\s+([a-z]{3})[a-z]*\.?\s+(\d{1,2})\b(?:,?\s+(20\d\d))?", re.I)


class NotFound(Exception):
    """No item for this source (message says why, speakable)."""


def now():
    return datetime.datetime.now(MANILA)


# ------------------------------------------------------------------ text -> sections
def slack_to_text(t):
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", t or "")
    t = re.sub(r"<(https?://[^>]+)>", "(link)", t)
    t = re.sub(r"<[@#!][^>]*>", "", t)
    t = re.sub(r":[a-z0-9_+-]+:", "", t)
    t = re.sub(r"(?<!\w)[*_~](\S[^*_~\n]*?\S|\S)[*_~](?!\w)", r"\1", t)
    return html.unescape(t).replace("\u2022", "•")


_BULLET = re.compile(r"^\s*(?:[-*•◦▪]|\d{1,2}[.)])\s+")


def _is_heading(line, nxt):
    s = line.strip()
    if not s or len(s) > 60 or _BULLET.match(s):
        return False
    letters = re.sub(r"[^A-Za-z]", "", s.split("(", 1)[0])
    if len(letters) >= 3 and letters.isupper():
        return True
    return (not re.search(r"[.!?:,;]$", s) and len(s) <= 45 and nxt is not None and bool(_BULLET.match(nxt)))


def _nice(title):
    t = title.strip().rstrip(":")
    t = re.sub(r"[A-Z][A-Z']{2,}", lambda m: m.group(0).lower(), t)
    return t[:1].upper() + t[1:]


def sections(text):
    """[{title, text}]: lead-in, then one per heading. Empty headings fold into the next."""
    lines = (text or "").split("\n")
    out, cur = [], {"title": "", "lines": []}
    for i, ln in enumerate(lines):
        nxt = next((x for x in lines[i + 1:] if x.strip()), None)
        if _is_heading(ln, nxt):
            out.append(cur)
            cur = {"title": _nice(ln), "lines": []}
        else:
            cur["lines"].append(ln)
    out.append(cur)
    merged, carry = [], ""
    for sct in out:
        body = "\n".join(sct["lines"]).strip()
        title = (carry + " — " + sct["title"]) if carry and sct["title"] else (carry or sct["title"])
        if not body:
            carry = title
            continue
        carry = ""
        merged.append({"title": title, "text": body})
    if carry and merged:
        merged[-1]["text"] += "\n" + carry
    return merged or [{"title": "", "text": (text or "").strip()}]


def _domain(url):
    host = urllib.parse.urlsplit(url).hostname or ""
    return re.sub(r"^(?:www|m|amp|mobile)\.", "", host.lower())


def _speak_line(ln):
    """'Source: https://www.reuters.com/x/y' -> 'Source: reuters.com.'; no URL is read out."""
    m = re.match(r"^\s*(?:sources?|via|link)\s*:\s*(\S+)", ln, re.I)
    if m:
        d = _domain(m.group(1)) if re.match(r"https?://", m.group(1)) else m.group(1).strip(".,")
        return f"Source: {d}." if d else ""
    ln = re.sub(r"\s*\((?:see|via|at|link|source)?:?\s*https?://[^)\s]+\)", "", ln, flags=re.I)
    ln = re.sub(r"\s*https?://\S+", "", ln).strip()
    ln = re.sub(r"\(link\)", "", ln).strip()
    if ln and not re.search(r"[.!?:;]$", ln):
        ln += "."                                                 # a headline: pause after it
    return ln


def speech_for(sec):
    """Sentences to speak for one section (bullets read as sentences)."""
    body = "\n".join(_BULLET.sub("", ln) for ln in sec["text"].split("\n"))
    body = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1 to \2", body)       # "1:00–2:00 PM" -> "1:00 to 2:00 PM"
    body = "\n".join(_speak_line(ln) for ln in body.split("\n"))
    out = ([sec["title"] + "."] if sec["title"] else []) + gmail_reader.sentence_chunks(body)
    return [x for x in out if x.strip()]


# ------------------------------------------------------------------ dates
def item_day(title, when):
    """The day the item is for: the date in its title if any, else when it arrived."""
    iso = re.search(r"\b(20\d\d)-(\d{2})-(\d{2})\b", title or "")
    if iso:
        try:
            return datetime.date(*map(int, iso.groups()))
        except ValueError:
            pass
    m = _TITLE_DATE.search(title or "")
    if m and m.group(1).lower()[:3] in _MONTHS:
        year = int(m.group(3)) if m.group(3) else when.year
        try:
            d = datetime.date(year, _MONTHS[m.group(1).lower()[:3]], int(m.group(2)))
            if not m.group(3) and d > when.date() + datetime.timedelta(days=2):
                d = d.replace(year=year - 1)
            return d
        except ValueError:
            pass
    return when.date()


def spoken_day(d, today=None):
    today = today or now().date()
    if d == today:
        return "today"
    prefix = "yesterday, " if d == today - datetime.timedelta(days=1) else ""
    return f"{prefix}{d:%A, %B} {d.day}"


def _item(source, title, when, text, where):
    day = item_day(title, when)
    return {"source": source, "label": SOURCES[source]["label"], "title": title.strip(),
            "when": gmail_reader.fmt_date(when), "day": day.isoformat(),
            "is_today": _is_today(source, day), "where": where, "text": text, "sections": sections(text)}


BRIEFING_DUE = datetime.time(8, 5)


def _is_today(source, day):
    """Compare briefing date against today's local date."""
    return day == now().date()


def briefing_due_soon():
    """True early in the morning, when today's briefing may not have arrived yet."""
    return now().time() < BRIEFING_DUE


# ------------------------------------------------------------------ fetchers
def _from_gmail(source):
    hits = gmail_reader.list_query(SOURCES[source]["gmail"], limit=10)
    if source == "briefing":
        hits = [h for h in hits if BRIEFING_SUBJECT.match(h["subject"]) or BRIEF_RE.search(h["subject"])
                or (_is_briefing_subject(h["subject"]) and not DIGEST_SUBJECT.match(h["subject"]))]
        hits.sort(key=lambda h: h.get("ts") or 0, reverse=True)
    else:
        hits = [h for h in hits if DIGEST_SUBJECT.match(h["subject"]) and not _is_briefing_subject(h["subject"])]
    if not hits:
        return None
    h = hits[0]
    body = gmail_reader.fetch_body(h["uid"], cap=CAP, links=True)
    when = datetime.datetime.fromtimestamp(h["ts"], MANILA) if h.get("ts") else now()
    return _item(source, h["subject"], when, body, "email")


def _slack(method, tok, **params):
    req = urllib.request.Request(
        "https://slack.com/api/" + method, data=urllib.parse.urlencode(params).encode(),
        headers={"Authorization": "Bearer " + tok, "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        j = json.loads(r.read().decode())
    if not j.get("ok"):
        raise RuntimeError("slack " + method + ": " + str(j.get("error")))
    return j


def _brief_in(tok, channel, skip_user=None):
    h = _slack("conversations.history", tok, channel=channel, limit=100)
    for m in h.get("messages") or []:
        text = m.get("text") or ""
        first = text.strip().split("\n", 1)[0]
        if skip_user and m.get("user") == skip_user and not m.get("bot_id") and not BRIEF_RE.search(first):
            continue
        if BRIEF_RE.search(slack_to_text(first)):
            return m
    return None


def _from_slack():
    """(message, where) or (None, reason)."""
    reasons = []
    utok = os.environ.get("SLACK_USER_TOKEN", "").strip()
    if utok:
        try:
            me = _slack("auth.test", utok)["user_id"]
            ims = _slack("conversations.list", utok, types="im", limit=200)["channels"]
            dm = next((c["id"] for c in ims if c.get("user") == me), None)
            if dm:
                m = _brief_in(utok, dm)
                if m:
                    return m, "your Slack DM"
        except Exception as e:                                    # noqa: BLE001
            reasons.append(str(e))
    btok = os.environ.get("SLACK_BOT_TOKEN", "").strip()
    if btok:
        try:
            want = os.environ.get("BRIEFING_SLACK_CHANNEL", "").strip().lstrip("#")
            chans = _slack("conversations.list", btok, types="public_channel,private_channel",
                           exclude_archived="true", limit=200)["channels"]
            for c in chans:
                if not c.get("is_member") or (want and want not in (c["id"], c["name"])):
                    continue
                m = _brief_in(btok, c["id"])
                if m:
                    return m, "#" + c["name"]
        except Exception as e:                                    # noqa: BLE001
            reasons.append(str(e))
    return None, "; ".join(reasons)


BRIEFING_MISSING = "There\'s no " + BRIEFING_NAME + " email from the last 10 days."


def latest(source):
    """The newest item for 'digest' or 'briefing'. Raises NotFound / gmail_reader.NotConnected."""
    if source == "digest":
        it = _from_gmail("digest")
        if not it:
            raise NotFound("There's no Morning Digest in your email from the last 10 days.")
        return it
    try:
        it = _from_gmail("briefing")
    except gmail_reader.NotConnected:
        it = None
    if it:
        return it
    m, where = _from_slack()
    if m is not None:
        when = datetime.datetime.fromtimestamp(float(m["ts"]), MANILA)
        text = slack_to_text(m.get("text") or "").strip()
        title, _, body = text.partition("\n")
        sl = _item("briefing", title, when, body.strip() or title, where)
        if not it or sl["day"] >= it["day"]:
            it = sl
    if not it:
        raise NotFound(BRIEFING_MISSING)
    return it
