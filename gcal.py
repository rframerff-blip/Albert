"""Albert's Google Calendar link (2026-12-14).

OAuth (Desktop client, loopback redirect) + the Calendar API v3, events only (scope
calendar.events). Each instance keeps its OWN files in its own config folder:

    <conf>/gcal_client_secret.json   the Desktop OAuth client from the user's Google Cloud project
    <conf>/gcal_token.json           the sign-in token (chmod 600, refreshes itself)

<conf> is HIPPO_CONF_DIR when set (the guest sets it to ~/hippocampus-guest/conf), else
~/.config/hippocampus. The guest never falls back to the user's folder, so it can never see his
calendar. Both folders are in the encrypted nightly secrets backup. Tokens and client secrets
are never logged or returned by any function here.

Writes are only ever called from a confirmed voice command or from the Calendar page's own
forms; see voice.py and blueprints/gcal.py.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time

from gcal_parse import MANILA

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
TZ_NAME = "Asia/Manila"
TAG = "albert"                       # extendedProperties.private key on events Albert makes
CAL_ID = "primary"


class NotConnected(Exception):
    """No usable Google sign-in for this instance."""


class CalError(Exception):
    """The Calendar API refused or failed; the message is safe to show."""


def is_guest():
    return bool(os.environ.get("HIPPO_GUEST", "").strip()) and os.environ.get("HIPPO_GUEST", "").strip() not in ("0", "false", "no")


def conf_dir():
    d = os.environ.get("HIPPO_CONF_DIR", "").strip()
    if d:
        return os.path.expanduser(d)
    if is_guest():
        return os.path.expanduser("~/hippocampus-guest/conf")
    return os.path.expanduser("~/.config/hippocampus")


def token_file():
    return os.environ.get("GCAL_TOKEN_FILE") or os.path.join(conf_dir(), "gcal_token.json")


def client_file():
    return os.environ.get("GCAL_CLIENT_FILE") or os.path.join(conf_dir(), "gcal_client_secret.json")


def _main_conf():
    return os.path.realpath(os.path.expanduser("~/.config/hippocampus"))


def _guard():
    """The guest must never read the user's files, whatever the settings say."""
    if is_guest():
        for p in (token_file(), client_file()):
            if os.path.realpath(p).startswith(_main_conf() + os.sep):
                raise NotConnected("This copy has its own calendar link; it cannot use the owner's.")


def status():
    """{'connected', 'has_client', 'guest', 'token_file'} without touching the network."""
    try:
        _guard()
        ok_guard = True
    except NotConnected:
        ok_guard = False
    return {"connected": ok_guard and os.path.isfile(token_file()),
            "has_client": ok_guard and os.path.isfile(client_file()),
            "guest": is_guest(), "guard": ok_guard}


def connected():
    return status()["connected"]


def _write_private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ----------------------------------------------------------------------- sign-in
_FLOWS = {}                          # state -> (flow, created)
_FLOW_TTL = 600
_LOCK = threading.Lock()


def save_client_json(text):
    """Store a pasted Desktop-client JSON. Returns None, or a plain-words problem."""
    _guard()
    try:
        obj = json.loads(text)
    except Exception:                                    # noqa: BLE001
        return "That is not valid JSON. Paste the whole file you downloaded from Google."
    inst = obj.get("installed") if isinstance(obj, dict) else None
    if not isinstance(inst, dict) or not inst.get("client_id") or not inst.get("client_secret"):
        if isinstance(obj, dict) and obj.get("web"):
            return "That is a Web application client. Create an OAuth client of type Desktop app instead."
        return "That file has no Desktop client in it (it should start with {\"installed\": ...)."
    _write_private(client_file(), json.dumps(obj))
    return None


def begin_oauth(redirect_uri):
    """The Google sign-in URL (state and PKCE kept in memory for the callback)."""
    _guard()
    if not os.path.isfile(client_file()):
        raise NotConnected("no client file")
    from google_auth_oauthlib.flow import Flow
    flow = Flow.from_client_secrets_file(client_file(), scopes=SCOPES, redirect_uri=redirect_uri, autogenerate_code_verifier=True)
    url, state = flow.authorization_url(access_type="offline", prompt="consent", include_granted_scopes="false")
    with _LOCK:
        now = time.time()
        for k in [k for k, (_, ts) in _FLOWS.items() if now - ts > _FLOW_TTL]:
            _FLOWS.pop(k, None)
        _FLOWS[state] = (flow, now)
    return url


def finish_oauth(state, code):
    """Swap the code Google sent back for a token and save it. Returns None or a plain-words problem."""
    _guard()
    with _LOCK:
        hit = _FLOWS.pop(state, None)
    if not hit or time.time() - hit[1] > _FLOW_TTL:
        return "That sign-in timed out or was not started here. Press Connect Google Calendar again."
    flow = hit[0]
    old = os.environ.get("OAUTHLIB_INSECURE_TRANSPORT")
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"          # http://127.0.0.1 loopback redirect
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    try:
        flow.fetch_token(code=code)
    except Exception as e:                               # noqa: BLE001
        return "Google would not accept the sign-in (" + type(e).__name__ + "). Press Connect Google Calendar to try again."
    finally:
        if old is None:
            os.environ.pop("OAUTHLIB_INSECURE_TRANSPORT", None)
        else:
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = old
    creds = flow.credentials
    if not creds or not creds.refresh_token:
        return "Google did not return a long-lived sign-in. Remove Albert at myaccount.google.com/permissions and connect again."
    _write_private(token_file(), creds.to_json())
    return None


def disconnect():
    """Forget the sign-in on this computer (the Google-side grant stays until revoked there)."""
    _guard()
    try:
        os.remove(token_file())
        return True
    except FileNotFoundError:
        return False


# ----------------------------------------------------------------------- service
_TEST_SERVICE = None                 # tests install a fake Calendar service here


def _service():
    if _TEST_SERVICE is not None:
        return _TEST_SERVICE
    _guard()
    if not os.path.isfile(token_file()):
        raise NotConnected("not connected")
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google.auth.exceptions import RefreshError
    from googleapiclient.discovery import build
    try:
        creds = Credentials.from_authorized_user_file(token_file(), SCOPES)
        if not creds.valid:
            if creds.refresh_token:
                creds.refresh(Request())
                _write_private(token_file(), creds.to_json())
            else:
                raise NotConnected("expired")
    except RefreshError:
        raise NotConnected("The Google sign-in expired or was revoked. Connect again on the Calendar page.")
    except NotConnected:
        raise
    except Exception as e:                               # noqa: BLE001
        raise NotConnected("The saved sign-in is unreadable (" + type(e).__name__ + "). Connect again.")
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _call(req):
    try:
        return req.execute()
    except NotConnected:
        raise
    except Exception as e:                               # noqa: BLE001
        status_code = getattr(getattr(e, "resp", None), "status", None)
        if status_code in (401, 403) and "insufficient" in str(e).lower():
            raise NotConnected("Google says this sign-in cannot edit the calendar. Connect again and allow it.")
        if status_code in (401,):
            raise NotConnected("The Google sign-in expired. Connect again on the Calendar page.")
        if status_code == 404:
            raise CalError("That event no longer exists.")
        raise CalError("Google Calendar said no" + (f" ({status_code})" if status_code else "") + ".")


# ----------------------------------------------------------------------- events
def _parse_g(v):
    if not v:
        return None, False
    if v.get("dateTime"):
        return dt.datetime.fromisoformat(v["dateTime"].replace("Z", "+00:00")).astimezone(MANILA), False
    if v.get("date"):
        return dt.date.fromisoformat(v["date"]), True
    return None, False


def normalize(raw):
    start, all_day = _parse_g(raw.get("start"))
    end, _ = _parse_g(raw.get("end"))
    rem = raw.get("reminders") or {}
    overrides = [(o.get("method", "popup"), int(o.get("minutes", 0))) for o in rem.get("overrides", [])]
    return {"id": raw.get("id"), "title": raw.get("summary") or "(no title)", "start": start, "end": end,
            "all_day": all_day, "location": raw.get("location") or "", "description": raw.get("description") or "",
            "reminders": overrides, "default_reminders": bool(rem.get("useDefault")),
            "link": raw.get("htmlLink") or "", "status": raw.get("status"),
            "albert": bool(((raw.get("extendedProperties") or {}).get("private") or {}).get(TAG)),
            "recurring": bool(raw.get("recurringEventId"))}


def _sort_key(e):
    s = e["start"]
    if isinstance(s, dt.datetime):
        return s
    return dt.datetime.combine(s, dt.time(0), MANILA)


def list_events(start, end, limit=100, query=None):
    """Events overlapping [start, end), soonest first (recurring ones expanded)."""
    svc = _service()
    kw = dict(calendarId=CAL_ID, timeMin=start.astimezone(MANILA).isoformat(), timeMax=end.astimezone(MANILA).isoformat(),
              singleEvents=True, orderBy="startTime", maxResults=min(limit, 250), timeZone=TZ_NAME)
    if query:
        kw["q"] = query
    raw = _call(svc.events().list(**kw))
    out = [normalize(x) for x in raw.get("items", []) if x.get("status") != "cancelled" and x.get("start")]
    out.sort(key=_sort_key)
    return out


def get_event(event_id):
    return normalize(_call(_service().events().get(calendarId=CAL_ID, eventId=event_id)))


def _reminders_body(reminders):
    if reminders is None:
        return {"useDefault": True}
    seen, over = set(), []
    for method, minutes in reminders[:5]:
        method = "email" if method == "email" else "popup"
        minutes = max(0, min(int(minutes), 40320))
        if (method, minutes) in seen:
            continue
        seen.add((method, minutes))
        over.append({"method": method, "minutes": minutes})
    return {"useDefault": False, "overrides": over}


def _time_body(start, end, all_day):
    if all_day:
        d = start.date() if isinstance(start, dt.datetime) else start
        e = (end.date() if isinstance(end, dt.datetime) else end) if end else d
        if e <= d:
            e = d + dt.timedelta(days=1)
        return {"start": {"date": d.isoformat()}, "end": {"date": e.isoformat()}}
    s = start.astimezone(MANILA)
    e = (end or s + dt.timedelta(minutes=60)).astimezone(MANILA)
    return {"start": {"dateTime": s.isoformat(), "timeZone": TZ_NAME}, "end": {"dateTime": e.isoformat(), "timeZone": TZ_NAME}}


def create_event(title, start, end=None, all_day=False, reminders=None, location="", description="", kind="event"):
    """Insert one event. reminders: None = the calendar's defaults, or [(method, minutes), ...]."""
    title = (title or "").strip()
    if not title:
        raise CalError("An event needs a title.")
    body = {"summary": title[:250], **_time_body(start, end, all_day), "reminders": _reminders_body(reminders),
            "extendedProperties": {"private": {TAG: kind}}}
    if location:
        body["location"] = location[:250]
    if description:
        body["description"] = description[:2000]
    return normalize(_call(_service().events().insert(calendarId=CAL_ID, body=body)))


def update_event(event_id, title=None, start=None, end=None, all_day=None, reminders="keep", location=None):
    """Change fields of one event; anything left as None stays as it was."""
    svc = _service()
    cur = _call(svc.events().get(calendarId=CAL_ID, eventId=event_id))
    patch = {}
    if title is not None:
        patch["summary"] = title.strip()[:250]
    if start is not None:
        cur_all = all_day if all_day is not None else bool((cur.get("start") or {}).get("date"))
        patch.update(_time_body(start, end, cur_all))
    if reminders != "keep":
        patch["reminders"] = _reminders_body(reminders)
    if location is not None:
        patch["location"] = location[:250]
    if not patch:
        return normalize(cur)
    return normalize(_call(svc.events().patch(calendarId=CAL_ID, eventId=event_id, body=patch)))


def delete_event(event_id):
    _call(_service().events().delete(calendarId=CAL_ID, eventId=event_id))
    return True


def calendar_name():
    """The primary calendar's display name (usually the account's e-mail), from a one-event list."""
    raw = _call(_service().events().list(calendarId=CAL_ID, maxResults=1, timeMin=dt.datetime.now(MANILA).isoformat(), singleEvents=True))
    return raw.get("summary") or ""


_STOP = re.compile(r"\b(?:the|my|a|an|with|for|to|at)\b", re.I)


def _words(s):
    return set(re.findall(r"[a-z0-9']+", _STOP.sub(" ", (s or "").lower())))


def find_events(ref, start, end, day=None):
    """Upcoming events whose title fits what was said (best first). day: restrict to one date."""
    import difflib
    ref_l = (ref or "").lower().strip()
    rw = _words(ref)
    scored = []
    for e in list_events(start, end, limit=250):
        if day is not None:
            s = e["start"].date() if isinstance(e["start"], dt.datetime) else e["start"]
            if s != day:
                continue
        t = e["title"].lower()
        tw = _words(e["title"])
        score = 0.0
        if ref_l and ref_l in t:
            score = 1.0
        elif rw and rw <= tw:
            score = 0.95
        elif rw and tw:
            score = max(len(rw & tw) / len(rw) * 0.8, difflib.SequenceMatcher(None, ref_l, t).ratio())
        if score >= 0.6:
            scored.append((score, e))
    scored.sort(key=lambda x: (-x[0], _sort_key(x[1])))
    return [e for _, e in scored]
