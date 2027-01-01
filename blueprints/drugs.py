#!/usr/bin/env python3
"""Blueprint: drugs (was standalone drug_ui.py on its own port).
Mounted at /drugs on the merged Hippocampus app.
"""
import argparse
import datetime
import os
import threading

import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, redirect, render_template_string, request, url_for

import drug_store
import exit_nav
import patient_store
import albert_settings

drugs_bp = Blueprint("drugs", __name__, url_prefix="/drugs")
CFG = {"db": albert_settings.hippo_db(), "user": None, "host": None, "pgport": None, "home_url": None}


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


def _iso(d):
    return d.isoformat() if d is not None else ""


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Drug database</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f6f4f;
        --warn:#8a5a00; --err:#8a2020; --mut:#6b6a64; --chipbg:#eef2f7; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:960px; margin:22px auto 56px; padding:0 20px; }
.wrap.wide { max-width:1180px; }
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
input[type=text], textarea, select { width:100%; padding:7px 9px; border:1px solid var(--line);
        border-radius:6px; font:inherit; background:#fff; }
textarea { min-height:52px; resize:vertical; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:0 14px; }
table { width:100%; border-collapse:collapse; margin-top:4px; }
th { text-align:left; font-size:11px; color:var(--mut); text-transform:uppercase;
     letter-spacing:.4px; padding:5px 6px; border-bottom:1px solid var(--line); }
td { padding:6px 6px; vertical-align:top; border-bottom:1px solid #f0eee7; }
td input, td select { padding:5px 7px; }
.mono { font-family:ui-monospace,Menlo,monospace; font-size:13px; }
.chip { display:inline-block; font-size:11px; font-weight:700; padding:2px 8px;
        border-radius:99px; background:var(--chipbg); color:#3a5673; }
.chip.on { background:#eaf6ee; color:#2c7a4d; } .chip.off { background:#f1efe9; color:#6b6a64; }
.btn { padding:8px 14px; border-radius:7px; border:1px solid var(--line);
       background:#fff; font:inherit; cursor:pointer; text-decoration:none; color:var(--ink);
       display:inline-block; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.sm { padding:5px 10px; font-size:13px; }
.btn.danger { color:var(--err); border-color:#e0b8b8; }
.row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
.right { float:right; }
.small { font-size:13px; color:var(--mut); }
.calwrap { overflow-x:auto; -webkit-overflow-scrolling:touch; margin:0 -4px;
           padding-bottom:4px; }
table.cal { width:max-content; min-width:100%; border-collapse:collapse; margin:0; }
table.cal th, table.cal td { text-align:center; padding:8px 6px; vertical-align:middle;
  border-bottom:1px solid #f0eee7; border-right:1px solid #f4f2eb; }
table.cal th.drug, table.cal td.drug { text-align:left; position:sticky; left:0;
  background:#fff; min-width:120px; max-width:180px; z-index:1; border-right:1px solid var(--line);
  box-shadow:2px 0 0 rgba(0,0,0,.04); }
table.cal th.day { font-size:10px; text-transform:none; letter-spacing:0; min-width:48px;
  color:var(--mut); font-weight:600; line-height:1.25; }
table.cal th.day .d { display:block; font-size:13px; color:var(--ink); font-weight:700; }
table.cal th.day.today, table.cal td.today { background:#eef7f1; }
table.cal th.day.today { color:var(--accent); }
table.cal input[type=checkbox] { width:22px; height:22px; accent-color:var(--accent);
  cursor:pointer; }
table.cal td.off { background:#f7f6f2; }
table.cal td.off input { visibility:hidden; }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:4px; }
@media (max-width:640px) {
  .wrap { margin:12px auto 40px; padding:0 12px; }
  .nav { gap:4px; }
  .nav a { padding:8px 10px; font-size:14px; }
  .nav .sp { display:none; }
  .grid, .grid3 { grid-template-columns:1fr; }
  table.cal th.drug, table.cal td.drug { min-width:96px; max-width:130px; font-size:13px; }
  table.cal th.day { min-width:44px; }
  table.cal input[type=checkbox] { width:24px; height:24px; }
  .btns .btn { flex:1 1 auto; text-align:center; min-height:44px; }
}
</style></head><body><div class="wrap{{ ' wide' if tab=='calendar' else '' }}">
<div class=nav>
  <a href="{{ url_for('.tracking') }}" class="{{ 'on' if tab=='tracking' }}">Tracking</a>
  <a href="{{ url_for('.calendar') }}" class="{{ 'on' if tab=='calendar' }}">Calendar</a>
  <a href="{{ url_for('.masterlist') }}" class="{{ 'on' if tab=='masterlist' }}">Masterlist</a>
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
        exit_default = "home" if tab == "tracking" else "drugs"
    exit_to = exit_nav.resolve_key(exit_default, module="drugs")
    return render_template_string(PAGE, body=body, tab=tab, msg=msg, msg_kind=msg_kind,
                                  home_url=CFG.get("home_url"), exit_to=exit_to)


# ------------------------------------------------------------------ masterlist
MASTER = """
<h1>Drug masterlist</h1>
<p class=sub>The facts about each drug. Courses in Tracking pick from this list, so a
name only needs to be typed once. Renaming here safely updates every course.</p>

<div class=card>
  <h2>{{ drugs|length }} drug(s)</h2>
  {% for d in drugs %}
  <form method=post action="{{ url_for('.drug_save') }}" style="border-bottom:1px solid #f0eee7;padding:10px 0">
    <input type=hidden name=drug_id value="{{ d.drug_id }}">
    <div class=grid>
      <div><label>name</label><input type=text name=name value="{{ d.name or '' }}"></div>
      <div><label>classification</label>
        <select name=classification>
          <option value="">— choose —</option>
          {% for c in classifications %}
          <option value="{{ c }}" {{ 'selected' if d.classification == c }}>{{ c }}</option>
          {% endfor %}
        </select>
      </div>
    </div>
    <div class=grid>
      <div><label>recommended dosages</label>
        <input type=text name=recommended_dosages value="{{ d.recommended_dosages or '' }}"></div>
    </div>
    <label>description</label>
    <textarea name=description>{{ d.description or '' }}</textarea>
    <label>comments</label>
    <textarea name=comments>{{ d.comments or '' }}</textarea>
    <div class=row style="margin-top:8px">
      <button class="btn primary sm" type=submit>Save</button>
      <span class=small>{{ d.course_count }} course{{ '' if d.course_count==1 else 's' }} use this</span>
    </div>
  </form>
  {% endfor %}
  {% if not drugs %}<p class=small>No drugs yet &mdash; add the first one below.</p>{% endif %}
</div>

<div class=card>
  <h2>Add a drug</h2>
  <form method=post action="{{ url_for('.drug_add') }}">
    <div class=grid>
      <div><label>name (required)</label><input type=text name=name required></div>
      <div><label>classification</label>
        <select name=classification>
          <option value="">— choose —</option>
          {% for c in classifications %}
          <option value="{{ c }}">{{ c }}</option>
          {% endfor %}
        </select>
      </div>
    </div>
    <div class=grid>
      <div><label>recommended dosages</label><input type=text name=recommended_dosages></div>
    </div>
    <label>description</label><textarea name=description></textarea>
    <label>comments</label><textarea name=comments></textarea>
    <div style="margin-top:10px"><button class="btn primary" type=submit>Add drug</button></div>
  </form>
</div>
"""


@drugs_bp.get("/masterlist")
def masterlist():
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    with connect() as conn, conn.cursor() as cur:
        drugs = drug_store.list_drugs(cur)
    return page(render_template_string(
        MASTER, drugs=drugs, classifications=drug_store.CLASSIFICATIONS),
        tab="masterlist", msg=msg, msg_kind=kind)


@drugs_bp.post("/drug/add")
def drug_add():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.add_drug(cur, f.get("name"), f.get("description"),
                                f.get("recommended_dosages"), f.get("comments"),
                                classification=f.get("classification"))
            conn.commit()
        return redirect(url_for(".masterlist", msg=f"Added {(f.get('name') or '').strip()}.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".masterlist", msg=f"Could not add drug — {e}", kind="err"))


@drugs_bp.post("/drug/save")
def drug_save():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.update_drug(cur, int(f["drug_id"]), f.get("name"), f.get("description"),
                                   f.get("recommended_dosages"), f.get("comments"),
                                   classification=f.get("classification"))
            conn.commit()
        return redirect(url_for(".masterlist", msg=f"Saved {(f.get('name') or '').strip()}.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".masterlist", msg=f"Could not save drug — {e}", kind="err"))


# -------------------------------------------------------------------- tracking
TRACK = """
<h1>Drug tracking</h1>
<p class=sub>Each row is one patient's course of a drug. <b>Active</b> = ongoing today
(no end date, or an end date in the future). Open a course to edit it or keep its log.</p>

<div class=card>
  <form method=get action="{{ url_for('.tracking') }}" class=row>
    <label style="margin:0">patient</label>
    <select name=patient onchange="this.form.submit()" style="width:auto">
      <option value="">— all patients —</option>
      {% for p in patients %}
        <option value="{{ p.patient_id }}" {{ 'selected' if sel==p.patient_id }}>
          {{ p.first_name }} {{ p.last_name }}</option>
      {% endfor %}
    </select>
  </form>
</div>

<div class=card>
  <h2>{{ courses|length }} course(s)</h2>
  <table>
    <thead><tr><th>patient</th><th>drug</th><th>start</th><th>dosage</th>
      <th>type</th><th>end</th><th>status</th><th></th></tr></thead>
    <tbody>
    {% for c in courses %}
      <tr>
        <td>{{ c.first_name }} {{ c.last_name }}</td>
        <td>{{ c.drug_name }}</td>
        <td class=mono>{{ c.start_date }}</td>
        <td>{{ c.dosage or '—' }}</td>
        <td><span class=chip>{{ 'cycle' if c.cycle_flag=='Y' else 'continual' }}</span></td>
        <td class=mono>{{ c.end_date or '—' }}</td>
        <td><span class="chip {{ 'on' if c.active else 'off' }}">{{ 'active' if c.active else 'ended' }}</span></td>
        <td><a class="btn sm" href="{{ url_for('.course', course_id=c.course_id) }}">Open</a></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% if not courses %}<p class=small>No courses yet{{ ' for this patient' if sel }}
    &mdash; add one below.</p>{% endif %}
</div>

<div class=card>
  <h2>Start a course</h2>
  {% if not patients %}<p class=small>Add a patient in Hippocampus first.</p>{% endif %}
  {% if not drugs %}<p class=small>Add a drug on the Masterlist first.</p>{% endif %}
  <form method=post action="{{ url_for('.course_add') }}">
    <div class=grid>
      <div><label>patient</label>
        <select name=patient_id required>
          <option value="">— choose —</option>
          {% for p in patients %}<option value="{{ p.patient_id }}"
            {{ 'selected' if sel==p.patient_id }}>{{ p.first_name }} {{ p.last_name }}</option>{% endfor %}
        </select></div>
      <div><label>drug</label>
        <select name=drug_id required>
          <option value="">— choose —</option>
          {% for did, name in drugs %}<option value="{{ did }}">{{ name }}</option>{% endfor %}
        </select></div>
    </div>
    <div class=grid3>
      <div><label>start date (YYYY-MM-DD)</label><input type=text name=start_date required></div>
      <div><label>dosage</label><input type=text name=dosage placeholder="500 mg 2x/day"></div>
      <div><label>type</label>
        <select name=cycle_flag>
          <option value=C selected>Continual (open-ended)</option>
          <option value=Y>Bounded cycle (has an end)</option>
        </select></div>
    </div>
    <div class=grid>
      <div><label>end date (blank = still ongoing)</label><input type=text name=end_date></div>
      <div><label>comment</label><input type=text name=comment></div>
    </div>
    <div style="margin-top:10px"><button class="btn primary" type=submit>Start course</button></div>
  </form>
</div>
"""


@drugs_bp.get("/")
@drugs_bp.get("/tracking")
def tracking():
    sel = request.args.get("patient")
    sel = int(sel) if (sel or "").isdigit() else None
    msg, kind = request.args.get("msg"), request.args.get("kind", "ok")
    with connect() as conn, conn.cursor() as cur:
        patients = patient_store.list_patients(cur)
        drugs = drug_store.drug_choices(cur)
        courses = drug_store.list_courses(cur, sel)
        for c in courses:
            c["start_date"] = _iso(c["start_date"])
            c["end_date"] = _iso(c["end_date"])
    return page(render_template_string(TRACK, courses=courses, patients=patients,
                                       drugs=drugs, sel=sel), tab="tracking",
                msg=msg, msg_kind=kind)


@drugs_bp.post("/course/add")
def course_add():
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            cid = drug_store.add_course(cur, f.get("patient_id"), f.get("drug_id"),
                                        f.get("start_date"), f.get("dosage"),
                                        f.get("comment"), f.get("cycle_flag"), f.get("end_date"))
            conn.commit()
        return redirect(url_for(".course", course_id=cid, msg="Course started.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".tracking", patient=f.get("patient_id") or None,
                                msg=f"Could not start course — {e}", kind="err"))


# ------------------------------------------------------------- course + its log
COURSE = """
<h1>Course &mdash; {{ c.first_name }} {{ c.last_name }} &middot; {{ c.drug_name }}</h1>
<p class=sub><a href="{{ url_for('.tracking', patient=c.patient_id) }}">&larr; back to tracking</a></p>

<div class=card>
  <h2>Course</h2>
  <form method=post action="{{ url_for('.course_save', course_id=c.course_id) }}">
    <div class=grid>
      <div><label>patient</label>
        <select name=patient_id>
          {% for p in patients %}<option value="{{ p.patient_id }}"
            {{ 'selected' if p.patient_id==c.patient_id }}>{{ p.first_name }} {{ p.last_name }}</option>{% endfor %}
        </select></div>
      <div><label>drug</label>
        <select name=drug_id>
          {% for did, name in drugs %}<option value="{{ did }}"
            {{ 'selected' if did==c.drug_id }}>{{ name }}</option>{% endfor %}
        </select></div>
    </div>
    <div class=grid3>
      <div><label>start date</label><input type=text name=start_date value="{{ c.start_date }}"></div>
      <div><label>dosage</label><input type=text name=dosage value="{{ c.dosage or '' }}"></div>
      <div><label>type</label>
        <select name=cycle_flag>
          <option value=C {{ 'selected' if c.cycle_flag=='C' }}>Continual (open-ended)</option>
          <option value=Y {{ 'selected' if c.cycle_flag=='Y' }}>Bounded cycle (has an end)</option>
        </select></div>
    </div>
    <div class=grid>
      <div><label>end date (blank = still ongoing)</label>
        <input type=text name=end_date value="{{ c.end_date }}"></div>
      <div><label>comment</label><input type=text name=comment value="{{ c.comment or '' }}"></div>
    </div>
    <div class=row style="margin-top:10px">
      <button class="btn primary" type=submit>Save course</button>
      <span class="chip {{ 'on' if c.active else 'off' }}">{{ 'active' if c.active else 'ended' }}</span>
    </div>
  </form>
</div>

<div class=card>
  <h2>Log &mdash; {{ log|length }} entr{{ 'y' if log|length==1 else 'ies' }}</h2>
  <p class=small style="margin-top:0">Dated diary under this course: refills, dose
    changes, reactions, notes.</p>
  <table>
    <thead><tr><th>date</th><th>dosage</th><th>note</th><th></th></tr></thead>
    <tbody>
    {% for e in log %}
      <tr>
        <td class=mono>{{ e.entry_date }}</td>
        <td>{{ e.dosage or '—' }}</td>
        <td>{{ e.note or '—' }}</td>
        <td><form method=post action="{{ url_for('.log_delete', course_id=c.course_id, log_id=e.log_id) }}"
              style="margin:0" onsubmit="return confirm('Delete this log entry?')">
              <button class="btn sm danger" type=submit>Delete</button></form></td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  <form method=post action="{{ url_for('.log_add', course_id=c.course_id) }}" style="margin-top:12px">
    <div class=grid3>
      <div><label>date (YYYY-MM-DD)</label><input type=text name=entry_date required></div>
      <div><label>dosage (if changed)</label><input type=text name=dosage></div>
      <div><label>note</label><input type=text name=note></div>
    </div>
    <div style="margin-top:8px"><button class="btn primary sm" type=submit>Add log entry</button></div>
  </form>
</div>

<div class=card>
  <form method=post action="{{ url_for('.course_delete', course_id=c.course_id) }}"
        onsubmit="return confirm('Delete this whole course and its log?')">
    <button class="btn danger" type=submit>Delete course</button>
    <span class=small>Removes the course and every log entry under it.</span>
  </form>
</div>
"""


def _render_course(course_id, msg=None, kind="ok"):
    with connect() as conn, conn.cursor() as cur:
        c = drug_store.get_course(cur, course_id)
        if c is None:
            return None
        c["start_date"] = _iso(c["start_date"])
        c["end_date"] = _iso(c["end_date"])
        log = drug_store.list_log(cur, course_id)
        for e in log:
            e["entry_date"] = _iso(e["entry_date"])
        patients = patient_store.list_patients(cur)
        drugs = drug_store.drug_choices(cur)
    return page(render_template_string(COURSE, c=c, log=log, patients=patients, drugs=drugs),
                tab="tracking", msg=msg, msg_kind=kind, exit_default="drugs")


@drugs_bp.get("/course/<int:course_id>")
def course(course_id):
    body = _render_course(course_id, request.args.get("msg"), request.args.get("kind", "ok"))
    return body if body is not None else redirect(url_for(".tracking"))


@drugs_bp.post("/course/<int:course_id>/save")
def course_save(course_id):
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.update_course(cur, course_id, f.get("patient_id"), f.get("drug_id"),
                                     f.get("start_date"), f.get("dosage"), f.get("comment"),
                                     f.get("cycle_flag"), f.get("end_date"))
            conn.commit()
        return redirect(url_for(".course", course_id=course_id, msg="Course saved.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".course", course_id=course_id,
                                msg=f"Could not save — {e}", kind="err"))


@drugs_bp.post("/course/<int:course_id>/delete")
def course_delete(course_id):
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.delete_course(cur, course_id)
            conn.commit()
        return redirect(url_for(".tracking", msg="Course deleted.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".course", course_id=course_id,
                                msg=f"Could not delete — {e}", kind="err"))


@drugs_bp.post("/course/<int:course_id>/log/add")
def log_add(course_id):
    f = request.form
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.add_log(cur, course_id, f.get("entry_date"), f.get("dosage"), f.get("note"))
            conn.commit()
        return redirect(url_for(".course", course_id=course_id, msg="Log entry added.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".course", course_id=course_id,
                                msg=f"Could not add log entry — {e}", kind="err"))


@drugs_bp.post("/course/<int:course_id>/log/<int:log_id>/delete")
def log_delete(course_id, log_id):
    try:
        with connect() as conn, conn.cursor() as cur:
            drug_store.delete_log(cur, log_id)
            conn.commit()
        return redirect(url_for(".course", course_id=course_id, msg="Log entry deleted.", kind="ok"))
    except Exception as e:
        return redirect(url_for(".course", course_id=course_id,
                                msg=f"Could not delete — {e}", kind="err"))


# ------------------------------------------------------------------- calendar
# 15 days centered on today (today ± 7). Rows = courses active today. Check =
# "took it that day"; Commit syncs drug_log (new checks copy prior day's entry).
CAL = """
<h1>Daily calendar</h1>
<p class=sub>Active courses for today &middot; {{ window_label }}. Check each day
you took the drug, then <b>Commit</b> to write log entries (same dosage/note as
the day before when available). <b>No save</b> discards edits; <b>Exit</b> returns
to the Drug database (or to Albert, if Albert opened this calendar).</p>

<div class=card>
  <form method=get action="{{ url_for('.calendar') }}" class=row>
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <label style="margin:0">patient</label>
    <select name=patient onchange="this.form.submit()" style="width:auto">
      {% for p in patients %}
        <option value="{{ p.patient_id }}" {{ 'selected' if sel==p.patient_id }}>
          {{ p.first_name }} {{ p.last_name }}</option>
      {% endfor %}
    </select>
    <span class=small>Showing courses active on {{ today }}.</span>
  </form>
</div>

{% if not patients %}
<div class=card><p class=small style="margin:0">Add a patient in Hippocampus first.</p></div>
{% elif not courses %}
<div class=card><p class=small style="margin:0">No active courses for this patient today.
  Start one on Tracking.</p></div>
{% else %}
<form method=post action="{{ url_for('.calendar_commit') }}">
  <input type=hidden name=patient_id value="{{ sel }}">
  {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
  <div class=card>
    <h2>{{ courses|length }} active drug{{ '' if courses|length==1 else 's' }}</h2>
    <div class=calwrap>
    <table class=cal>
      <thead>
        <tr>
          <th class=drug>drug</th>
          {% for d in days %}
          <th class="day{{ ' today' if d.iso==today else '' }}">{{ d.wd }}
            <span class=d>{{ d.n }}</span></th>
          {% endfor %}
        </tr>
      </thead>
      <tbody>
      {% for c in courses %}
        <tr>
          <td class=drug>{{ c.drug_name }}
            <div class=small>{{ c.dosage or '' }}</div></td>
          {% for d in days %}
          <td class="{{ 'today' if d.iso==today else '' }}{{ ' off' if d.iso not in c.allowed else '' }}">
            {% if d.iso in c.allowed %}
            <input type=checkbox name="took_{{ c.course_id }}" value="{{ d.iso }}"
                   {{ 'checked' if d.iso in c.checked else '' }}>
            {% else %}
            <input type=checkbox disabled>
            {% endif %}
          </td>
          {% endfor %}
        </tr>
      {% endfor %}
      </tbody>
    </table>
    </div>
  </div>
  <div class="card btns">
    <button class="btn primary" type=submit>Commit</button>
    <a class=btn href="{{ url_for('.calendar', patient=sel, return_to=exit_to) }}">No save</a>
    <button class="btn danger" formaction="{{ url_for('.leave') }}" formmethod=post
            type=submit>Exit</button>
  </div>
</form>
{% endif %}
"""


def _calendar_days(center=None):
    """15 dates centered on center (default today): day-7 .. day+7."""
    center = center or datetime.date.today()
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


@drugs_bp.get("/calendar")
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
        courses = drug_store.list_active_courses(cur, sel, on_date=today) if sel else []
        taken = drug_store.log_dates_in_range(
            cur, [c["course_id"] for c in courses], window_start, window_end)
        rows = []
        for c in courses:
            allowed = set()
            for d in days:
                dd = d["date"]
                if dd < c["start_date"]:
                    continue
                if c["end_date"] is not None and dd > c["end_date"]:
                    continue
                allowed.add(d["iso"])
            checked = {d["iso"] for d in days
                       if (c["course_id"], d["date"]) in taken}
            rows.append({
                "course_id": c["course_id"],
                "drug_name": c["drug_name"],
                "dosage": c["dosage"],
                "allowed": allowed,
                "checked": checked,
            })
    month_bits = sorted({d["date"].strftime("%B %Y") for d in days})
    window_label = " / ".join(month_bits) + f" · {days[0]['iso']} → {days[-1]['iso']}"
    exit_to = exit_nav.resolve_key("drugs", module="drugs")
    return page(render_template_string(
        CAL, patients=patients, sel=sel, courses=rows, days=days,
        today=today.isoformat(), window_label=window_label, exit_to=exit_to),
        tab="calendar", msg=msg, msg_kind=kind, exit_default="drugs")


@drugs_bp.post("/calendar/commit")
def calendar_commit():
    """Write checkmarks to drug_log for the 15-day window, then reload."""
    days, today = _calendar_days()
    window_start, window_end = days[0]["date"], days[-1]["date"]
    sel = request.form.get("patient_id")
    try:
        sel = int(sel) if sel else None
    except ValueError:
        sel = None
    rt = exit_nav.keep(exit_nav.key_from_request() or "drugs")
    if not sel:
        return redirect(url_for(".calendar", msg="Choose a patient first.", kind="err", **rt))
    try:
        with connect() as conn, conn.cursor() as cur:
            courses = drug_store.list_active_courses(cur, sel, on_date=today)
            for c in courses:
                checked = request.form.getlist(f"took_{c['course_id']}")
                drug_store.sync_daily_checks(
                    cur, c["course_id"], checked, window_start, window_end)
            conn.commit()
        return redirect(url_for(
            ".calendar", patient=sel,
            msg="Saved — log entries updated for the checked days.", kind="ok", **rt))
    except Exception as e:
        return redirect(url_for(
            ".calendar", patient=sel,
            msg=f"Could not save calendar — {e}", kind="err", **rt))


# ------------------------------------------------------------------------ exit
DONE = """<div class="banner ok"><b>Drug database closed.</b> You can close this tab.</div>"""


@drugs_bp.post("/exit")
def leave():
    """Return to the caller or the Drug database. Never stops the server."""
    return exit_nav.leave_redirect("home", module="drugs")


