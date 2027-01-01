"""Calendar page: Google Calendar events, reminders, and the Connect button (2026-12-14).

    /calendar/                  upcoming events (today / this week / next 30 days), add form
    /calendar/connect           starts the Google sign-in (loopback redirect, this computer only)
    /calendar/oauth/callback    where Google sends the browser back
    POST /calendar/add | /edit/<id> | /delete/<id> | /client | /disconnect

Each page action is a form the person pressed (delete asks the browser to confirm). Albert's
spoken commands never reach these routes; they go through voice.py's yes/no confirmation.
Setting up the sign-in (pasting the client file, connecting, disconnecting) is allowed from
this computer only: a request that came through the Tailscale proxy is refused.
Albert's own Workout and Drug calendars are separate and unchanged; this page links to them.
"""
from __future__ import annotations

import datetime as dt
import re

from flask import Blueprint, redirect, render_template_string, request, url_for

import gcal
from gcal_parse import MANILA, fmt_day, fmt_time

gcal_bp = Blueprint("gcal", __name__, url_prefix="/calendar")


@gcal_bp.after_request
def _no_store(resp):
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


def _local_only():
    """True when the request is from a browser on this computer (not via the Tailscale proxy)."""
    if request.headers.get("X-Forwarded-For") or request.headers.get("Tailscale-User-Login") or request.headers.get("X-Forwarded-Host"):
        return False
    return request.remote_addr in ("127.0.0.1", "::1")


def _redirect_uri():
    host = (request.host or "").lower()
    if re.fullmatch(r"(?:127\.0\.0\.1|localhost):\d+", host):
        base = host
    else:
        base = f"127.0.0.1:{request.environ.get('SERVER_PORT', '5001')}"
    return f"http://{base}{url_for('gcal.oauth_callback')}"


def _back(**kw):
    ra = request.values.get("return_to")
    if ra == "albert":
        kw["return_to"] = "albert"
    return redirect(url_for("gcal.index", **kw))


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Calendar</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f4f6f; --err:#8a2020; --mut:#6b6a64; --chipbg:#eef2f7; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:900px; margin:22px auto 56px; padding:0 20px; }
.nav { display:flex; gap:8px; align-items:center; margin-bottom:18px; flex-wrap:wrap; }
.nav a { text-decoration:none; color:var(--mut); font-weight:600; padding:8px 12px; border-radius:7px; }
.nav a.on { background:#fff; border:1px solid var(--line); color:var(--ink); }
.nav .sp { flex:1; }
h1 { font-size:20px; margin:0 0 2px; } .sub { color:var(--mut); margin:0 0 14px; font-size:13px; }
.card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:16px 18px; margin-bottom:16px; }
.card h2 { font-size:12px; text-transform:uppercase; letter-spacing:.07em; color:var(--mut); margin:0 0 12px; font-weight:700; }
.banner { border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin-bottom:14px; }
.banner.ok { border-color:#bcd9c8; background:#eef7f1; }
.banner.err { border-color:#e0b8b8; background:#faeeee; color:var(--err); }
label { display:block; font-size:12px; color:var(--mut); margin:8px 0 3px; text-transform:uppercase; letter-spacing:.4px; }
input[type=text], input[type=date], input[type=time], textarea, select { width:100%; padding:7px 9px; border:1px solid var(--line); border-radius:6px; font:inherit; background:#fff; }
textarea { min-height:90px; font-family:ui-monospace,Menlo,monospace; font-size:12px; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:0 14px; }
.btn { padding:8px 14px; border-radius:7px; border:1px solid var(--line); background:#fff; font:inherit; cursor:pointer; text-decoration:none; color:var(--ink); display:inline-block; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.sm { padding:5px 10px; font-size:13px; } .btn.danger { color:var(--err); border-color:#e0b8b8; }
.row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
.small { font-size:13px; color:var(--mut); }
.chip { display:inline-block; font-size:11px; font-weight:700; padding:2px 8px; border-radius:99px; background:var(--chipbg); color:#3a5673; margin-right:4px; }
.day { font-weight:700; margin:14px 0 4px; } .day.today { color:var(--accent); }
.ev { border-bottom:1px solid #f0eee7; padding:8px 0; }
.ev .t { font-weight:600; } .ev .w { color:var(--mut); font-size:13px; }
details summary { cursor:pointer; color:var(--accent); font-size:13px; }
ol li { margin:4px 0; }
@media (max-width:640px) { .wrap { margin:12px auto 40px; padding:0 12px; } .grid, .grid3 { grid-template-columns:1fr; } }
</style></head><body><div class=wrap>
<div class=nav>
  <a class="on" href="{{ url_for('gcal.index') }}">Calendar</a>
  <a href="{{ url_for('gcal.connect') }}" target="_blank" rel="noopener" title="Sign in to Google Calendar again (opens Google in a new tab)">Reconnect</a>
  <a href="{{ url_for('workouts.calendar') }}">Workout calendar</a>
  <a href="{{ url_for('drugs.calendar') }}">Drug calendar</a>
  <span class=sp></span>
  {% if back_to_albert %}<a href="{{ url_for('voice.page') }}">Back to Albert</a>{% endif %}
  <a href="{{ url_for('home') }}">Hippocampus</a>
</div>
<h1>Calendar</h1>
<p class=sub>Your Google Calendar, in Asia/Manila time. Albert's own Workout and Drug calendars are separate (links above).</p>
{% if msg %}<div class="banner {{ kind }}">{{ msg }}</div>{% endif %}
{{ body | safe }}
</div></body></html>"""

SETUP = """
<div class=card><h2>Connect Google Calendar</h2>
{% if st.guest %}<p class=small>This is the guest copy: it has its own, separate Google link and never sees anyone else's calendar.</p>{% endif %}
{% if not st.has_client %}
<p><b>Step 1, once.</b> Albert needs a Google &ldquo;Desktop app&rdquo; sign-in key from your own Google Cloud project:</p>
<ol>
<li>Open <span class=mono>console.cloud.google.com</span>, make or pick a project, then <b>APIs &amp; Services &rarr; Library</b> and enable <b>Google Calendar API</b>.</li>
<li><b>OAuth consent screen</b>: User type External, add yourself as a <b>Test user</b>, then <b>Publish</b> or leave it in Testing (Testing tokens expire after 7 days, so publishing is better).</li>
<li><b>Credentials &rarr; Create credentials &rarr; OAuth client ID &rarr; Application type: Desktop app</b>. Download the JSON.</li>
<li>Paste the whole JSON below and press Save. It is stored on this computer only (mode 600, encrypted in the nightly backup).</li>
</ol>
{% if local %}
<form method=post action="{{ url_for('gcal.save_client') }}">
<label>Client JSON</label><textarea name=client_json placeholder='{"installed": {...}}' autocomplete=off spellcheck=false></textarea>
<div class=row style="margin-top:8px"><button class="btn primary" type=submit>Save</button></div></form>
{% else %}<p class=small>Open this page in a browser on this computer to paste the file.</p>{% endif %}
{% else %}
<p><b>Step 2.</b> Press the button, sign in to Google in the browser on this computer, and allow Albert to see and edit your calendar events.</p>
{% if local %}<div class=row><a class="btn primary" href="{{ url_for('gcal.connect') }}">Connect Google Calendar</a></div>
{% else %}<p class=small>Open this page in a browser on this computer to connect.</p>{% endif %}
{% endif %}
</div>"""

MAIN = """
<div class=card><div class=row><div><b>Connected</b>{% if acct %} <span class=small>({{ acct }})</span>{% endif %}</div>
  <span class=sp style="flex:1"></span>
  <a class="btn sm {{ 'primary' if r=='today' }}" href="{{ url_for('gcal.index', r='today') }}">Today</a>
  <a class="btn sm {{ 'primary' if r=='week' }}" href="{{ url_for('gcal.index', r='week') }}">This week</a>
  <a class="btn sm {{ 'primary' if r=='month' }}" href="{{ url_for('gcal.index', r='month') }}">Next 30 days</a>
</div></div>
<div class=card><h2>{{ title }}</h2>
{% if not days %}<p class=small>Nothing on the calendar for this period.</p>{% endif %}
{% for d in days %}
<div class="day {{ 'today' if d.today }}">{{ d.label }}</div>
{% for e in d.events %}
<div class=ev>
  <div class=t>{{ e.title }}</div>
  <div class=w>{{ e.when }}{% if e.location %} &middot; {{ e.location }}{% endif %}</div>
  <div>{% for c in e.chips %}<span class=chip>{{ c }}</span>{% endfor %}</div>
  <details><summary>Edit or delete</summary>
  <form method=post action="{{ url_for('gcal.edit', event_id=e.id) }}">
    <input type=hidden name=return_to value="{{ rt }}">
    <label>Title</label><input type=text name=title value="{{ e.title }}">
    <div class=grid3>
      <div><label>Date</label><input type=date name=date value="{{ e.date }}"></div>
      <div><label>Start</label><input type=time name=start value="{{ e.start_t }}"></div>
      <div><label>End</label><input type=time name=end value="{{ e.end_t }}"></div>
    </div>
    <label><input type=checkbox name=all_day value=1 {{ 'checked' if e.all_day }}> All day</label>
    <div class=grid>
      <div><label>Reminder</label>{{ reminder_select(e.rem_min)|safe }}</div>
      <div><label>How</label>{{ method_select(e.rem_method)|safe }}</div>
    </div>
    <div class=row style="margin-top:10px"><button class="btn primary sm" type=submit>Save changes</button>
      <button class="btn sm danger" type=submit formaction="{{ url_for('gcal.delete', event_id=e.id) }}"
        onclick="return confirm('Delete this event from Google Calendar?')">Delete</button></div>
  </form></details>
</div>
{% endfor %}{% endfor %}
</div>
<div class=card><h2>Add an event</h2>
<form method=post action="{{ url_for('gcal.add') }}">
  <input type=hidden name=return_to value="{{ rt }}">
  <label>Title</label><input type=text name=title placeholder="Dentist, call Mom, ..." required>
  <div class=grid3>
    <div><label>Date</label><input type=date name=date value="{{ today }}" required></div>
    <div><label>Start</label><input type=time name=start></div>
    <div><label>End (optional)</label><input type=time name=end></div>
  </div>
  <label><input type=checkbox name=all_day value=1> All day</label>
  <div class=grid>
    <div><label>Reminder</label>{{ reminder_select(10)|safe }}</div>
    <div><label>How</label>{{ method_select('popup')|safe }}</div>
  </div>
  <div class=row style="margin-top:10px"><button class="btn primary" type=submit>Add to Google Calendar</button></div>
</form>
<p class=small>Tip: you can also say &ldquo;remind me to call Mom tomorrow at 3pm&rdquo; or &ldquo;add dentist to my calendar on Friday at 2&rdquo; to Albert. He asks you to confirm first.</p>
</div>
<div class=card><h2>Link</h2>
{% if local %}<form method=post action="{{ url_for('gcal.disconnect_route') }}" style="margin:0" onsubmit="return confirm('Disconnect Google Calendar from Albert on this computer?')">
<button class="btn sm danger" type=submit>Disconnect</button> <span class=small>Forgets the sign-in here. To revoke it at Google too, use myaccount.google.com/permissions.</span></form>
{% else %}<span class=small>Connect and disconnect are done from this computer.</span>{% endif %}
</div>"""

REMIND_CHOICES = [("default", "Calendar default"), ("none", "None"), ("0", "At the time"), ("10", "10 minutes before"),
                  ("30", "30 minutes before"), ("60", "1 hour before"), ("1440", "1 day before")]


def _select(name, options, current):
    out = [f'<select name={name}>']
    for v, label in options:
        sel = " selected" if str(current) == v else ""
        out.append(f'<option value="{v}"{sel}>{label}</option>')
    out.append("</select>")
    return "".join(out)


def reminder_select(cur):
    cur = "default" if cur in (None, "default") else ("none" if cur == "none" else str(cur))
    return _select("reminder", REMIND_CHOICES, cur)


def method_select(cur):
    return _select("method", [("popup", "Pop-up"), ("email", "E-mail"), ("both", "Pop-up and e-mail")], cur or "popup")


def reminders_from_form(form):
    """None (calendar default) or [(method, minutes), ...] from the page's reminder fields."""
    r = (form.get("reminder") or "default").strip()
    if r == "default":
        return None
    if r == "none" or not r.isdigit():
        return []
    mins = int(r)
    m = form.get("method") or "popup"
    return [("popup", mins), ("email", mins)] if m == "both" else [(("email" if m == "email" else "popup"), mins)]


def _times_from_form(form):
    """(start, end, all_day) aware datetimes in Manila from date/start/end fields; ValueError when unusable."""
    d = dt.date.fromisoformat((form.get("date") or "").strip())
    if form.get("all_day"):
        return d, None, True
    st = (form.get("start") or "").strip()
    if not st:
        return d, None, True
    sh, sm = map(int, st.split(":")[:2])
    start = dt.datetime.combine(d, dt.time(sh, sm), MANILA)
    en = (form.get("end") or "").strip()
    end = None
    if en:
        eh, em = map(int, en.split(":")[:2])
        end = dt.datetime.combine(d, dt.time(eh, em), MANILA)
        if end <= start:
            end += dt.timedelta(days=1)
    return start, end, False


def _when_text(e):
    s, en = e["start"], e["end"]
    if e["all_day"]:
        return "All day"
    out = fmt_time(s)
    if en is not None:
        out += " - " + fmt_time(en)
    return out


def _chips(e):
    chips = []
    if e["default_reminders"]:
        chips.append("default reminder")
    for method, mins in e["reminders"]:
        when = "at the time" if mins == 0 else (f"{mins} min before" if mins < 60 else (f"{mins // 60} h before" if mins < 1440 else f"{mins // 1440} d before"))
        chips.append(f"{method} {when}")
    if e["albert"]:
        chips.append("made by Albert")
    return chips


def _view_event(e):
    s = e["start"]
    d = s.date() if isinstance(s, dt.datetime) else s
    rem = e["reminders"][0] if e["reminders"] else None
    return {"id": e["id"], "title": e["title"], "when": _when_text(e), "location": e["location"], "chips": _chips(e),
            "date": d.isoformat(), "start_t": "" if e["all_day"] else s.strftime("%H:%M"),
            "end_t": "" if e["all_day"] or e["end"] is None else e["end"].strftime("%H:%M"), "all_day": e["all_day"],
            "rem_min": ("default" if e["default_reminders"] else (rem[1] if rem else "none")),
            "rem_method": ("both" if len({m for m, _ in e["reminders"]}) > 1 else (rem[0] if rem else "popup"))}


def _render(body, msg=None, kind="ok"):
    return render_template_string(PAGE, body=body, msg=msg, kind=kind,
                                  back_to_albert=request.values.get("return_to") == "albert")


@gcal_bp.get("/")
def index():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    if request.args.get("connected"):
        msg, kind = "Google Calendar is connected.", "ok"
    st = gcal.status()
    local = _local_only()
    if not st["connected"]:
        return _render(render_template_string(SETUP, st=st, local=local), msg, kind)
    r = request.args.get("r", "week")
    now = dt.datetime.now(MANILA)
    today = now.date()
    if r == "today":
        end, title = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(0), MANILA), "Today"
    elif r == "month":
        end, title = dt.datetime.combine(today + dt.timedelta(days=30), dt.time(0), MANILA), "Next 30 days"
    else:
        r, end, title = "week", dt.datetime.combine(today + dt.timedelta(days=7), dt.time(0), MANILA), "Next 7 days"
    start = dt.datetime.combine(today, dt.time(0), MANILA)
    try:
        events = gcal.list_events(start, end, limit=250)
        acct = ""
        try:
            acct = gcal.calendar_name()
        except gcal.CalError:
            pass
    except gcal.NotConnected as e:
        return _render(render_template_string(SETUP, st={**st, "connected": False}, local=local), str(e) or "Connect again.", "err")
    except gcal.CalError as e:
        return _render("", str(e), "err")
    days, by = [], {}
    for e in events:
        s = e["start"]
        d = s.date() if isinstance(s, dt.datetime) else s
        if d not in by:
            fd = fmt_day(d, now)
            pre = (fd.capitalize() + " - ") if fd in ("today", "tomorrow") else ""
            by[d] = {"label": pre + d.strftime("%A %B ") + str(d.day),
                     "today": d == today, "events": []}
            days.append(by[d])
        by[d]["events"].append(_view_event(e))
    body = render_template_string(MAIN, days=days, title=title, r=r, acct=acct, today=today.isoformat(), local=local,
                                  rt=request.args.get("return_to", ""), reminder_select=reminder_select, method_select=method_select)
    return _render(body, msg, kind)


def _flash(msg, kind="ok"):
    return _back(msg=msg, kind=kind)


@gcal_bp.post("/add")
def add():
    try:
        title = (request.form.get("title") or "").strip()
        start, end, all_day = _times_from_form(request.form)
        if not title:
            return _flash("Give the event a title.", "err")
        e = gcal.create_event(title, start, end, all_day, reminders_from_form(request.form))
        return _flash(f"Added \u201c{e['title']}\u201d.")
    except ValueError:
        return _flash("That date or time did not look right.", "err")
    except gcal.NotConnected as ex:
        return _flash(str(ex) or "Connect Google Calendar first.", "err")
    except gcal.CalError as ex:
        return _flash(str(ex), "err")


@gcal_bp.post("/edit/<event_id>")
def edit(event_id):
    try:
        title = (request.form.get("title") or "").strip()
        start, end, all_day = _times_from_form(request.form)
        if not title:
            return _flash("Give the event a title.", "err")
        e = gcal.update_event(event_id, title=title, start=start, end=end, all_day=all_day,
                              reminders=reminders_from_form(request.form))
        return _flash(f"Saved \u201c{e['title']}\u201d.")
    except ValueError:
        return _flash("That date or time did not look right.", "err")
    except gcal.NotConnected as ex:
        return _flash(str(ex) or "Connect Google Calendar first.", "err")
    except gcal.CalError as ex:
        return _flash(str(ex), "err")


@gcal_bp.post("/delete/<event_id>")
def delete(event_id):
    try:
        gcal.delete_event(event_id)
        return _flash("Deleted.")
    except gcal.NotConnected as ex:
        return _flash(str(ex) or "Connect Google Calendar first.", "err")
    except gcal.CalError as ex:
        return _flash(str(ex), "err")


@gcal_bp.post("/client")
def save_client():
    if not _local_only():
        return _flash("Do this from a browser on this computer.", "err")
    try:
        problem = gcal.save_client_json(request.form.get("client_json") or "")
    except gcal.NotConnected as ex:
        problem = str(ex)
    return _flash(problem or "Saved. Now press Connect Google Calendar.", "err" if problem else "ok")


@gcal_bp.get("/connect")
def connect():
    if not _local_only():
        return _flash("Do this from a browser on this computer.", "err")
    try:
        return redirect(gcal.begin_oauth(_redirect_uri()))
    except gcal.NotConnected:
        return _flash("Save the client file first (step 1).", "err")
    except Exception as ex:                              # noqa: BLE001
        return _flash("Could not start the sign-in (" + type(ex).__name__ + ").", "err")


@gcal_bp.get("/oauth/callback")
def oauth_callback():
    if not _local_only():
        return _flash("Finish the sign-in in the browser on this computer.", "err")
    if request.args.get("error"):
        return _flash("Google did not allow the sign-in (" + request.args.get("error", "")[:40] + ").", "err")
    problem = gcal.finish_oauth(request.args.get("state", ""), request.args.get("code", ""))
    if problem:
        return _flash(problem, "err")
    return redirect(url_for("gcal.index", connected=1))


@gcal_bp.post("/disconnect")
def disconnect_route():
    if not _local_only():
        return _flash("Do this from a browser on this computer.", "err")
    gcal.disconnect()
    return _flash("Disconnected.")
