#!/usr/bin/env python3
"""Blueprint: workouts (was standalone workout_ui.py on its own port).
Mounted at /workouts on the merged Hippocampus app.
"""
import argparse
import datetime
import os
import threading
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, redirect, render_template_string, request, url_for

import exit_nav
import patient_store
import workout_store
import albert_settings

workouts_bp = Blueprint("workouts", __name__, url_prefix="/workouts")
CFG = {"db": albert_settings.hippo_db(), "user": None, "host": None, "pgport": None, "home_url": None}


def connect():
    kw = {"dbname": CFG["db"], "row_factory": dict_row}
    if CFG["user"]:
        kw["user"] = CFG["user"]
    if CFG["host"]:
        kw["host"] = CFG["host"]
    if CFG["pgport"]:
        kw["port"] = CFG["pgport"]
    return psycopg.connect(**kw)


@workouts_bp.after_request
def _no_store(resp):
    """Workout pages are live data: never let a browser or the Tailscale proxy
    show yesterday's calendar or a stale log screen."""
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


@workouts_bp.app_template_filter("fmtw")
def _fmtw(w):
    """100.0 -> '100', 102.5 -> '102.5', None -> ''."""
    return workout_store.fmt_weight(w) or ""


def _iso(d):
    return d.isoformat() if d is not None else ""


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Workout database</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f4f6f;
        --err:#8a2020; --mut:#6b6a64; --chipbg:#eef2f7; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:1080px; margin:22px auto 56px; padding:0 20px; }
.wrap.wide { max-width:1180px; }
.nav { display:flex; gap:8px; align-items:center; margin-bottom:18px; flex-wrap:wrap; }
.nav a { text-decoration:none; color:var(--mut); font-weight:600; padding:8px 12px;
         border-radius:7px; }
.nav a.on { background:#fff; border:1px solid var(--line); color:var(--ink); }
.nav .sp { flex:1; min-width:8px; }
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
input[type=text], textarea, select { width:100%; padding:7px 9px; border:1px solid var(--line);
        border-radius:6px; font:inherit; background:#fff; }
textarea { min-height:52px; resize:vertical; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:0 14px; }
.grid4 { display:grid; grid-template-columns:1fr 1fr 1fr 1fr; gap:0 12px; }
table { width:100%; border-collapse:collapse; margin-top:4px; }
th { text-align:left; font-size:11px; color:var(--mut); text-transform:uppercase;
     letter-spacing:.4px; padding:5px 6px; border-bottom:1px solid var(--line); }
td { padding:6px 6px; vertical-align:top; border-bottom:1px solid #f0eee7; }
td input, td select { padding:5px 7px; }
.mono { font-family:ui-monospace,Menlo,monospace; font-size:13px; }
.chip { display:inline-block; font-size:11px; font-weight:700; padding:2px 8px;
        border-radius:99px; background:var(--chipbg); color:#3a5673; }
.btn { padding:8px 14px; border-radius:7px; border:1px solid var(--line);
       background:#fff; font:inherit; cursor:pointer; text-decoration:none; color:var(--ink);
       display:inline-block; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.sm { padding:5px 10px; font-size:13px; }
.btn.danger { color:var(--err); border-color:#e0b8b8; }
.row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:4px; }
.small { font-size:13px; color:var(--mut); }
table.sets { width:auto; margin:0 0 4px; }
table.sets td { border:0; padding:2px 4px; }
table.sets td.setno { color:var(--mut); font-size:12px; width:1.6em; text-align:right; }
table.sets input[type=text] { width:5.5em; padding:5px 6px; }
.sug { color:var(--mut); font-size:13px; }
.calwrap { overflow-x:auto; -webkit-overflow-scrolling:touch; margin:0 -4px;
           padding-bottom:4px; }
table.cal { width:max-content; min-width:100%; border-collapse:collapse; margin:0; }
table.cal th, table.cal td { text-align:center; padding:8px 6px; vertical-align:middle;
  border-bottom:1px solid #f0eee7; border-right:1px solid #f4f2eb; }
table.cal th.routine, table.cal td.routine { text-align:left; position:sticky; left:0;
  background:#fff; min-width:120px; max-width:180px; z-index:1; border-right:1px solid var(--line);
  box-shadow:2px 0 0 rgba(0,0,0,.04); }
table.cal th.day { font-size:10px; text-transform:none; letter-spacing:0; min-width:48px;
  color:var(--mut); font-weight:600; line-height:1.25; }
table.cal th.day .d { display:block; font-size:13px; color:var(--ink); font-weight:700; }
table.cal th.day.today, table.cal td.today { background:#eef2f7; }
table.cal th.day.today { color:var(--accent); }
table.cal input[type=checkbox] { width:22px; height:22px; accent-color:var(--accent);
  cursor:pointer; }
table.cal td.off { background:#f7f6f2; }
table.cal td.off input { visibility:hidden; }
table.cal a.daylink { display:block; color:inherit; text-decoration:none; padding:2px 0; }
table.cal th.day.logged .d { color:var(--accent); }
table.cal .dot { display:block; color:var(--accent); font-size:14px; line-height:.6; }
table.cal a.routinelink { color:var(--accent); font-weight:700; text-decoration:none; }
table.cal a.cellroutine { display:block; margin-top:4px; padding:4px 2px; font-size:11px; line-height:1.15;
  color:var(--accent); font-weight:600; text-decoration:underline; border-radius:5px; }
table.cal a.cellroutine:active { background:var(--chipbg); }
/* status box: blank = no sets that day; white check on green = sets saved. Not an input. */
table.cal .setbox { display:inline-block; width:22px; height:22px; box-sizing:border-box; border:2px solid #b9b6ab;
  border-radius:5px; background:#fff; vertical-align:middle; color:#fff; font-size:15px; font-weight:800;
  line-height:18px; text-align:center; user-select:none; }
table.cal .setbox.done { background:#1e9e4a; border-color:#1e9e4a; }
@media (max-width:640px) {
  .wrap { margin:12px auto 40px; padding:0 12px; }
  .nav { gap:4px; }
  .nav a { padding:8px 10px; font-size:14px; }
  .nav .sp { display:none; }
  .grid, .grid3, .grid4 { grid-template-columns:1fr; }
  h1 { font-size:18px; }
  .card { padding:12px 14px; }
  table.cal th.routine, table.cal td.routine { min-width:96px; max-width:130px; font-size:13px; }
  table.cal th.day { min-width:44px; }
  table.cal .setbox { width:24px; height:24px; line-height:20px; }
  table.cal a.cellroutine { padding:9px 2px; margin-top:2px; }
  .btns .btn { flex:1 1 auto; text-align:center; min-height:44px; }
}
</style></head><body><div class="wrap{{ ' wide' if tab=='calendar' else '' }}">
<div class=nav>
  <a href="{{ url_for('.log') }}" class="{{ 'on' if tab=='log' }}">Log</a>
  <a href="{{ url_for('.calendar') }}" class="{{ 'on' if tab=='calendar' }}">Calendar</a>
  <a href="{{ url_for('.routines') }}" class="{{ 'on' if tab=='routines' }}">Routines</a>
  <a href="{{ url_for('.exercises') }}" class="{{ 'on' if tab=='exercises' }}">Exercises</a>
  <span class=sp></span>
  <a href="{{ url_for('home') }}">Hippocampus</a>
  <form method=post action="{{ url_for('.leave') }}" style="margin:0">
    <input type=hidden name=return_to value="{{ exit_to }}">
    <button class="btn sm danger" type=submit>Exit</button></form>
</div>
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
{{ body | safe }}
</div></body></html>"""


def page(body, tab="", msg=None, msg_kind="ok", exit_default=None):
    if exit_default is None:
        exit_default = "home" if tab == "log" else "workouts"
    exit_to = exit_nav.resolve_key(exit_default, module="workouts")
    return render_template_string(PAGE, body=body, tab=tab, msg=msg, msg_kind=msg_kind,
                                  home_url=CFG.get("home_url"), exit_to=exit_to)


# ------------------------------------------------------------------ exercises
EXERCISES = """
<h1>Exercises</h1>
<p class=sub>Masterlist of exercises. Routines pick from this list; suggested
reps, sets, weight, and notes travel with the exercise into every routine and log.</p>

<div class=card>
  <h2>{{ exercises|length }} exercise(s)</h2>
  {% for e in exercises %}
  <form method=post action="{{ url_for('.exercise_save') }}"
        style="border-bottom:1px solid #f0eee7;padding:10px 0">
    <input type=hidden name=exercise_id value="{{ e.exercise_id }}">
    <div class=grid>
      <div><label>name</label><input type=text name=name value="{{ e.name or '' }}"></div>
      <div><label>suggested weight</label>
        <input type=text name=suggested_weight value="{{ e.suggested_weight or '' }}"></div>
    </div>
    <div class=grid>
      <div><label>suggested reps</label>
        <input type=text name=suggested_reps value="{{ e.suggested_reps or '' }}"></div>
      <div><label>suggested sets</label>
        <input type=text name=suggested_sets value="{{ e.suggested_sets or '' }}"></div>
    </div>
    <label>notes</label>
    <textarea name=notes>{{ e.notes or '' }}</textarea>
    <div class=row style="margin-top:8px">
      <button class="btn primary sm" type=submit>Save</button>
      <button class="btn sm danger" formaction="{{ url_for('.exercise_delete') }}"
              formmethod=post type=submit
              onclick="return confirm('Delete this exercise?')">Delete</button>
      <span class=small>{{ e.routine_count }} routine{{ '' if e.routine_count==1 else 's' }}</span>
    </div>
  </form>
  {% endfor %}
  {% if not exercises %}<p class=small>No exercises yet &mdash; add the first one below.</p>{% endif %}
</div>

<div class=card>
  <h2>Add an exercise</h2>
  <form method=post action="{{ url_for('.exercise_add') }}">
    <div class=grid>
      <div><label>name (required)</label><input type=text name=name required></div>
      <div><label>suggested weight</label><input type=text name=suggested_weight></div>
    </div>
    <div class=grid>
      <div><label>suggested reps</label><input type=text name=suggested_reps placeholder="8-12"></div>
      <div><label>suggested sets</label><input type=text name=suggested_sets placeholder="3"></div>
    </div>
    <label>notes</label><textarea name=notes></textarea>
    <div style="margin-top:10px"><button class="btn primary" type=submit>Add exercise</button></div>
  </form>
</div>
"""


@workouts_bp.get("/exercises")
def exercises():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    with connect() as conn, conn.cursor() as cur:
        rows = workout_store.list_exercises(cur)
    return page(render_template_string(EXERCISES, exercises=rows),
                tab="exercises", msg=msg, msg_kind=kind)


@workouts_bp.post("/exercise/add")
def exercise_add():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.add_exercise(
                cur, f.get("name"), f.get("suggested_reps"), f.get("suggested_sets"),
                f.get("suggested_weight"), f.get("notes"))
            conn.commit()
        return redirect(url_for(".exercises",
                                msg=f"Added {(f.get('name') or '').strip()}.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".exercises", msg=f"Could not add — {e}", kind="err"))


@workouts_bp.post("/exercise/save")
def exercise_save():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.update_exercise(
                cur, int(f["exercise_id"]), f.get("name"), f.get("suggested_reps"),
                f.get("suggested_sets"), f.get("suggested_weight"), f.get("notes"))
            conn.commit()
        return redirect(url_for(".exercises",
                                msg=f"Saved {(f.get('name') or '').strip()}.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".exercises", msg=f"Could not save — {e}", kind="err"))


@workouts_bp.post("/exercise/delete")
def exercise_delete():
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.delete_exercise(cur, int(request.form["exercise_id"]))
            conn.commit()
        return redirect(url_for(".exercises", msg="Exercise deleted.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".exercises", msg=f"Could not delete — {e}", kind="err"))


# ------------------------------------------------------------------- routines
ROUTINES = """
<h1>Routines</h1>
<p class=sub>A routine is a named plan of exercises. Suggested reps, sets, weight,
and notes come from the exercise masterlist. Open a routine to edit its list.</p>

<div class=card>
  <h2>{{ routines|length }} routine(s)</h2>
  <table>
    <thead><tr><th>name</th><th>start</th><th>end</th><th>exercises</th><th></th></tr></thead>
    <tbody>
    {% for r in routines %}
      <tr>
        <td>{{ r.name }}</td>
        <td class=mono>{{ r.start_date or '—' }}</td>
        <td class=mono>{{ r.end_date or '—' }}</td>
        <td>{{ r.exercise_count }}</td>
        <td><a class="btn sm" href="{{ url_for('.routine', routine_id=r.routine_id) }}">Open</a></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% if not routines %}<p class=small>No routines yet &mdash; create one below.</p>{% endif %}
</div>

<div class=card>
  <h2>New routine</h2>
  <form method=post action="{{ url_for('.routine_add') }}">
    <label>name (required)</label><input type=text name=name required>
    <div class=grid>
      <div><label>start date (optional)</label>
        <input type=text name=start_date placeholder="YYYY-MM-DD"></div>
      <div><label>end date (optional)</label>
        <input type=text name=end_date placeholder="YYYY-MM-DD"></div>
    </div>
    <div style="margin-top:10px"><button class="btn primary" type=submit>Create routine</button></div>
  </form>
</div>
"""

ROUTINE = """
<h1>Routine &mdash; {{ r.name }}</h1>
<p class=sub><a href="{{ url_for('.routines') }}">&larr; back to routines</a></p>

<div class=card>
  <h2>Routine</h2>
  <form method=post action="{{ url_for('.routine_save', routine_id=r.routine_id) }}">
    <label>name</label><input type=text name=name value="{{ r.name }}">
    <div class=grid>
      <div><label>start date</label>
        <input type=text name=start_date value="{{ r.start_date }}" placeholder="YYYY-MM-DD"></div>
      <div><label>end date</label>
        <input type=text name=end_date value="{{ r.end_date }}" placeholder="YYYY-MM-DD"></div>
    </div>
    <div class=row style="margin-top:10px">
      <button class="btn primary" type=submit>Save routine</button>
    </div>
  </form>
</div>

<div class=card>
  <h2>{{ items|length }} exercise(s) in this routine</h2>
  <table>
    <thead><tr>
      <th>exercise</th><th>sug. reps</th><th>sug. sets</th><th>sug. weight</th>
      <th>notes</th><th></th>
    </tr></thead>
    <tbody>
    {% for x in items %}
      <tr>
        <td>{{ x.name }}</td>
        <td class=sug>{{ x.suggested_reps or '—' }}</td>
        <td class=sug>{{ x.suggested_sets or '—' }}</td>
        <td class=sug>{{ x.suggested_weight or '—' }}</td>
        <td class=small>{{ x.notes or '—' }}</td>
        <td><form method=post
              action="{{ url_for('.routine_remove_exercise', routine_id=r.routine_id) }}"
              style="margin:0"
              onsubmit="return confirm('Remove this exercise from the routine?')">
              <input type=hidden name=routine_exercise_id value="{{ x.routine_exercise_id }}">
              <button class="btn sm danger" type=submit>Remove</button></form></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% if not items %}<p class=small>No exercises yet &mdash; add one below.</p>{% endif %}

  <form method=post action="{{ url_for('.routine_add_exercise', routine_id=r.routine_id) }}"
        style="margin-top:14px" class=row>
    <select name=exercise_id required style="width:auto;min-width:220px">
      <option value="">— choose exercise —</option>
      {% for eid, name in choices %}
      <option value="{{ eid }}">{{ name }}</option>
      {% endfor %}
    </select>
    <button class="btn primary sm" type=submit>Add to routine</button>
  </form>
</div>

<div class=card>
  <form method=post action="{{ url_for('.routine_delete', routine_id=r.routine_id) }}"
        onsubmit="return confirm('Delete this routine?')">
    <button class="btn danger" type=submit>Delete routine</button>
    <span class=small>Only if it has no workout logs.</span>
  </form>
</div>
"""


@workouts_bp.get("/routines")
def routines():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    with connect() as conn, conn.cursor() as cur:
        rows = workout_store.list_routines(cur)
        for r in rows:
            r["start_date"] = _iso(r["start_date"])
            r["end_date"] = _iso(r["end_date"])
    return page(render_template_string(ROUTINES, routines=rows),
                tab="routines", msg=msg, msg_kind=kind)


@workouts_bp.post("/routine/add")
def routine_add():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            rid = workout_store.add_routine(
                cur, f.get("name"), f.get("start_date"), f.get("end_date"))
            conn.commit()
        return redirect(url_for(".routine", routine_id=rid, msg="Routine created.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".routines", msg=f"Could not create — {e}", kind="err"))


def _render_routine(routine_id, msg=None, kind="ok"):
    with connect() as conn, conn.cursor() as cur:
        r = workout_store.get_routine(cur, routine_id)
        if r is None:
            return None
        r["start_date"] = _iso(r["start_date"])
        r["end_date"] = _iso(r["end_date"])
        items = workout_store.list_routine_exercises(cur, routine_id)
        choices = workout_store.exercise_choices(cur)
    return page(render_template_string(ROUTINE, r=r, items=items, choices=choices),
                tab="routines", msg=msg, msg_kind=kind)


@workouts_bp.get("/routine/<int:routine_id>")
def routine(routine_id):
    body = _render_routine(routine_id, request.args.get("msg"),
                           request.args.get("kind", "ok"))
    return body if body is not None else redirect(url_for(".routines"))


@workouts_bp.post("/routine/<int:routine_id>/save")
def routine_save(routine_id):
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.update_routine(
                cur, routine_id, f.get("name"), f.get("start_date"), f.get("end_date"))
            conn.commit()
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg="Routine saved.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg=f"Could not save — {e}", kind="err"))


@workouts_bp.post("/routine/<int:routine_id>/delete")
def routine_delete(routine_id):
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.delete_routine(cur, routine_id)
            conn.commit()
        return redirect(url_for(".routines", msg="Routine deleted.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg=f"Could not delete — {e}", kind="err"))


@workouts_bp.post("/routine/<int:routine_id>/exercise/add")
def routine_add_exercise(routine_id):
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.add_exercise_to_routine(
                cur, routine_id, request.form.get("exercise_id"))
            conn.commit()
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg="Exercise added.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg=f"Could not add — {e}", kind="err"))


@workouts_bp.post("/routine/<int:routine_id>/exercise/remove")
def routine_remove_exercise(routine_id):
    try:
        with connect() as conn, conn.cursor() as cur:
            workout_store.remove_exercise_from_routine(
                cur, int(request.form["routine_exercise_id"]))
            conn.commit()
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg="Exercise removed.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".routine", routine_id=routine_id,
                                msg=f"Could not remove — {e}", kind="err"))


# ------------------------------------------------------------------------ log
SETS_JS = """
<script>
function addSet(key){
  const tb=document.getElementById('sets_'+key); const n=tb.rows.length;
  const tr=tb.insertRow(); tr.innerHTML='<td class=setno>'+(n+1)+'</td>'
    +'<td><input type=text inputmode=decimal name="w_'+key+'_'+n+'" placeholder="weight"></td>'
    +'<td><input type=text inputmode=numeric name="r_'+key+'_'+n+'" placeholder="reps"></td>';
  document.getElementById('setcount_'+key).value=n+1; tr.cells[1].firstChild.focus();
}
</script>
"""

LOG = """
<h1>Workout log</h1>
<p class=sub>Pick a date, patient, and routine. The routine's exercises appear below
with suggested values; enter each set's weight and reps (blank rows are ignored),
then <b>Save</b>. <b>Exit without Save</b> leaves without writing this session.
Sets can also be spoken to Albert one at a time as you go.</p>

<div class=card>
  <h2>Session</h2>
  <form method=get action="{{ url_for('.log') }}" id=pick>
    <div class=grid3>
      <div><label>date (YYYY-MM-DD)</label>
        <input type=text name=workout_date value="{{ workout_date }}" required></div>
      <div><label>patient</label>
        <select name=patient_id required onchange="this.form.submit()">
          <option value="">— choose —</option>
          {% for p in patients %}
          <option value="{{ p.patient_id }}" {{ 'selected' if patient_id==p.patient_id }}>
            {{ p.first_name }} {{ p.last_name }}</option>
          {% endfor %}
        </select></div>
      <div><label>routine</label>
        <select name=routine_id required onchange="this.form.submit()">
          <option value="">— choose —</option>
          {% for rid, name in routines %}
          <option value="{{ rid }}" {{ 'selected' if routine_id==rid }}>{{ name }}</option>
          {% endfor %}
        </select></div>
    </div>
    <div style="margin-top:10px">
      <button class="btn sm" type=submit>Load routine</button>
    </div>
  </form>
</div>

{% if items %}
<form method=post action="{{ url_for('.log_save') }}">
  <input type=hidden name=workout_date value="{{ workout_date }}">
  <input type=hidden name=patient_id value="{{ patient_id }}">
  <input type=hidden name=routine_id value="{{ routine_id }}">
  <div class=card>
    <h2>{{ routine_name }} &mdash; {{ items|length }} exercise(s)
      <span style="float:right;font-weight:400;text-transform:none">weight in
        <select name=unit style="width:auto"><option value=lb>lb</option><option value=kg>kg</option></select></span></h2>
    <table>
      <thead><tr>
        <th>exercise</th>
        <th>suggested</th>
        <th>sets (weight &times; reps)</th>
        <th>notes</th>
      </tr></thead>
      <tbody>
      {% for x in items %}
        {% set i = loop.index0 %}
        {% set nsets = (x.suggested_sets|string).strip() %}
        {% set nsets = nsets|int if nsets.isdigit() and nsets|int > 0 else 3 %}
        <tr>
          <td>{{ x.name }}
            <input type=hidden name="exercise_id_{{ i }}" value="{{ x.exercise_id }}">
            <input type=hidden name="suggested_reps_{{ i }}" value="{{ x.suggested_reps or '' }}">
            <input type=hidden name="suggested_sets_{{ i }}" value="{{ x.suggested_sets or '' }}">
            <input type=hidden name="suggested_weight_{{ i }}" value="{{ x.suggested_weight or '' }}">
          </td>
          <td class=sug>{{ x.suggested_sets or '—' }} &times; {{ x.suggested_reps or '—' }}
            @ {{ x.suggested_weight or '—' }}</td>
          <td>
            <table class=sets><tbody id="sets_{{ i }}">
            {% for j in range(nsets) %}
              <tr><td class=setno>{{ j + 1 }}</td>
                <td><input type=text inputmode=decimal name="w_{{ i }}_{{ j }}" placeholder="weight"></td>
                <td><input type=text inputmode=numeric name="r_{{ i }}_{{ j }}" placeholder="reps"></td></tr>
            {% endfor %}
            </tbody></table>
            <input type=hidden id="setcount_{{ i }}" name="setcount_{{ i }}" value="{{ nsets }}">
            <button type=button class="btn sm" onclick="addSet('{{ i }}')">+ set</button>
          </td>
          <td><input type=text name="notes_{{ i }}" value="{{ x.notes or '' }}"></td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <input type=hidden name=count value="{{ items|length }}">
  </div>
  <div class="card btns">
    <button class="btn primary" type=submit>Save</button>
    <a class="btn danger" href="{{ url_for('.log') }}">Exit without Save</a>
  </div>
</form>
{% elif routine_id %}
<div class=card><p class=small style="margin:0">That routine has no exercises yet.
  Add some on the Routines screen.</p></div>
{% endif %}

{% if recent %}
<div class=card>
  <h2>Recent logs</h2>
  <table>
    <thead><tr><th>date</th><th>patient</th><th>routine</th><th>exercises</th><th></th></tr></thead>
    <tbody>
    {% for w in recent %}
      <tr>
        <td class=mono>{{ w.workout_date }}</td>
        <td>{{ w.first_name }} {{ w.last_name }}</td>
        <td>{{ w.routine_name }}</td>
        <td>{{ w.entry_count }}</td>
        <td><a class="btn sm" href="{{ url_for('.log_view', log_id=w.log_id) }}">View</a></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
{% endif %}
"""

LOG_VIEW = """
<h1>Logged workout &mdash; {{ w.workout_date }}</h1>
<p class=sub>{{ w.first_name }} {{ w.last_name }} &middot; {{ w.routine_name }}
  &nbsp; <a href="{{ url_for('.log') }}">&larr; back to log</a></p>

<form method=post action="{{ url_for('.log_sets_save', log_id=w.log_id) }}">
<div class=card>
  <h2>Sets
    <span style="float:right;font-weight:400;text-transform:none">weight in
      <select name=unit style="width:auto"><option value=lb {{ 'selected' if unit=='lb' }}>lb</option>
        <option value=kg {{ 'selected' if unit=='kg' }}>kg</option></select></span></h2>
  <table>
    <thead><tr><th>exercise</th><th>suggested</th><th>sets (weight &times; reps)</th><th>notes</th></tr></thead>
    <tbody>
    {% for e in entries %}
      {% set k = 'e' ~ e.entry_id %}
      {% set have = sets.get(e.entry_id, []) %}
      <tr>
        <td>{{ e.exercise_name }}
          {% if not have and e.actual_sets %}
            <div class=small>logged as text: {{ e.actual_sets }} &times; {{ e.actual_reps or '—' }} @ {{ e.actual_weight or '—' }}</div>
          {% endif %}</td>
        <td class=sug>{{ e.suggested_sets or '—' }} &times; {{ e.suggested_reps or '—' }} @ {{ e.suggested_weight or '—' }}</td>
        <td>
          <table class=sets><tbody id="sets_{{ k }}">
          {% for s in have %}
            <tr><td class=setno>{{ s.set_no }}</td>
              <td><input type=text inputmode=decimal name="w_{{ k }}_{{ loop.index0 }}" value="{{ s.weight|fmtw }}"></td>
              <td><input type=text inputmode=numeric name="r_{{ k }}_{{ loop.index0 }}" value="{{ s.reps if s.reps is not none else '' }}"></td></tr>
          {% endfor %}
            <tr><td class=setno>{{ have|length + 1 }}</td>
              <td><input type=text inputmode=decimal name="w_{{ k }}_{{ have|length }}" placeholder="weight"></td>
              <td><input type=text inputmode=numeric name="r_{{ k }}_{{ have|length }}" placeholder="reps"></td></tr>
          </tbody></table>
          <input type=hidden id="setcount_{{ k }}" name="setcount_{{ k }}" value="{{ have|length + 1 }}">
          <input type=hidden name="entry_ids" value="{{ e.entry_id }}">
          <button type=button class="btn sm" onclick="addSet('{{ k }}')">+ set</button>
        </td>
        <td><input type=text name="notes_{{ k }}" value="{{ e.notes or '' }}"></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  <div class=row style="margin-top:10px">
    <label style="margin:0">add exercise to this session</label>
    <select name=add_exercise_id style="width:auto;min-width:12em">
      <option value="">— none —</option>
      {% for xid, name in exercises %}<option value="{{ xid }}">{{ name }}</option>{% endfor %}
    </select>
  </div>
</div>
<div class="card btns">
  <button class="btn primary" type=submit>Save sets</button>
  <a class=btn href="{{ url_for('.log_view', log_id=w.log_id) }}">Discard edits</a>
  <button class="btn danger" formaction="{{ url_for('.log_delete', log_id=w.log_id) }}" formmethod=post
          type=submit onclick="return confirm('Delete this whole session?')">Delete session</button>
</div>
</form>
"""


@workouts_bp.get("/")
@workouts_bp.get("/log")
def log():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    workout_date = (request.args.get("workout_date") or "").strip() or datetime.date.today().isoformat()
    patient_id = request.args.get("patient_id")
    patient_id = int(patient_id) if (patient_id or "").isdigit() else None
    routine_id = request.args.get("routine_id")
    routine_id = int(routine_id) if (routine_id or "").isdigit() else None
    with connect() as conn, conn.cursor() as cur:
        patients = patient_store.list_patients(cur)
        routines = workout_store.routine_choices(cur)
        recent = workout_store.list_recent_logs(cur)
        for w in recent:
            w["workout_date"] = _iso(w["workout_date"])
        items, routine_name = [], ""
        if routine_id:
            r = workout_store.get_routine(cur, routine_id)
            routine_name = r["name"] if r else ""
            items = workout_store.list_routine_exercises(cur, routine_id)
    return page(render_template_string(
        LOG, patients=patients, routines=routines, recent=recent,
        workout_date=workout_date, patient_id=patient_id, routine_id=routine_id,
        items=items, routine_name=routine_name) + SETS_JS,
        tab="log", msg=msg, msg_kind=kind)


def _form_sets(f, key):
    """Rows w_<key>_<j> / r_<key>_<j>, j < setcount_<key>. Blank rows are skipped
    by the store."""
    try:
        n = int(f.get(f"setcount_{key}") or 0)
    except ValueError:
        n = 0
    unit = f.get("unit") or "lb"
    return [{"weight": f.get(f"w_{key}_{j}"), "reps": f.get(f"r_{key}_{j}"), "unit": unit}
            for j in range(n)]


@workouts_bp.post("/log/save")
def log_save():
    f = request.form
    try:
        count = int(f.get("count") or 0)
    except ValueError:
        count = 0
    entries = []
    for i in range(count):
        entries.append({
            "exercise_id": f.get(f"exercise_id_{i}"),
            "suggested_reps": f.get(f"suggested_reps_{i}"),
            "suggested_sets": f.get(f"suggested_sets_{i}"),
            "suggested_weight": f.get(f"suggested_weight_{i}"),
            "notes": f.get(f"notes_{i}"),
            "sets": _form_sets(f, i),
        })
    try:
        with connect() as conn, conn.cursor() as cur:
            lid = workout_store.save_workout_log(
                cur, f.get("patient_id"), f.get("routine_id"),
                f.get("workout_date"), entries)
            conn.commit()
        return redirect(url_for(".log_view", log_id=lid, msg="Workout saved.", kind="ok"))
    except Exception as e:
        return redirect(url_for(
            ".log", workout_date=f.get("workout_date"),
            patient_id=f.get("patient_id"), routine_id=f.get("routine_id"),
            msg=f"Could not save — {e}", kind="err"))


@workouts_bp.get("/log/<int:log_id>")
def log_view(log_id):
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    with connect() as conn, conn.cursor() as cur:
        w = workout_store.get_workout_log(cur, log_id)
        if w is None:
            return redirect(url_for(".log", msg="That log was not found.", kind="err"))
        w["workout_date"] = _iso(w["workout_date"])
        entries = workout_store.list_log_entries(cur, log_id)
        sets = workout_store.list_log_sets(cur, log_id)
        exercises = workout_store.exercise_choices(cur)
    unit = next((s[0]["weight_unit"] for s in sets.values() if s), "lb")
    return page(render_template_string(LOG_VIEW, w=w, entries=entries, sets=sets,
                                       exercises=exercises, unit=unit) + SETS_JS,
                tab="log", msg=msg, msg_kind=kind, exit_default="workouts")


@workouts_bp.post("/log/<int:log_id>/sets")
def log_sets_save(log_id):
    """Rewrite every entry's sets from the form; optionally add an exercise."""
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            if workout_store.get_workout_log(cur, log_id) is None:
                return redirect(url_for(".log", msg="That log was not found.", kind="err"))
            for eid in f.getlist("entry_ids"):
                key = f"e{eid}"
                workout_store.replace_entry_sets(cur, int(eid), _form_sets(f, key))
                cur.execute("UPDATE workout_log_entries SET notes = %s WHERE entry_id = %s",
                            (workout_store._n(f.get(f"notes_{key}")), int(eid)))
            add = f.get("add_exercise_id")
            if add and add.isdigit():
                workout_store.find_or_create_entry(cur, log_id, int(add))
            conn.commit()
        return redirect(url_for(".log_view", log_id=log_id, msg="Sets saved.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".log_view", log_id=log_id, msg=f"Could not save — {e}", kind="err"))


@workouts_bp.post("/log/<int:log_id>/delete")
def log_delete(log_id):
    with connect() as conn, conn.cursor() as cur:
        workout_store.delete_workout_log(cur, log_id)
        conn.commit()
    return redirect(url_for(".log", msg="Session deleted.", kind="ok"))



# ------------------------------------------------------------------ day screen
# 2026-11-22. Routine | Exercise | Date | Set | Reps | Weight | +, one row per
# set. Opened from the Calendar: a routine name (today) or a date (that day).
MANILA = ZoneInfo("Asia/Manila")


def _today():
    return datetime.datetime.now(MANILA).date()


DAY = """
<form method=post action="{{ url_for('.day_save') }}" id=dayform>
<input type=hidden name=patient_id value="{{ patient_id }}">
<input type=hidden name=workout_date value="{{ date_iso }}">
{% if routine %}<input type=hidden name=routine_id value="{{ routine.routine_id }}">{% endif %}
{% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
<div class="card daybar">
  <div class=row style="justify-content:space-between">
    <div><h1 style="margin:0">{{ routine.name if routine else 'Workout' }} &middot; {{ date_label }}</h1>
      <div class=small><a href="{{ url_for('.day', date=prev_iso, patient=patient_id, routine_id=routine.routine_id if routine else None, **keep) }}">&larr; {{ prev_label }}</a>
        &nbsp;&middot;&nbsp;<a href="{{ url_for('.calendar', patient=patient_id, **keep) }}">Calendar</a>
        &nbsp;&middot;&nbsp;<a href="{{ url_for('.day', date=next_iso, patient=patient_id, routine_id=routine.routine_id if routine else None, **keep) }}">{{ next_label }} &rarr;</a></div></div>
    {% if routine %}
    <div class=row>
      <select name=unit style="width:auto" aria-label="weight unit">
        <option value=lb {{ 'selected' if unit=='lb' }}>lb</option>
        <option value=kg {{ 'selected' if unit=='kg' }}>kg</option></select>
      <button class="btn primary" type=submit id=savebtn>Save</button>
    </div>
    {% endif %}
  </div>
  {% if others %}
  <div class=small style="margin-top:6px">Also logged this day:
    {% for o in others %}<a class=chip href="{{ url_for('.day', date=date_iso, patient=patient_id, routine_id=o.routine_id, **keep) }}">{{ o.routine_name }}{% if o.set_count %} &middot; {{ o.set_count }} set{{ '' if o.set_count==1 else 's' }}{% endif %}</a> {% endfor %}
  </div>
  {% endif %}
</div>

{% if routine %}
<div class="card daycard" style="padding:8px 6px">
  {% if not rows %}<p class=small style="margin:6px">This routine has no exercises yet. Add some on the Routines tab.</p>{% else %}
  <div class=daywrap>
  <table class=day>
    <thead><tr><th>Routine</th><th>Exercise</th><th>Date</th><th class=c>Set</th><th class=c>Reps</th><th class=c>Weight</th><th class=c>Add</th></tr></thead>
    <tbody id=dayrows>
    {% for x in rows %}{% for st in x.sets %}
      <tr data-ex="{{ x.exercise_id }}">
        <td class=rt>{{ routine.name }}</td>
        <td class=ex>{{ x.exercise_name }}<input type=hidden name=ex value="{{ x.exercise_id }}"></td>
        <td class=dt>{{ date_short }}</td>
        <td class="c setno">{{ st.set_no }}</td>
        <td class=c><input class=num type=text inputmode=numeric pattern="[0-9]*" name=reps aria-label="reps" value="{{ st.reps if st.reps is not none else '' }}"></td>
        <td class=c><input class=num type=text inputmode=decimal name=weight aria-label="weight" value="{{ st.weight|fmtw }}"></td>
        <td class="c act"><button type=button class="btn sm add" title="Add a set">+</button>{% if st.set_no > 1 %}<button type=button class="btn sm del" title="Remove this set">&times;</button>{% endif %}</td>
      </tr>
    {% endfor %}{% endfor %}
    </tbody>
  </table>
  </div>
  {% endif %}
</div>
{% endif %}
</form>

{% if not routine %}
<div class=card>
  <h2>{{ 'Nothing logged this day' if not logs else 'Log another routine' }} &mdash; pick a routine</h2>
  <div class=btns>
  {% for rid, name in routines %}
    <a class="btn" href="{{ url_for('.day', date=date_iso, patient=patient_id, routine_id=rid, **keep) }}">{{ name }}</a>
  {% endfor %}
  </div>
  {% if not routines %}<p class=small>No routines yet &mdash; add one on the Routines tab.</p>{% endif %}
</div>
{% elif routines|length > 1 %}
<div class=small style="margin:0 4px">Pick a different routine for this day:
  {% for rid, name in routines if rid != routine.routine_id %}<a href="{{ url_for('.day', date=date_iso, patient=patient_id, routine_id=rid, **keep) }}">{{ name }}</a>{{ ', ' if not loop.last }}{% endfor %}</div>
{% endif %}

<style>
.daybar { position:sticky; top:0; z-index:5; }
.daywrap { overflow-x:auto; -webkit-overflow-scrolling:touch; }
table.day { width:100%; border-collapse:collapse; }
table.day th, table.day td { padding:6px 5px; vertical-align:middle; }
table.day th.c, table.day td.c { text-align:center; }
table.day td.rt, table.day td.dt { color:var(--mut); font-size:13px; white-space:nowrap; }
table.day td.ex { font-weight:600; }
table.day tr.cont td.rt, table.day tr.cont td.ex, table.day tr.cont td.dt { color:#b9b6ac; font-weight:400; }
table.day td.setno { font-weight:700; width:2.6em; }
table.day input.num { width:4.6em; text-align:center; font-size:16px; padding:8px 4px; min-height:40px; }
table.day td.act { white-space:nowrap; }
table.day td.act .btn { min-width:40px; min-height:40px; font-size:18px; padding:4px 8px; margin:0 2px; }
table.day tr.newex td { border-top:2px solid var(--line); }
@media (max-width:640px) {
  .daycard { padding:6px 2px !important; }
  table.day th, table.day td { padding:4px 2px; font-size:12px; }
  table.day th { font-size:10px; letter-spacing:0; }
  table.day td.rt, table.day td.dt { font-size:11px; }
  table.day td.rt { white-space:normal; max-width:4.2em; line-height:1.15; word-break:break-word; }
  table.day td.ex { font-size:12.5px; line-height:1.2; max-width:6.5em; word-break:break-word; }
  table.day td.setno { width:1.4em; }
  table.day input.num { width:3.2em; padding:8px 2px; }
  table.day td.act .btn { min-width:34px; min-height:38px; font-size:17px; padding:2px 4px; margin:0 1px; }
}
</style>
<script>
(function(){
const tb=document.getElementById('dayrows'),form=document.getElementById('dayform');
if(!tb)return;
let dirty=false;
function paint(){let prev=null;const n={};
 for(const tr of tb.rows){const ex=tr.dataset.ex;n[ex]=(n[ex]||0)+1;
  tr.querySelector('.setno').textContent=n[ex];
  tr.classList.toggle('cont',ex===prev);tr.classList.toggle('newex',prev!==null&&ex!==prev);
  let del=tr.querySelector('.del');
  if(n[ex]>1&&!del){del=document.createElement('button');del.type='button';del.className='btn sm del';del.title='Remove this set';del.innerHTML='&times;';tr.querySelector('.act').appendChild(del)}
  if(n[ex]===1&&del)del.remove();
  prev=ex}}
tb.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;const tr=b.closest('tr');
 if(b.classList.contains('add')){let last=tr;while(last.nextElementSibling&&last.nextElementSibling.dataset.ex===tr.dataset.ex)last=last.nextElementSibling;
  const nr=tr.cloneNode(true);nr.querySelectorAll('input.num').forEach(i=>{i.value=''});
  last.after(nr);paint();dirty=true;nr.querySelector('input[name=reps]').focus()}
 else if(b.classList.contains('del')){tr.remove();paint();dirty=true}});
tb.addEventListener('input',()=>{dirty=true});
form.addEventListener('submit',()=>{dirty=false});
addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue=''}});
paint();
})();
</script>
"""


def _day_patient(cur, value):
    patients = patient_store.list_patients(cur)
    pid = int(value) if (str(value or "")).isdigit() else None
    if pid is None and patients:
        pid = patients[0]["patient_id"]
    return pid


@workouts_bp.get("/day")
def day():
    """One day's sets. ?date= (default today, Manila) &routine_id= &patient=."""
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    try:
        d = workout_store.parse_date(request.args.get("date")) or _today()
    except ValueError as e:
        d, msg, kind = _today(), str(e), "err"
    rid = request.args.get("routine_id")
    rid = int(rid) if (rid or "").isdigit() else None
    rt = exit_nav.keep(exit_nav.key_from_request())
    with connect() as conn, conn.cursor() as cur:
        pid = _day_patient(cur, request.args.get("patient"))
        if pid is None:
            return page('<div class=card><p class=small style="margin:0">Add a patient in Hippocampus first.</p></div>',
                        tab="calendar", exit_default="workouts")
        logs = workout_store.day_logs(cur, pid, d)
        if rid is None and logs:
            rid = logs[0]["routine_id"]           # the routine logged that day (the one with sets first)
        routine = workout_store.get_routine(cur, rid) if rid else None
        log_id, rows, unit = (workout_store.day_rows(cur, pid, rid, d) if routine else (None, [], "lb"))
        routines = workout_store.routine_choices(cur)
    others = [o for o in logs if not routine or o["routine_id"] != routine["routine_id"]]
    prev, nxt = d - datetime.timedelta(days=1), d + datetime.timedelta(days=1)
    body = render_template_string(
        DAY, patient_id=pid, routine=routine, rows=rows, unit=unit, logs=logs, others=others,
        routines=routines, date_iso=d.isoformat(), date_label=f"{d:%a %b} {d.day}, {d:%Y}",
        date_short=f"{d.month}/{d.day}", prev_iso=prev.isoformat(), next_iso=nxt.isoformat(),
        prev_label=f"{prev:%b} {prev.day}", next_label=f"{nxt:%b} {nxt.day}",
        exit_to=rt.get("return_to", ""), keep=rt)
    return page(body, tab="calendar", msg=msg, msg_kind=kind, exit_default="workouts")


@workouts_bp.post("/day/save")
def day_save():
    f = request.form
    rt = exit_nav.keep(exit_nav.key_from_request())
    exs, reps, wts = f.getlist("ex"), f.getlist("reps"), f.getlist("weight")
    rows = [{"exercise_id": e, "reps": reps[i] if i < len(reps) else "",
             "weight": wts[i] if i < len(wts) else ""} for i, e in enumerate(exs)]
    back = dict(date=f.get("workout_date"), patient=f.get("patient_id"), routine_id=f.get("routine_id"), **rt)
    try:
        with connect() as conn, conn.cursor() as cur:
            log_id, n = workout_store.save_day(cur, f.get("patient_id"), f.get("routine_id"),
                                               f.get("workout_date"), rows, f.get("unit") or "lb")
            conn.commit()
    except Exception as e:                                   # noqa: BLE001
        return redirect(url_for(".day", msg=f"Could not save — {e}", kind="err", **back))
    msg = (f"Saved — {n} set{'' if n == 1 else 's'}." if log_id else "Nothing to save yet — enter reps or weight first.")
    return redirect(url_for(".day", msg=msg, kind="ok" if log_id else "err", **back))

# ------------------------------------------------------------------- calendar
# 15 days centered on today. Rows = routines active today (with exercises).
# The box is a status mark only (2026-11-22): green check = sets saved for that
# routine that day, blank = none. Nothing on this page writes to the database.
CAL = """
<h1>Daily calendar</h1>
<p class=sub><b>Tap a routine name</b> (in a day, or on the left for today) to log its sets, or <b>tap a date</b> to see or
log that day's sets. A <b>green check</b> means sets are saved for that routine that day; a blank box means none.
The check comes only from saved sets &mdash; save sets on the log screen and it appears; remove them all and it clears.
Active routines for today &middot; {{ window_label }}.</p>

<div class=card>
  <form method=get action="{{ url_for('.calendar') }}" class=row>
    <label style="margin:0">patient</label>
    <select name=patient onchange="this.form.submit()" style="width:auto;min-width:10em">
      {% for p in patients %}
        <option value="{{ p.patient_id }}" {{ 'selected' if sel==p.patient_id }}>
          {{ p.first_name }} {{ p.last_name }}</option>
      {% endfor %}
    </select>
    <span class=small>Logs are saved for this patient. Routines shown are active on {{ today }}.</span>
  </form>
</div>

{% if not patients %}
<div class=card><p class=small style="margin:0">Add a patient in Hippocampus first.</p></div>
{% elif not routines %}
<div class=card><p class=small style="margin:0">No active routines with exercises today.
  Add a routine (and exercises) on the Routines tab, or check its start/end dates.</p></div>
{% else %}
  <div class=card>
    <h2>{{ routines|length }} active routine{{ '' if routines|length==1 else 's' }}</h2>
    <div class=calwrap>
    <table class=cal>
      <thead>
        <tr>
          <th class=routine>routine</th>
          {% for d in days %}
          <th class="day{{ ' today' if d.iso==today else '' }}{{ ' logged' if d.iso in logged else '' }}"><a class=daylink
              href="{{ url_for('.day', date=d.iso, patient=sel, return_to=exit_to or None) }}" title="Sets for {{ d.iso }}">{{ d.wd }}
            <span class=d>{{ d.n }}</span>{% if d.iso in logged %}<span class=dot>&bull;</span>{% endif %}</a></th>
          {% endfor %}
        </tr>
      </thead>
      <tbody>
      {% for r in routines %}
        <tr>
          <td class=routine><a class=routinelink href="{{ url_for('.day', date=today, patient=sel, routine_id=r.routine_id, return_to=exit_to or None) }}"
              title="Log sets for today">{{ r.name }}</a>
            <div class=small>{{ r.exercise_count }} exercise{{ '' if r.exercise_count==1 else 's' }}</div></td>
          {% for d in days %}
          <td class="{{ 'today' if d.iso==today else '' }}{{ ' off' if d.iso not in r.allowed else '' }}">
            {% if d.iso in r.allowed or d.iso in r.sets %}
            {% if d.iso in r.sets %}<span class="setbox done" role=img data-day="{{ d.iso }}"
                  aria-label="{{ r.name }} on {{ d.iso }}: sets saved" title="Sets saved">&#10003;</span>
            {% else %}<span class=setbox role=img data-day="{{ d.iso }}"
                  aria-label="{{ r.name }} on {{ d.iso }}: no sets" title="No sets"></span>{% endif %}
            <a class=cellroutine href="{{ url_for('.day', date=d.iso, patient=sel, routine_id=r.routine_id, return_to=exit_to or None) }}"
               title="Log {{ r.name }} sets for {{ d.iso }}">{{ r.name }}</a>
            {% endif %}
          </td>
          {% endfor %}
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
  </div>
  <form method=post action="{{ url_for('.leave') }}" class="card btns">
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <button class="btn danger" type=submit>Exit</button>
  </form>
{% endif %}
"""


def _calendar_days(center=None):
    """15 dates centered on center (default today): day-7 .. day+7."""
    center = center or _today()
    days = []
    for i in range(-7, 8):
        d = center + datetime.timedelta(days=i)
        days.append({
            "date": d,
            "iso": d.isoformat(),
            "wd": d.strftime("%a"),
            "n": d.day,
        })
    return days, center


@workouts_bp.get("/calendar")
def calendar():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    days, today = _calendar_days()
    window_start, window_end = days[0]["date"], days[-1]["date"]
    with connect() as conn, conn.cursor() as cur:
        patients = patient_store.list_patients(cur)
        sel = request.args.get("patient")
        sel = int(sel) if (sel or "").isdigit() else None
        if sel is None and patients:
            sel = patients[0]["patient_id"]
        active = workout_store.list_active_routines(cur, on_date=today) if sel else []
        logged = {d.isoformat() for d in workout_store.logged_set_dates(
            cur, sel, window_start, window_end)} if sel else set()
        set_pairs = workout_store.logged_set_pairs(cur, sel, window_start, window_end) if sel else set()
        rows = []
        for r in active:
            allowed = set()
            for d in days:
                dd = d["date"]
                if r["start_date"] is not None and dd < r["start_date"]:
                    continue
                if r["end_date"] is not None and dd > r["end_date"]:
                    continue
                allowed.add(d["iso"])
            rows.append({
                "routine_id": r["routine_id"],
                "name": r["name"],
                "exercise_count": r["exercise_count"],
                "allowed": allowed,
                # the only source of the check: saved sets for this routine that day
                "sets": {d["iso"] for d in days if (r["routine_id"], d["date"]) in set_pairs},
            })
    month_bits = sorted({d["date"].strftime("%B %Y") for d in days})
    window_label = " / ".join(month_bits) + f" · {days[0]['iso']} → {days[-1]['iso']}"
    exit_to = exit_nav.resolve_key("workouts", module="workouts")
    return page(render_template_string(
        CAL, patients=patients, sel=sel, routines=rows, days=days, logged=logged,
        today=today.isoformat(), window_label=window_label, exit_to=exit_to),
        tab="calendar", msg=msg, msg_kind=kind, exit_default="workouts")


@workouts_bp.post("/calendar/commit")
def calendar_commit():
    """Retired (2026-11-22): the calendar's checks come only from saved sets.
    An old open tab may still post here; nothing is written or deleted."""
    sel = request.form.get("patient_id")
    sel = int(sel) if (sel or "").isdigit() else None
    rt = exit_nav.keep(exit_nav.key_from_request() or "workouts")
    return redirect(url_for(".calendar", patient=sel, kind="ok", **rt,
                            msg="Nothing changed — the checks now come only from saved sets."))


# ------------------------------------------------------------------------ exit
DONE = """<div class="banner ok"><b>Workout database closed.</b> You can close this tab.</div>"""


@workouts_bp.post("/exit")
def leave():
    """Return to the caller or the Workout database. Never stops the server."""
    return exit_nav.leave_redirect("home", module="workouts")

