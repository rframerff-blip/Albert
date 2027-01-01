#!/usr/bin/env python3
"""Blueprint: labs (was standalone lab_edit.py on its own port).
Mounted at /labs on the merged Hippocampus app.
"""
import argparse
import datetime
import os
import re
import threading

import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, redirect, render_template_string, request, url_for

import exit_nav

from ui_css import CSS, MEDIUM_TYPE_CSS
import patient_store                     # patient identity, birthdate parsing, derived age
import albert_settings

labs_bp = Blueprint("labs", __name__, url_prefix="/labs")
CFG = {"db": albert_settings.hippo_db(), "user": None, "host": None, "pgport": None, "home_url": None}

REPORTS = "lab_reports"
RESULTS = "lab_results"
# id/report_id are structure; patient_id is edited through the dedicated Patient card
# (by name+birthdate), never as a raw foreign key typed into a box.
NEVER_EDIT = {"id", "report_id", "patient_id"}
AUTO = {"ingested_at"}                    # DB-managed (DEFAULT now()); never set on new rows
NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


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


def editable_columns(cur, table):
    """The table's real columns, in order, minus ids and vector/embedding columns.
    Returns [(name, data_type)]. Runtime introspection = schema drift can't break us."""
    cur.execute(
        """SELECT column_name, data_type, udt_name
             FROM information_schema.columns
            WHERE table_name = %s ORDER BY ordinal_position""", (table,))
    cols = []
    for r in cur.fetchall():
        name, dtype, udt = r["column_name"], r["data_type"], r["udt_name"]
        if name in NEVER_EDIT or udt == "vector" or name.endswith("_embedding"):
            continue
        cols.append((name, dtype))
    return cols


def parse_value_num(value_text):
    """Leading number out of value_text ('92.5', '<25.0', '2+', 'trace')."""
    m = NUM_RE.search(value_text or "")
    return m.group(0) if m else None


def nav(cur, cur_id=None):
    """(this_or_first_id, prev_id, next_id, position, total) ordered by id.
    prev_id/next_id are None at the ends, so the UI can dim those directions."""
    cur.execute(f"SELECT count(*) AS n FROM {REPORTS}")
    total = cur.fetchone()["n"]
    if cur_id is None:
        cur.execute(f"SELECT id FROM {REPORTS} ORDER BY id LIMIT 1")
        row = cur.fetchone()
        cur_id = row["id"] if row else None
    if cur_id is None:
        return None, None, None, 0, 0
    cur.execute(f"SELECT count(*) AS k FROM {REPORTS} WHERE id <= %s", (cur_id,))
    pos = cur.fetchone()["k"]
    cur.execute(f"SELECT id FROM {REPORTS} WHERE id < %s ORDER BY id DESC LIMIT 1", (cur_id,))
    prow = cur.fetchone()
    cur.execute(f"SELECT id FROM {REPORTS} WHERE id > %s ORDER BY id LIMIT 1", (cur_id,))
    nrow = cur.fetchone()
    return cur_id, (prow["id"] if prow else None), (nrow["id"] if nrow else None), pos, total


def id_at_position(cur, position):
    """1-based position in id order -> report id, or None if out of range / empty."""
    try:
        n = int(position)
    except (TypeError, ValueError):
        return None
    if n < 1:
        return None
    cur.execute(
        f"SELECT id FROM {REPORTS} ORDER BY id OFFSET %s LIMIT 1",
        (n - 1,))
    row = cur.fetchone()
    return row["id"] if row else None


def parse_search_date(value):
    """Report-date search input -> datetime.date, or None if blank. Raises on junk."""
    s = (value or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if not m:
        raise ValueError("report date must be YYYY-MM-DD")
    y, mo, d = map(int, m.groups())
    try:
        return datetime.date(y, mo, d)
    except ValueError:
        raise ValueError(f"not a real date: {s}")


def find_matching_ids(cur, facility, report_date):
    """Ids matching facility (case-insensitive contains) and/or exact report_date,
    ordered by id. At least one criterion required; empty criteria -> []."""
    fac = (facility or "").strip()
    rd = parse_search_date(report_date)
    if not fac and rd is None:
        return []
    clauses, args = [], []
    if fac:
        clauses.append("facility ILIKE %s")
        args.append(f"%{fac}%")
    if rd is not None:
        clauses.append("report_date = %s")
        args.append(rd)
    cur.execute(
        f"SELECT id FROM {REPORTS} WHERE {' AND '.join(clauses)} ORDER BY id", args)
    return [r["id"] for r in cur.fetchall()]


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<title>Lab record editor</title>
<style>{{ css|safe }}{{ medium_type_css|safe }}
:root { --mut:var(--muted); --paper:var(--bg); --accent:var(--teal); --err:var(--danger);
        --warn:var(--amber); }
textarea { min-height:128px; resize:vertical; width:100%; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
table { width:100%; border-collapse:collapse; margin-top:6px; }
th { text-align:left; text-transform:uppercase; letter-spacing:.4px;
     border-bottom:1px solid var(--line); color:var(--muted); }
td { vertical-align:top; }
.ro { color:var(--muted); padding-top:9px; display:block; }
.mono { font-family:var(--mono); }
.btn.saveexit { border-color:var(--teal); color:var(--teal); }
.btn.danger:hover { background:#faeeee; }
.pos { float:right; color:var(--muted); }
.searchbar { display:flex; gap:12px; flex-wrap:wrap; align-items:flex-end; }
.searchbar .field { flex:1; min-width:160px; }
.searchbar .field.goto { flex:0 0 12em; min-width:8em; }
.searchbar .field label { margin-top:0; }
.searchbar .actions { display:flex; gap:8px; align-items:flex-end; padding-bottom:1px; flex-wrap:wrap; }
.searchbar .btn.spy { line-height:1; }
.searchbar .hint { width:100%; margin:6px 0 0; color:var(--muted); }
/* Landscape result rows: use the full window, size fields to their values,
   wrap a row onto a second line instead of clipping or sideways-scrolling. */
body.labs-page { overflow-x:visible; }
body.labs-page .wrap { max-width:none; width:100%; padding-left:24px; padding-right:24px; }
body.labs-page .res-board { width:100%; }
body.labs-page .res-row { display:flex; flex-wrap:wrap; align-items:flex-end;
  gap:12px 18px; width:100%; padding:14px 0; border-bottom:1px solid var(--line); }
body.labs-page .res-field { display:flex; flex-direction:column; flex:0 1 auto;
  min-width:0; max-width:100%; }
body.labs-page .res-field label { margin:0 0 4px; }
body.labs-page .res-field input[type=text],
body.labs-page .res-field input[type=number] {
  width:auto; min-width:6ch; max-width:100%; field-sizing:content;
  overflow:visible; text-overflow:clip; white-space:normal;
  box-sizing:content-box; }
body.labs-page .res-field .ro { overflow-wrap:anywhere; word-break:break-word;
  white-space:normal; max-width:100%; }
</style></head><body class="medium-type labs-page"><div class=wrap>
<h1>Lab record editor <span class=pos>{{ pos }}</span></h1>
<p class=sub>Direct edit of committed records &mdash; header first, then that
report's results. Empty = NULL.</p>
{{ body | safe }}
</div></body></html>"""

EDIT = """
<form method=get action="{{ url_for('.search') }}" class="card searchbar">
  <input type=hidden name=from_id value="{{ rep.id }}">
  <input type=hidden name=at_end value="{{ '1' if at_end else '0' }}">
  {% if back %}<input type=hidden name=back value="{{ back }}">{% endif %}
  <div class=field>
    <label>Facility</label>
    <input type=text name=sf value="{{ sf or '' }}" placeholder="part of facility name">
  </div>
  <div class=field>
    <label>Report date</label>
    <input type=text name=sd value="{{ sd or '' }}" placeholder="YYYY-MM-DD">
  </div>
  <div class="field goto">
    <label>{% if searching %}Match #{% else %}Record #{% endif %}</label>
    <input type=number name=goto min=1 max={{ browse_total or 1 }}
           placeholder="1–{{ browse_total }}" title="Jump to position 1–{{ browse_total }}">
  </div>
  <div class=actions>
    <button class="btn spy" name=mode value=first type=submit title="Search">&#128269;</button>
    <button class="btn" name=mode value=next type=submit
            {{ 'disabled' if not searching }}>Next</button>
    <button class="btn primary" name=mode value=goto type=submit>Go</button>
    <button class="btn" name=mode value=clear type=submit formnovalidate>Clear</button>
  </div>
  {% if searching %}
  <p class=hint>Search active &mdash; match {{ match_pos }} of {{ match_total }}.
    Save/Skip/Delete stay in this set until you Clear. Spyglass = first match;
    Next walks matches (End on the last, then wraps). Match # + Go jumps inside
    this set.</p>
  {% else %}
  <p class=hint>Search by facility and/or report date, then the spyglass.
    Record # + Go jumps to that record (1&ndash;{{ browse_total }}).</p>
  {% endif %}
</form>

{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
<form method=post>
<input type=hidden name=sf value="{{ sf or '' }}">
<input type=hidden name=sd value="{{ sd or '' }}">
{% if back %}<input type=hidden name=back value="{{ back }}">{% endif %}
<div class=card>
  <div style="font-weight:600;margin-bottom:8px">patient</div>
  <div class=grid>
    <div><label>first name</label>
      <input type=text name=p_first_name
             value="{{ patient.first_name if patient and patient.first_name is not none else '' }}"></div>
    <div><label>last name</label>
      <input type=text name=p_last_name
             value="{{ patient.last_name if patient and patient.last_name is not none else '' }}"></div>
    <div><label>birth date (YYYY-MM-DD)</label>
      <input type=text name=p_birthdate id=bdate oninput="ageOut()"
             value="{{ patient.birthdate if patient and patient.birthdate is not none else '' }}"></div>
    <div><label>age (computed)</label>
      <span class="ro mono" id=ageview>{{ patient.age if patient and patient.age is not none else '—' }}</span></div>
  </div>
  <div class=sub style="margin-top:6px">Age is derived from birth date, never stored.
    Changing name/birthdate re-links this report to that patient (creating them if new).</div>
</div>

<div class=card>
  <div style="font-weight:600;margin-bottom:4px">lab_reports &nbsp;
    <span class=mono>id {{ rep.id }}</span>
    <span style="font-weight:400;margin-left:10px">{{ original_link(rep.id) }}</span></div>
  <div class=grid>
  {% for name, dtype in rep_cols %}
    {% if name in ('narrative','summary') %}
      </div><label>{{ name }}</label>
      <textarea name="r_{{ name }}">{{ rep[name] if rep[name] is not none else '' }}</textarea>
      <div class=grid>
    {% else %}
      <div><label>{{ name }}{% if 'date' in dtype %} (YYYY-MM-DD){% endif %}</label>
      <input type=text name="r_{{ name }}"
             value="{{ rep[name] if rep[name] is not none else '' }}"></div>
    {% endif %}
  {% endfor %}
  </div>
</div>

<div class=card>
  <div style="font-weight:600">lab_results &nbsp;
    <span class=mono>{{ results|length }} row(s)</span></div>
  <div class="res-board" id=resrows>
    {% for row in results %}
    <div class="res-row">
      {% for name, d in res_cols %}
      {% set val = (row[name] if row[name] is not none else '')|string %}
      <div class="res-field res-field-{{ name }}">
        <label>{{ name }}</label>
        <input type=text name="res_{{ row.id }}_{{ name }}"
               value="{{ val }}"
               size="{{ [val|length, name|length, 6]|max }}"
               title="{{ val }}">
      </div>
      {% endfor %}
    </div>
    {% endfor %}
  </div>
  {% if not results %}<p class=sub>No result rows yet &mdash; add one below.</p>{% endif %}
  <button type=button class="btn" style="margin-top:10px" onclick="addRow()">+ Add a row</button>
  <div class=sub style="margin-top:6px">New rows need a test name and a value.
    Leave <b>value_num</b> blank to fill it from value_text on save. Empty added rows
    are ignored.</div>
</div>

<template id=rowtpl>
  <div class="res-row">
  {% for name, d in res_cols %}
    <div class="res-field res-field-{{ name }}">
      <label>{{ name }}</label>
      {% if name in auto %}<span class="ro mono">(auto)</span>
      {% else %}<input type=text name="new_{{ name }}[]"
             size="{{ [name|length, 6]|max }}">{% endif %}
    </div>
  {% endfor %}
  </div>
</template>

<div class=btns>
  <button class="btn" name=action value=save_prev {{ 'disabled' if not prev_id }}>&larr; Save &amp; Prev</button>
  <button class="btn" name=action value=skip_prev formnovalidate {{ 'disabled' if not prev_id }}>&larr; Prev (no save)</button>
  <button class="btn primary" name=action value=save_next>Save &amp; Next &rarr;</button>
  <button class="btn" name=action value=skip_next formnovalidate>Skip (no save) &rarr;</button>
  <button class="btn saveexit" name=action value=save_exit>Save &amp; Exit</button>
  <button class="btn exit" name=action value=skip_exit formnovalidate>Exit (no save)</button>
  <button class="btn danger" name=action value=delete formnovalidate
          onclick="return confirm('Delete this lab report and all its results?\\n\\nOK = Yes (Y)\\nCancel = No (N)')">Delete</button>
</div>
</form>
<script>
function ageOut(){
  var m=(document.getElementById('bdate').value||'').match(/^(\\d{4})-(\\d{2})-(\\d{2})$/);
  var out=document.getElementById('ageview');
  if(!m){out.textContent='\\u2014';return;}
  var b=new Date(+m[1],+m[2]-1,+m[3]), n=new Date(), a=n.getFullYear()-b.getFullYear();
  if(n.getMonth()<b.getMonth()||(n.getMonth()==b.getMonth()&&n.getDate()<b.getDate()))a--;
  out.textContent=(a>=0&&a<130)?a:'\\u2014';
}
function addRow(){
  var t=document.getElementById('rowtpl');
  document.getElementById('resrows').appendChild(t.content.cloneNode(true));
}
(function(){
  var b=document.querySelector('.banner.flash');
  if(b) setTimeout(function(){ b.remove(); }, 2000);
})();
</script>
"""

DONE = """
<div class="banner ok"><b>{{ headline }}</b> {{ detail }}</div>
{% if next_url %}<a class="btn primary" href="{{ next_url }}">Continue</a>{% endif %}
"""


def page(body, pos=""):
    return render_template_string(PAGE, css=CSS, medium_type_css=MEDIUM_TYPE_CSS,
                                  body=body, pos=pos)


# ------------------------------------------------------------------ save logic
def apply_edits(conn, rep_id, form):
    """Write header + results in ONE transaction. Empty string -> NULL.
    Raises on bad input (e.g. bad date)."""
    with conn.cursor() as cur:
        rep_cols = editable_columns(cur, REPORTS)
        res_cols = editable_columns(cur, RESULTS)

        sets, vals = [], []
        for name, _ in rep_cols:
            if f"r_{name}" in form:
                v = form[f"r_{name}"].strip()
                sets.append(f"{name} = %s")
                vals.append(v if v != "" else None)
        if sets:
            cur.execute(f"UPDATE {REPORTS} SET {', '.join(sets)} WHERE id = %s",
                        vals + [rep_id])

        # patient: edited by identity (name+birthdate), then re-linked to this report.
        p_last = (form.get("p_last_name") or "").strip()
        if p_last:
            pid = patient_store.get_or_create_patient(
                cur, form.get("p_first_name"), p_last, form.get("p_birthdate"))
            cur.execute(f"UPDATE {REPORTS} SET patient_id = %s WHERE id = %s",
                        (pid, rep_id))

        cur.execute(f"SELECT id FROM {RESULTS} WHERE report_id = %s", (rep_id,))
        for r in cur.fetchall():
            rid = r["id"]
            sets, vals = [], []
            for name, _ in res_cols:
                key = f"res_{rid}_{name}"
                if key in form:
                    v = form[key].strip()
                    sets.append(f"{name} = %s")
                    vals.append(v if v != "" else None)
            if sets:
                cur.execute(f"UPDATE {RESULTS} SET {', '.join(sets)} WHERE id = %s",
                            vals + [rid])

        # New result rows typed into the "+ Add a row" section (new_<col>[] arrays,
        # one entry per added row). report_id is set here.
        insert_new_results(cur, rep_id, res_cols, form)
    conn.commit()


def insert_new_results(cur, rep_id, res_cols, form):
    """INSERT any rows added via the editor. A row is skipped when fully blank; a
    partly-filled one (test name without a value, or vice versa) is a mistake worth
    surfacing, so it raises rather than silently dropping data. Only user-filled
    columns are written -- blanks fall to the column default (e.g. ingested_at) or NULL,
    and DB-managed columns (AUTO) are never set by hand. If value_num is left blank,
    it is filled from value_text when a leading number is present."""
    editable = [name for name, _ in res_cols if name not in AUTO]
    lists = {name: form.getlist(f"new_{name}[]") for name in editable}
    count = max((len(v) for v in lists.values()), default=0)
    has_value_num = any(n == "value_num" for n, _ in res_cols)
    for i in range(count):
        row = {name: (lists[name][i].strip() if i < len(lists[name]) else "")
               for name in editable}
        if not any(row.values()):
            continue                                   # blank added row -> ignore
        if not row.get("test_name") or not row.get("value_text"):
            raise ValueError(f"added row {i + 1} needs both a test name and a value")
        cols, vals = ["report_id"], [rep_id]
        for name in editable:
            if row[name]:                              # set only what was filled in
                cols.append(name); vals.append(row[name])
        if has_value_num and "value_num" not in cols:
            vn = parse_value_num(row.get("value_text"))
            if vn is not None:
                cols.append("value_num"); vals.append(vn)
        placeholders = ", ".join(["%s"] * len(vals))
        cur.execute(f"INSERT INTO {RESULTS} ({', '.join(cols)}) VALUES ({placeholders})", vals)


def _schedule_exit():
    """No-op in the merged app — Exit redirects to the front door."""
    return


def delete_report(conn, rep_id):
    """Remove one lab_reports row. lab_results cascade via ON DELETE CASCADE."""
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {REPORTS} WHERE id = %s", (rep_id,))
    conn.commit()


# ------------------------------------------------------------------ routes
def _back():
    """'albert' when Albert's lab list opened the editor (?back=albert, then a
    hidden field): Exit goes back there instead of to the front door."""
    return "albert" if request.values.get("back") == "albert" else ""


def _search_q(sf="", sd="", at_end=False, deleted=False, end_msg=False, err=None):
    """Query kwargs that keep an active search (and the way back to Albert)
    alive across redirects."""
    q = {}
    if sf:
        q["sf"] = sf
    if sd:
        q["sd"] = sd
    if at_end:
        q["at_end"] = "1"
    if deleted:
        q["deleted"] = "1"
    if end_msg:
        q["end"] = "1"
    if err:
        q["err"] = err
    if _back():
        q["back"] = _back()
    return q


def _active_search():
    """(sf, sd) from the URL on GET, or hidden fields on POST — so Save/Skip
    keep the match set until Clear."""
    src = request.form if request.method == "POST" else request.args
    return (src.get("sf") or "").strip(), (src.get("sd") or "").strip()


def match_nav(matches, cur_id):
    """(prev_id, next_id) inside the match list. None at the ends of the set."""
    if not matches:
        return None, None
    if cur_id not in matches:
        return None, matches[0]
    i = matches.index(cur_id)
    return (matches[i - 1] if i > 0 else None,
            matches[i + 1] if i < len(matches) - 1 else None)


@labs_bp.get("/")
def index():
    with connect() as conn, conn.cursor() as cur:
        first, _, _, _, total = nav(cur)
    if first is None:
        return page(render_template_string(
            DONE, headline="No records.", detail=f"{REPORTS} is empty.", next_url=None))
    return redirect(url_for(".edit", rep_id=first))


@labs_bp.get("/search")
def search():
    """Spyglass / Search-Next / Clear / Go-to-#. Separate from the edit POST so
    searching never accidentally saves. Criteria live in the URL (sf, sd) so they
    stick until Clear — including across Save/Skip/Delete."""
    mode = request.args.get("mode", "first")
    sf = (request.args.get("sf") or "").strip()
    sd = (request.args.get("sd") or "").strip()
    from_id = request.args.get("from_id", type=int)
    at_end = request.args.get("at_end") == "1"
    goto_raw = (request.args.get("goto") or "").strip()

    if mode == "clear":
        if from_id:
            return redirect(url_for(".edit", rep_id=from_id, **_search_q()))
        return redirect(url_for(".index"))

    # Jump to 1-based position: all records, or within the active match set.
    if mode == "goto":
        stay = from_id
        try:
            n = int(goto_raw)
        except (TypeError, ValueError):
            if stay is None:
                with connect() as conn, conn.cursor() as cur:
                    stay, _, _, _, _ = nav(cur)
            if stay is None:
                return redirect(url_for(".index"))
            return redirect(url_for(
                ".edit", rep_id=stay,
                **_search_q(sf, sd, err="enter a whole record number")))
        with connect() as conn, conn.cursor() as cur:
            if sf or sd:
                try:
                    matches = find_matching_ids(cur, sf, sd)
                except ValueError as e:
                    stay = stay or nav(cur)[0]
                    return redirect(url_for(
                        ".edit", rep_id=stay, **_search_q(sf, sd, err=str(e))))
                if not matches:
                    stay = stay or nav(cur)[0]
                    return redirect(url_for(
                        ".edit", rep_id=stay,
                        **_search_q(sf, sd, err="No matching records.")))
                if n < 1 or n > len(matches):
                    stay = stay if stay in matches else matches[0]
                    return redirect(url_for(
                        ".edit", rep_id=stay,
                        **_search_q(sf, sd,
                                    err=f"enter a match number from 1 to {len(matches)}")))
                return redirect(url_for(".edit", rep_id=matches[n - 1],
                                        **_search_q(sf, sd)))
            _, _, _, _, total = nav(cur)
            if total == 0:
                return redirect(url_for(".index"))
            if n < 1 or n > total:
                stay = stay or nav(cur)[0]
                return redirect(url_for(
                    ".edit", rep_id=stay,
                    **_search_q(err=f"enter a record number from 1 to {total}")))
            target = id_at_position(cur, n)
            if target is None:
                stay = stay or nav(cur)[0]
                return redirect(url_for(
                    ".edit", rep_id=stay,
                    **_search_q(err=f"enter a record number from 1 to {total}")))
            return redirect(url_for(".edit", rep_id=target, **_search_q()))

    if not sf and not sd:
        stay = from_id
        if stay is None:
            with connect() as conn, conn.cursor() as cur:
                stay, _, _, _, _ = nav(cur)
        if stay is None:
            return redirect(url_for(".index"))
        return redirect(url_for(".edit", rep_id=stay,
                                **_search_q(err="enter a facility and/or report date")))

    try:
        with connect() as conn, conn.cursor() as cur:
            matches = find_matching_ids(cur, sf, sd)
            if from_id is None:
                from_id, _, _, _, _ = nav(cur)
    except ValueError as e:
        stay = from_id or 1
        return redirect(url_for(".edit", rep_id=stay, **_search_q(sf, sd, err=str(e))))

    if not matches:
        stay = from_id
        if stay is None:
            return redirect(url_for(".index"))
        return redirect(url_for(".edit", rep_id=stay,
                                **_search_q(sf, sd, err="No matching records.")))

    if mode == "next" and from_id in matches:
        idx = matches.index(from_id)
        if idx < len(matches) - 1:
            return redirect(url_for(".edit", rep_id=matches[idx + 1], **_search_q(sf, sd)))
        # On the last match: first Next shows End; Next again wraps to first.
        if at_end:
            return redirect(url_for(".edit", rep_id=matches[0], **_search_q(sf, sd)))
        return redirect(url_for(".edit", rep_id=from_id,
                                **_search_q(sf, sd, at_end=True, end_msg=True)))

    # mode=first, or Next when current id isn't in the match set
    return redirect(url_for(".edit", rep_id=matches[0], **_search_q(sf, sd)))


@labs_bp.route("/report/<int:rep_id>", methods=["GET", "POST"])
def edit(rep_id):
    sf, sd = _active_search()
    searching = bool(sf or sd)

    with connect() as conn:
        with conn.cursor() as cur:
            _, prev_id, next_id, pos, total = nav(cur, rep_id)
            matches = []
            if searching:
                try:
                    matches = find_matching_ids(cur, sf, sd)
                    prev_id, next_id = match_nav(matches, rep_id)
                except ValueError:
                    searching, matches = False, []
                    sf, sd = "", ""

        if request.method == "POST":
            # action = <save|skip>_<prev|next|exit> | delete. Save actions write first
            # (and, on bad input, stay on the record showing the error) before navigating.
            # While searching, prev/next/delete targets stay inside the match set.
            action = request.form.get("action", "skip_next")
            sq = _search_q(sf, sd)

            if action == "delete":
                # Confirm already happened in the browser (Cancel = stay put, no POST).
                # Prefer the next match (or next record); if none, fall back to previous.
                target = next_id if next_id is not None else prev_id
                try:
                    delete_report(conn, rep_id)
                except Exception as e:
                    conn.rollback()
                    return render_edit(conn, rep_id, prev_id, next_id, pos, total,
                                       msg=f"Not deleted — {e}", msg_kind="err",
                                       sf=sf, sd=sd)
                if target is None:
                    return page(render_template_string(
                        DONE, headline="Record deleted.",
                        detail=("No more matching records." if searching
                                else f"{REPORTS} is now empty."),
                        next_url=None))
                return redirect(url_for(".edit", rep_id=target, **_search_q(sf, sd, deleted=True)))

            do_save = action.startswith("save_")
            # Bare "exit" (legacy) and "skip_exit" / "save_exit" all mean leave.
            # Without this, action=exit has no "_" and was misread as "next".
            if action == "exit" or action.endswith("_exit"):
                direction = "exit"
            elif "_" in action:
                direction = action.split("_", 1)[1]
            else:
                direction = "next"

            if do_save:
                try:
                    apply_edits(conn, rep_id, request.form)
                except Exception as e:               # bad date, bad numeric, missing field
                    conn.rollback()
                    return render_edit(conn, rep_id, prev_id, next_id, pos, total,
                                       msg=f"Not saved — {e}", msg_kind="err",
                                       sf=sf, sd=sd)

            if direction == "exit":
                # back=albert (and return_to) are honored by exit_nav; otherwise home.
                return exit_nav.leave_redirect("home", module="labs")

            target = prev_id if direction == "prev" else next_id
            if target is None:                       # already at an end of the (match) set
                verb = "Saved." if do_save else "Skipped (not saved)."
                edge = "first" if direction == "prev" else "last"
                scope = "matching record" if searching else "lab report"
                return page(render_template_string(
                    DONE, headline=f"{verb} That was the {edge} {scope}.",
                    detail=(f"There are no more {'matches' if searching else 'lab reports'} "
                            f"{'before' if edge=='first' else 'after'} this one."
                            + (" Clear the search to browse all records." if searching else "")),
                    next_url=url_for(".edit", rep_id=rep_id, **sq)),
                    pos=f"record {pos} of {total}")
            return redirect(url_for(".edit", rep_id=target, **sq))

        deleted = request.args.get("deleted") == "1"
        end_msg = request.args.get("end") == "1"
        err = request.args.get("err")
        if err:
            msg, kind = err, "err"
        elif deleted:
            msg, kind = "Record deleted.", "ok flash"
        elif end_msg:
            msg, kind = "End", "ok flash"
        else:
            msg, kind = None, "ok"
        return render_edit(conn, rep_id, prev_id, next_id, pos, total,
                           msg=msg, msg_kind=kind, sf=sf, sd=sd)


def render_edit(conn, rep_id, prev_id, next_id, pos, total, msg=None, msg_kind="ok",
                sf=None, sd=None):
    if sf is None and sd is None:
        sf, sd = _active_search()
    sf, sd = (sf or "").strip(), (sd or "").strip()
    at_end = request.args.get("at_end") == "1"
    searching = bool(sf or sd)
    match_pos, match_total = 0, 0

    with conn.cursor() as cur:
        rep_cols = editable_columns(cur, REPORTS)
        res_cols = editable_columns(cur, RESULTS)
        cur.execute(f"SELECT * FROM {REPORTS} WHERE id = %s", (rep_id,))
        rep = cur.fetchone()
        if rep is None:
            return redirect(url_for(".index"))
        cur.execute(f"SELECT * FROM {RESULTS} WHERE report_id = %s ORDER BY id", (rep_id,))
        results = cur.fetchall()
        patient = patient_store.fetch_patient(cur, rep.get("patient_id"))
        if patient and patient.get("birthdate") is not None:
            patient["birthdate"] = patient["birthdate"].isoformat()
        if searching:
            try:
                matches = find_matching_ids(cur, sf, sd)
                match_total = len(matches)
                if rep_id in matches:
                    match_pos = matches.index(rep_id) + 1
                # Keep bottom Prev/Next aligned with the match set on every render.
                prev_id, next_id = match_nav(matches, rep_id)
            except ValueError:
                searching = False

    body = render_template_string(
        EDIT, rep=rep, rep_cols=rep_cols, res_cols=res_cols, results=results,
        auto=AUTO, msg=msg, msg_kind=msg_kind, patient=patient,
        prev_id=prev_id, next_id=next_id, sf=sf, sd=sd, at_end=at_end,
        searching=searching, match_pos=match_pos, match_total=match_total,
        browse_total=(match_total if searching else total), back=_back(),
        original_link=lambda rid: __import__("originals").link_html("lab", rid))
    return page(body, pos=f"record {pos} of {total}")


