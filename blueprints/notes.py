#!/usr/bin/env python3
"""Blueprint: notes -- the general-purpose catchall (title + body + optional date).
Mounted at /notes on the merged Hippocampus app.

Facts with no shape of their own live here: phone numbers, names, goal lists,
the next appointment. Edited freely; Ask reads them (never writes).
"""
import os
import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, redirect, render_template_string, request, url_for

import exit_nav
import note_store
import albert_settings

notes_bp = Blueprint("notes", __name__, url_prefix="/notes")
CFG = {"db": albert_settings.hippo_db(), "user": None, "host": None, "pgport": None}


# ------------------------------------------------------------------ db plumbing
def connect():
    kw = {"dbname": CFG["db"], "row_factory": dict_row}
    if CFG["user"]:
        kw["user"] = CFG["user"]
    if CFG["host"]:
        kw["host"] = CFG["host"]
    if CFG["pgport"]:
        kw["port"] = CFG["pgport"]
    return psycopg.connect(**kw)


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Notes</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f6f4f;
        --warn:#8a5a00; --err:#8a2020; --mut:#6b6a64; --chipbg:#eef2f7; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:960px; margin:22px auto 56px; padding:0 20px; }
.nav { display:flex; gap:8px; align-items:center; margin-bottom:18px; flex-wrap:wrap; }
.nav a { text-decoration:none; color:var(--mut); font-weight:600; padding:6px 10px;
         border-radius:7px; }
.nav a.on { background:#fff; border:1px solid var(--line); color:var(--ink); }
.nav .sp { flex:1; }
h1 { font-size:20px; margin:0 0 2px; } .sub { color:var(--mut); margin:0 0 14px; font-size:13px; }
.card { background:#fff; border:1px solid var(--line); border-radius:10px;
        padding:16px 18px; margin-bottom:16px; }
.card h2 { font-size:12px; text-transform:uppercase; letter-spacing:.07em;
           color:var(--mut); margin:0 0 12px; font-weight:700; }
.banner { border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin-bottom:14px; }
.banner.ok { border-color:#bcd9c8; background:#eef7f1; }
.banner.err { border-color:#e0b8b8; background:#faeeee; color:var(--err); }
label { display:block; font-size:12px; color:var(--mut); margin:8px 0 3px;
        text-transform:uppercase; letter-spacing:.4px; }
input[type=text], input[type=search], textarea, select { width:100%; padding:7px 9px;
        border:1px solid var(--line); border-radius:6px; font:inherit; background:#fff; }
textarea { min-height:120px; resize:vertical; }
textarea.aka { min-height:0; height:62px; }
.note .aka { font-size:13px; color:var(--mut); margin-top:2px; }
.grid { display:grid; grid-template-columns:2fr 1fr; gap:0 18px; }
.btn { padding:8px 14px; border-radius:7px; border:1px solid var(--line);
       background:#fff; font:inherit; cursor:pointer; text-decoration:none; color:var(--ink);
       display:inline-block; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.sm { padding:5px 10px; font-size:13px; }
.btn.danger { color:var(--err); border-color:#e0b8b8; }
.row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
.small { font-size:13px; color:var(--mut); }
.mono { font-family:ui-monospace,Menlo,monospace; font-size:13px; }
.chip { display:inline-block; font-size:11px; font-weight:700; padding:2px 8px;
        border-radius:99px; background:var(--chipbg); color:#3a5673; }
.chip.soon { background:#fff4e0; color:var(--warn); }
.chip.sim { background:#eaf6ee; color:#2c7a4d; }
.note { border-top:1px solid #f0eee7; padding:12px 0; }
.note:first-of-type { border-top:0; padding-top:4px; }
.note .t { font-weight:700; text-decoration:none; color:var(--ink); font-size:16px; }
.note .t:hover { color:var(--accent); }
.note .b { white-space:pre-wrap; margin-top:4px; max-height:120px; overflow:hidden;
           position:relative; }
.note .b.fade:after { content:""; position:absolute; left:0; right:0; bottom:0; height:36px;
           background:linear-gradient(rgba(255,255,255,0),#fff); }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:12px; }
@media (max-width:640px) {
  .wrap { margin:12px auto 40px; padding:0 12px; }
  .nav .sp { display:none; }
  .grid { grid-template-columns:1fr; }
  .btns .btn { flex:1 1 auto; text-align:center; min-height:44px; }
}
</style></head><body><div class=wrap>
<div class=nav>
  <a href="{{ url_for('.index') }}" class="{{ 'on' if tab=='list' }}">Notes</a>
  <a href="{{ url_for('.index', order='date', upcoming=1) }}" class="{{ 'on' if tab=='upcoming' }}">Upcoming</a>
  <span class=sp></span>
  <a href="{{ url_for('home') }}">Hippocampus</a>
  <form method=post action="{{ url_for('.leave') }}" style="margin:0">
    <input type=hidden name=return_to value="{{ exit_to }}">
    <button class="btn sm danger" type=submit>Exit</button></form>
</div>
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
{{ body | safe }}
</div></body></html>"""


def page(body, tab="list", msg=None, msg_kind="ok"):
    default = "home" if tab in ("list", "upcoming") else "notes"
    exit_to = exit_nav.resolve_key(default, module="notes")
    return render_template_string(PAGE, body=body, tab=tab, msg=msg, msg_kind=msg_kind,
                                  exit_to=exit_to)


# ------------------------------------------------------------------------ list
LIST = """
<h1>Notes</h1>
<p class=sub>The catchall. Anything worth remembering that has no table of its own
&mdash; a phone number, a name, your current goals, the next appointment. Write the
<b>title like the question you'll ask later</b>; Ask searches these by meaning.
The date is optional and means whatever you want it to.</p>

<div class=card>
  <h2>Add a note</h2>
  <form method=post action="{{ url_for('.add') }}">
    <div class=grid>
      <div><label>title</label>
        <input type=text name=title required placeholder="e.g. Mike's phone number" autofocus></div>
      <div><label>date (optional)</label>
        <input type=text name=note_date class=mono placeholder="YYYY-MM-DD"></div>
    </div>
    <label>also known as (optional &mdash; other titles, one per line)</label>
    <textarea name=aliases class=aka placeholder="e.g. Mike's cell"></textarea>
    <label>body</label>
    <textarea name=body placeholder="The fact. Markdown is fine."></textarea>
    <div class=btns><button class="btn primary" type=submit>Add note</button></div>
  </form>
</div>

<div class=card>
  <form method=get action="{{ url_for('.index') }}" class=row>
    <input type=search name=q value="{{ q }}" placeholder="one word is enough: todo, weekly, list&hellip;" style="flex:1;min-width:200px">
    <select name=order style="width:auto" onchange="this.form.submit()">
      <option value=updated {{ 'selected' if order=='updated' }}>recently edited</option>
      <option value=date {{ 'selected' if order=='date' }}>by date</option>
      <option value=title {{ 'selected' if order=='title' }}>by title</option>
    </select>
    <label style="margin:0;display:flex;align-items:center;gap:6px;text-transform:none;font-size:13px">
      <input type=checkbox name=upcoming value=1 {{ 'checked' if upcoming }} onchange="this.form.submit()"> dated today or later</label>
    <button class="btn sm" type=submit>Search</button>
    {% if q %}<a class="btn sm" href="{{ url_for('.index', order=order) }}">clear</a>{% endif %}
  </form>
</div>

<div class=card>
  <h2>{{ notes|length }} note{{ '' if notes|length==1 else 's' }}{% if q %} matching &ldquo;{{ q }}&rdquo;{% endif %}</h2>
  {% if not notes %}
    <p class=small style="margin:0">{% if q %}Nothing close enough. Try other words, or clear the search.{% else %}No notes yet.{% endif %}</p>
  {% endif %}
  {% for n in notes %}
  <div class=note>
    <div class=row>
      <a class=t href="{{ url_for('.edit', note_id=n.note_id) }}">{{ n.title }}</a>
      {% if n.fuzzy %}<span class="chip sim">close spelling</span>
      {% elif n.word_match %}<span class="chip sim">word match</span>
      {% elif n.sim is defined %}<span class="chip sim">{{ '%.0f'|format(n.sim*100) }}% similar</span>{% endif %}
      {% if n.note_date %}<span class="chip{{ ' soon' if n.soon }}">{{ n.note_date }}</span>{% endif %}
      <span class=small>&middot; edited {{ n.updated_at.strftime('%Y-%m-%d') }}</span>
    </div>
    {% if n.aliases %}<div class=aka>also known as: {{ n.aliases|join(' · ') }}</div>{% endif %}
    {% if n.body %}<div class="b{{ ' fade' if n.body|length > 400 }}">{{ n.body }}</div>{% endif %}
  </div>
  {% endfor %}
</div>
"""


@notes_bp.get("/")
def index():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    q = (request.args.get("q") or "").strip()
    order = request.args.get("order") or "updated"
    if order not in ("updated", "date", "title"):
        order = "updated"
    upcoming = bool(request.args.get("upcoming"))
    import datetime
    today = datetime.date.today()
    with connect() as conn:
        if q:
            notes = note_store.search_notes(conn, q, k=25, min_sim=0.25)
            if upcoming:
                notes = [n for n in notes if n["note_date"] and n["note_date"] >= today]
        else:
            with conn.cursor() as cur:
                notes = [dict(r) for r in
                         note_store.list_notes(cur, order=order, upcoming_only=upcoming)]
    soon = today + datetime.timedelta(days=7)
    for n in notes:
        n["soon"] = bool(n["note_date"] and today <= n["note_date"] <= soon)
    tab = "upcoming" if (upcoming and order == "date" and not q) else "list"
    return page(render_template_string(LIST, notes=notes, q=q, order=order, upcoming=upcoming),
                tab=tab, msg=msg, msg_kind=kind)


@notes_bp.post("/add")
def add():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            note_store.add_note(cur, f.get("title"), f.get("body"), f.get("note_date"),
                                aliases=f.get("aliases") or "")
            conn.commit()
        return redirect(url_for(".index", msg=f"Added “{(f.get('title') or '').strip()}”.", kind="ok"))
    except psycopg.errors.UniqueViolation:
        return redirect(url_for(".index", q=(f.get("title") or "").strip(),
                                msg="A note with that title already exists — edit it instead.", kind="err"))
    except Exception as e:
        return redirect(url_for(".index", msg=f"Could not add note — {e}", kind="err"))


# ------------------------------------------------------------------------ edit
EDIT = """
<h1>Edit note</h1>
<p class=sub>Created {{ n.created_at.strftime('%Y-%m-%d %H:%M') }} &middot;
  last edited {{ n.updated_at.strftime('%Y-%m-%d %H:%M') }}. Saving re-embeds the note for search.</p>

<div class=card>
  <form method=post action="{{ url_for('.save', note_id=n.note_id) }}">
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <div class=grid>
      <div><label>title</label><input type=text name=title required value="{{ n.title }}"></div>
      <div><label>date (optional)</label>
        <input type=text name=note_date class=mono placeholder="YYYY-MM-DD" value="{{ n.note_date or '' }}"></div>
    </div>
    <label>also known as (optional &mdash; other titles, one per line)</label>
    <textarea name=aliases class=aka placeholder="another name Albert should find this note by">{{ (n.aliases or [])|join('\n') }}</textarea>
    <p class=small style="margin:2px 0 0">Albert finds and opens this note by its title or any of these.</p>
    <label>body</label>
    <textarea name=body style="min-height:220px">{{ n.body }}</textarea>
    <div class=btns>
      <button class="btn primary" type=submit>Save</button>
      <a class=btn href="{{ url_for('.index', **return_kw) }}">Back to notes</a>
    </div>
  </form>
</div>

<div class=card>
  <h2>Delete</h2>
  <form method=post action="{{ url_for('.delete', note_id=n.note_id) }}"
        onsubmit="return confirm('Delete “{{ n.title|e }}”? This cannot be undone.')" class=row>
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <span class=small style="flex:1">Removes the note permanently. Nothing else references it.</span>
    <button class="btn danger" type=submit>Delete note</button>
  </form>
</div>
"""


@notes_bp.get("/<int:note_id>")
def edit(note_id):
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    exit_to = exit_nav.resolve_key("notes", module="notes")
    return_kw = exit_nav.keep(exit_to)
    with connect() as conn, conn.cursor() as cur:
        n = note_store.get_note(cur, note_id)
    if not n:
        return redirect(url_for(".index", msg="That note no longer exists.", kind="err", **return_kw))
    return page(render_template_string(EDIT, n=n, exit_to=exit_to, return_kw=return_kw),
                tab="", msg=msg, msg_kind=kind)


@notes_bp.post("/<int:note_id>/save")
def save(note_id):
    f = request.form
    rt = exit_nav.keep(exit_nav.key_from_request())
    try:
        with connect() as conn, conn.cursor() as cur:
            note_store.update_note(cur, note_id, f.get("title"), f.get("body"), f.get("note_date"),
                                   aliases=f.get("aliases") if "aliases" in f else None)
            conn.commit()
        return redirect(url_for(".edit", note_id=note_id, msg="Saved.", kind="ok", **rt))
    except psycopg.errors.UniqueViolation:
        return redirect(url_for(".edit", note_id=note_id,
                                msg="Another note already has that title.", kind="err", **rt))
    except Exception as e:
        return redirect(url_for(".edit", note_id=note_id, msg=f"Could not save — {e}", kind="err", **rt))


@notes_bp.post("/<int:note_id>/delete")
def delete(note_id):
    rt = exit_nav.keep(exit_nav.key_from_request())
    try:
        with connect() as conn, conn.cursor() as cur:
            n = note_store.get_note(cur, note_id)
            note_store.delete_note(cur, note_id)
            conn.commit()
        title = n["title"] if n else f"#{note_id}"
        return redirect(url_for(".index", msg=f"Deleted “{title}”.", kind="ok", **rt))
    except Exception as e:
        return redirect(url_for(".index", msg=f"Could not delete — {e}", kind="err", **rt))


@notes_bp.post("/exit")
def leave():
    """Return to the caller or the Notes list. Never stops the server."""
    return exit_nav.leave_redirect("home", module="notes")
