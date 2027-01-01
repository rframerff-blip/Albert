#!/usr/bin/env python3
"""
lab_intake.py  --  local web verification & entry screen for the lab pipeline.

A browser front-end for the same workflow you run at the terminal: upload a lab
photo, let the pipeline pre-fill what it can, you verify / correct / add what's
missing, then save and (optionally) load into Postgres. The form review IS the
dry-run gate -- nothing reaches the database until you say so.

  upload  ->  lab_extract --dry-run (table path + flat fallback)  ->  pre-filled form
          ->  you fix the blanks it flags  ->  Save (writes JSON + renames image)
          ->  Check database (load_labs --dry-run)  ->  Add to database (commit)

Runs in your 3.14 env (same one lab_extract uses); it shells out to lab_extract
and load_labs exactly the way you do by hand, so there is one pipeline, not two.

RUN
    pip install flask --break-system-packages          # once
    python3 lab_intake.py                              # serves http://127.0.0.1:5000
    # options: --port, --model, --date-format, --project-dir, --python,
    #          --paddle-python, --out-dir, --extract-flags "--stub" (for a dry demo)
"""
import argparse
import base64
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile

from flask import Flask, Blueprint, request, render_template_string, redirect, url_for, abort

import albert_runtime
import lab_extract            # reuse: build_summary, canon_facility, canonical_name, unique_path
import table_parse            # reuse: canon_name, norm_unit
import patient_store          # patient identity, birthdate parsing, derived age
import albert_settings

DB_NAME = albert_settings.hippo_db()

bp = Blueprint("lab", __name__)   # mounted at /lab by both the standalone app and the front door
CFG = {}                      # filled from argv in main(), or by the front door
PENDING = {}                  # token -> {path, filename, ext}: files the front door staged for verify


def _csrf_token():
    """Flask-WTF token when this app has CSRF configured; else empty (standalone)."""
    try:
        from flask import current_app, has_request_context
        from flask_wtf.csrf import generate_csrf
        if has_request_context() and current_app.secret_key:
            return generate_csrf()
    except Exception:
        return ""
    return ""


@bp.context_processor
def _inject_csrf():
    return {"csrf_token": _csrf_token()}


# (field key, human label shown on screen). Order = reading order on the form.
HEADER_FIELDS = [
    ("facility",            "Clinic / lab name"),
    ("panel_category",      "Panel"),
    ("test_date",           "Draw date  (YYYY-MM-DD)"),
    ("report_date",         "Report date  (YYYY-MM-DD)"),
    ("sample_id",           "Sample / accession #"),
    ("ordering_physician",  "Ordering physician"),
    ("narrative",           "Notes"),
]
# What the loader needs to be useful. report_date auto-fills from the draw date,
# so it isn't required here.
REQUIRED = {"facility", "panel_category", "test_date"}


def _patient_prefill():
    """(prefill_dict, [existing patients]) for the verify form. Prefill defaults to the
    seed patient so the common single-patient case is one confirm; the list feeds a
    datalist so switching to another known patient is a click. DB read only -- the
    actual patient write happens in load_labs when you commit."""
    prefill = patient_store.default_patient()
    patients = []
    try:
        import psycopg
        with psycopg.connect(dbname=DB_NAME) as conn, conn.cursor() as cur:
            cur.execute("SELECT first_name, last_name, birthdate FROM patients "
                        "ORDER BY last_name, first_name")
            for first, last, bd in cur.fetchall():
                patients.append({"first_name": first, "last_name": last,
                                 "birthdate": bd.isoformat() if bd else ""})
    except Exception:
        pass
    if patients:                          # prefer the most recently seeded/only patient
        prefill = patients[0]
    return prefill, patients


# --------------------------------------------------------------------------- styling
CSS = """
:root{
  --bg:#f5f7f9; --surface:#fff; --ink:#18222e; --muted:#5b6675; --line:#e3e7ec;
  --teal:#0f6f68; --teal-ink:#0b524c; --amber:#a85a06; --amber-bg:#fdf2e2;
  --amber-line:#eecb94; --ok:#2c7a4d; --danger:#b23b3b;
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box} html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:880px;margin:0 auto;padding:32px 20px 80px}
h1{font-size:24px;margin:0 0 2px;letter-spacing:-.01em}
.sub{color:var(--muted);margin:0 0 24px;font-size:14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;
  padding:22px 22px 24px;margin:18px 0;box-shadow:0 1px 2px rgba(20,30,45,.04)}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;
  color:var(--muted);margin:0 0 16px;font-weight:600}
label{display:block;font-size:13px;color:var(--muted);margin:0 0 5px}
input[type=text],input[type=file],select,textarea{
  width:100%;padding:9px 11px;border:1px solid var(--line);border-radius:8px;
  font:15px/1.4 inherit;background:#fff;color:var(--ink)}
input.data{font-family:var(--mono)}
textarea{min-height:54px;resize:vertical}
:focus-visible{outline:2px solid var(--teal);outline-offset:1px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px 18px}
.full{grid-column:1/-1}
.field.need input,.field.need textarea{border-color:var(--amber-line);
  background:var(--amber-bg)}
.tag{display:inline-block;font-size:11px;font-weight:600;letter-spacing:.03em;
  padding:1px 7px;border-radius:99px;margin-left:7px;vertical-align:1px}
.tag.need{color:var(--amber);background:var(--amber-bg);border:1px solid var(--amber-line)}
.banner{border-radius:10px;padding:13px 16px;margin:0 0 18px;font-size:14px}
.banner.warn{background:var(--amber-bg);border:1px solid var(--amber-line);color:var(--amber)}
.banner.ok{background:#eaf6ee;border:1px solid #bfe2cd;color:var(--ok)}
.banner.note{background:#eef3f8;border:1px solid #d3e0ec;color:#3a5673}
.banner b{font-weight:700}
table{width:100%;border-collapse:collapse}
th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.05em;
  color:var(--muted);font-weight:600;padding:0 8px 8px}
td{padding:4px 8px 4px 0;vertical-align:top}
td input{padding:7px 9px}
.rowx{border:none;background:none;color:var(--muted);cursor:pointer;font-size:18px;
  line-height:1;padding:6px}
.rowx:hover{color:var(--danger)}
.addrow{margin-top:10px;background:none;border:1px dashed var(--line);color:var(--muted);
  border-radius:8px;padding:8px 12px;cursor:pointer;font-size:14px}
.addrow:hover{border-color:var(--teal);color:var(--teal)}
.actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin-top:6px}
button.go,a.go{appearance:none;border:none;border-radius:9px;padding:11px 18px;
  font:600 15px inherit;cursor:pointer;text-decoration:none;display:inline-block}
.go.primary{background:var(--teal);color:#fff}
.go.primary:hover{background:var(--teal-ink)}
.go.ghost{background:#fff;color:var(--ink);border:1px solid var(--line)}
.go.ghost:hover{border-color:var(--muted)}
.go.commit{background:var(--ok);color:#fff}
.hint{font-size:13px;color:var(--muted);margin:8px 0 0}
pre{background:#0f1722;color:#d7e2ef;border-radius:10px;padding:16px;overflow:auto;
  font:13px/1.5 var(--mono);margin:0}
.mono{font-family:var(--mono)}
.small{font-size:13px;color:var(--muted)}
/* Result rows: wrap labeled fields instead of a 6-column table that
   squishes every input to a few characters on a phone. Same idea as
   the Lab Records Database editor (flex-wrap cards), with generous
   min-widths so short values stay typable. */
.res-board{width:100%}
.res-row{display:flex;flex-wrap:wrap;align-items:flex-end;
  gap:12px 16px;width:100%;padding:14px 0;border-bottom:1px solid var(--line)}
.res-field{display:flex;flex-direction:column;flex:1 1 8em;
  min-width:6em;max-width:100%}
.res-field label{margin:0 0 4px}
.res-field input[type=text]{width:100%;min-width:0}
.res-field-test{flex:2 1 14em;min-width:12em}
.res-field-value{flex:1 1 8em;min-width:7em}
.res-field-unit{flex:1 1 7em;min-width:6em}
.res-field-ref{flex:1 1 11em;min-width:9em}
.res-field-flag{flex:0 1 6em;min-width:5em}
.res-field-remove{flex:0 0 auto;min-width:0}
.res-remove-label{visibility:hidden}
@media (max-width:640px){
  .res-field-test,.res-field-value,.res-field-unit,.res-field-ref{
    flex:1 1 100%;min-width:100%}
  .res-field-flag{flex:1 1 8em;min-width:8em}
}
"""

PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{{ title }}</title><style>{{ css|safe }}</style></head>
<body><div class=wrap>
<h1>Lab intake</h1>
<p class=sub>Verify what the reader pulled, fill anything it flags, then save.</p>
{{ body|safe }}
</div></body></html>"""


def page(title, body):
    return render_template_string(PAGE, title=title, css=CSS, body=body)


# --------------------------------------------------------------------------- upload
UPLOAD = """
<form class=card method=post action="{{ url_for('lab.extract') }}" enctype="multipart/form-data">
{% if csrf_token|default('') %}<input type="hidden" name="csrf_token" value="{{ csrf_token }}">{% endif %}
  <h2>1 &middot; Choose a report</h2>
  <div class=grid>
    <div class="field full"><label>Lab report image or PDF</label>
      <input type=file name=report accept="image/*,.pdf" required></div>
    <div class=field><label>Structurer model</label>
      <input type=text name=model value="{{ model }}" class=data></div>
    <div class=field><label>Date format on the report</label>
      <select name=date_format>
        <option value=mdy {{ 'selected' if date_fmt=='mdy' }}>mm/dd/yy (US / PH)</option>
        <option value=dmy {{ 'selected' if date_fmt=='dmy' }}>dd/mm/yy</option>
      </select></div>
  </div>
  <div class=actions style="margin-top:18px">
    <button class="go primary" type=submit>Read the report</button>
    <span class=hint>Runs the reader without writing anything &mdash; you review next.</span>
  </div>
</form>
<p class=small>Recurring labs come back mostly filled &mdash;
you just confirm. A lab the reader doesn't know comes back partly blank, with the
missing fields marked for you to type in.</p>
"""


@bp.get("/")
def index():
    body = render_template_string(UPLOAD, model=CFG["model"], date_fmt=CFG["date_fmt"])
    return page("Lab intake", body)


# --------------------------------------------------------------------------- extract
def _command(script, *args):
    return albert_runtime.python_command(os.path.join(CFG["project_dir"], script), *args,
                                         interpreter=CFG["python"])


def _run_extract(img_path):
    """Run lab_extract --dry-run and return (report_dict, rename_line, note)."""
    cmd = _command("lab_extract.py", img_path, "--model", CFG["model"],
                   "--date-format", CFG["date_fmt"], "--paddle-python",
                   CFG["paddle_python"], "--dry-run")
    if CFG.get("vision_model"):
        cmd += ["--vision-model", CFG["vision_model"]]
    cmd += CFG["extract_flags"]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=CFG["project_dir"])
    out, err = proc.stdout, proc.stderr
    if "{" not in out:
        raise RuntimeError("The reader did not return a report.\n\n"
                           + (err or out or "no output"))
    report = json.loads(out[out.index("{"):])
    rename = next((l.split("-> :")[-1].strip() for l in out.splitlines() if "-> :" in l), "")
    notes = [l for l in err.splitlines() if l.startswith("note:")]
    # a vision-fallback note outranks the routine "table path unavailable" one
    note = next((l for l in notes if "vision model" in l), notes[0] if notes else "")
    return report, rename, note


VERIFY = """
{% if missing %}
<div class="banner warn"><b>{{ missing|length }}
  field{{ '' if missing|length==1 else 's' }} need{{ 's' if missing|length==1 else '' }}
  your input:</b> {{ missing|join(', ') }}. They're highlighted below.</div>
{% else %}
<div class="banner ok"><b>All required fields were read.</b> Give them a look, then save.</div>
{% endif %}
{% if note %}<div class="banner note">{{ note }}</div>{% endif %}

<form method=post action="{{ url_for('lab.save') }}">
{% if csrf_token|default('') %}<input type="hidden" name="csrf_token" value="{{ csrf_token }}">{% endif %}
<input type=hidden name=img_path value="{{ img_path }}">
<input type=hidden name=ext value="{{ ext }}">
<input type=hidden name=draft value="{{ draft_b64 }}">
<input type=hidden name=token value="{{ token }}">

<div class=card>
  <h2>2 &middot; Patient</h2>
  <div class=grid>
    <div class=field><label>Patient first name</label>
      <input type=text name=patient_first list=patientlist value="{{ patient.first_name or '' }}"></div>
    <div class=field><label>Patient last name</label>
      <input type=text name=patient_last value="{{ patient.last_name or '' }}"></div>
    <div class=field><label>Birth date (YYYY-MM-DD)</label>
      <input type=text class=data name=patient_birthdate id=bdate
             value="{{ patient.birthdate or '' }}" oninput="ageOut()"></div>
    <div class=field><label>Age (computed)</label>
      <input type=text id=ageview class=data value="" readonly
             style="background:#f5f7f9;color:var(--muted)"></div>
  </div>
  <datalist id=patientlist>
    {% for p in patients %}<option value="{{ p.first_name }}">{{ p.last_name }}</option>{% endfor %}
  </datalist>
  <p class=hint>Age is derived from the birth date, never stored. A new name+birthdate
    creates a patient on save; an existing one is reused.</p>
</div>

<div class=card>
  <h2>3 &middot; Report details</h2>
  <div class=grid>
  {% for key,label in fields %}
    <div class="field {{ 'full' if key in ('narrative',) }} {{ 'need' if key in missing }}">
      <label>{{ label }}{% if key in missing %}<span class="tag need">needs you</span>{% endif %}</label>
      {% if key=='narrative' %}
        <textarea name="{{ key }}">{{ report.get(key) or '' }}</textarea>
      {% else %}
        <input type=text class=data name="{{ key }}" value="{{ report.get(key) or '' }}">
      {% endif %}
    </div>
  {% endfor %}
  </div>
  <p class=hint>Report date is left blank only if the reader couldn't find it; on save
  it copies the draw date.</p>
</div>

<div class=card>
  <h2>4 &middot; Results &mdash; {{ report.get('results')|length }} row(s)</h2>
  <div class="res-board" id=resrows>
  {% for r in report.get('results') %}
    <div class="res-row">
      <div class="res-field res-field-test">
        <label>Test</label>
        <input type=text name="test_name[]" value="{{ r.get('test_name') or '' }}">
      </div>
      <div class="res-field res-field-value">
        <label>Value</label>
        <input type=text class=data name="value_text[]" value="{{ r.get('value_text') or '' }}">
      </div>
      <div class="res-field res-field-unit">
        <label>Unit</label>
        <input type=text class=data name="unit[]" value="{{ r.get('unit') or '' }}">
      </div>
      <div class="res-field res-field-ref">
        <label>Reference</label>
        <input type=text class=data name="ref_range[]" value="{{ r.get('ref_range') or '' }}">
      </div>
      <div class="res-field res-field-flag">
        <label>Flag</label>
        <input type=text class=data name="flag[]" value="{{ r.get('flag') or '' }}">
      </div>
      <div class="res-field res-field-remove">
        <label class="res-remove-label">&nbsp;</label>
        <button type=button class=rowx title="remove row" onclick="this.closest('.res-row').remove()">&times;</button>
      </div>
    </div>
  {% endfor %}
  </div>
  <button type=button class=addrow onclick="addRow()">+ Add a row</button>
</div>

<div class=card>
  <h2>5 &middot; Save</h2>
  <p class=small>The summary is generated from the values above &mdash; it isn't edited
  by hand, so it always matches the data.</p>
  <div class=actions>
    <button class="go primary" type=submit>Save and check the database</button>
    <a class="go ghost" href="/">Start over</a>
  </div>
  <p class=hint>Save writes the file and renames the image. Nothing is added to the
  database yet &mdash; you'll see a preview and confirm on the next screen.</p>
</div>
</form>

<template id=rowtpl>
  <div class="res-row">
    <div class="res-field res-field-test">
      <label>Test</label>
      <input type=text name="test_name[]">
    </div>
    <div class="res-field res-field-value">
      <label>Value</label>
      <input type=text class=data name="value_text[]">
    </div>
    <div class="res-field res-field-unit">
      <label>Unit</label>
      <input type=text class=data name="unit[]">
    </div>
    <div class="res-field res-field-ref">
      <label>Reference</label>
      <input type=text class=data name="ref_range[]">
    </div>
    <div class="res-field res-field-flag">
      <label>Flag</label>
      <input type=text class=data name="flag[]">
    </div>
    <div class="res-field res-field-remove">
      <label class="res-remove-label">&nbsp;</label>
      <button type=button class=rowx title="remove row" onclick="this.closest('.res-row').remove()">&times;</button>
    </div>
  </div>
</template>
<script>
function addRow(){
  const t=document.getElementById('rowtpl');
  document.getElementById('resrows').appendChild(t.content.cloneNode(true));
}
function ageOut(){
  const m=(document.getElementById('bdate').value||'').match(/^(\\d{4})-(\\d{2})-(\\d{2})$/);
  const out=document.getElementById('ageview');
  if(!m){out.value='';return;}
  const b=new Date(+m[1],+m[2]-1,+m[3]), n=new Date();
  let a=n.getFullYear()-b.getFullYear();
  if(n.getMonth()<b.getMonth()||(n.getMonth()==b.getMonth()&&n.getDate()<b.getDate()))a--;
  out.value=(a>=0&&a<130)?a:'';
}
ageOut();
</script>
"""


def _verify_page(img_path, ext, token=""):
    """Run the reader on a saved file and render the verify form (shared by the
    upload path and the front-door handoff)."""
    report, _, note = _run_extract(img_path)
    report.setdefault("results", [])
    missing = [lbl for k, lbl in HEADER_FIELDS
               if k in REQUIRED and not (report.get(k) or "").strip()]
    draft_b64 = base64.b64encode(json.dumps(report).encode()).decode()
    patient, patients = _patient_prefill()
    body = render_template_string(VERIFY, report=report, fields=HEADER_FIELDS,
                                  missing=missing, note=note, img_path=img_path,
                                  ext=ext, draft_b64=draft_b64, token=token,
                                  patient=patient, patients=patients)
    return page("Verify report", body)


@bp.post("/extract")
def extract():
    f = request.files.get("report")
    if not f or not f.filename:
        abort(400, "No file uploaded.")
    CFG["model"] = request.form.get("model", CFG["model"]).strip() or CFG["model"]
    CFG["date_fmt"] = request.form.get("date_format", CFG["date_fmt"])
    ext = os.path.splitext(f.filename)[1] or ".jpg"
    fd, img_path = tempfile.mkstemp(suffix=ext, dir=CFG["work_dir"])
    os.close(fd)
    f.save(img_path)
    try:
        return _verify_page(img_path, ext)
    except Exception as e:
        back = f'<a class="go ghost" href="{url_for("lab.index")}">Back</a>'
        return page("Reader error", f'<pre>{e}</pre>{back}'), 200


@bp.get("/verify/<token>")
def verify(token):
    """Front-door handoff: the file was already staged into PENDING; verify it here.
    This is the necessary check for every lab -- corrections get caught and logged."""
    item = PENDING.get(token)
    if not item:
        abort(404, "That report is no longer staged (did the page expire?).")
    try:
        return _verify_page(item["path"], item["ext"], token)
    except Exception as e:
        back = f'<a class="go ghost" href="{url_for("lab.index")}">Back</a>'
        return page("Reader error", f'<pre>{e}</pre>{back}'), 200


# --------------------------------------------------------------------------- save
def _report_from_form(form):
    report = {k: (form.get(k) or "").strip() or None for k, _ in HEADER_FIELDS}
    names = form.getlist("test_name[]"); vals = form.getlist("value_text[]")
    units = form.getlist("unit[]"); refs = form.getlist("ref_range[]"); flags = form.getlist("flag[]")
    results = []
    for i, nm in enumerate(names):
        nm = (nm or "").strip()
        val = (vals[i] if i < len(vals) else "").strip()
        if not nm and not val:
            continue                                   # skip blank rows
        results.append({
            "test_name": table_parse.canon_name(nm),
            "value_text": val or None,
            "unit": table_parse.norm_unit((units[i] if i < len(units) else "").strip() or None),
            "ref_range": (refs[i] if i < len(refs) else "").strip() or None,
            "flag": (flags[i] if i < len(flags) else "").strip() or None,
        })
    report["facility"] = lab_extract.canon_facility(report["facility"])
    if not report["report_date"] and report["test_date"]:
        report["report_date"] = report["test_date"]
    report["results"] = results
    report["summary"] = lab_extract.build_summary(report)
    # patient the loader will upsert and link this report to (age is derived, not stored)
    report["patient"] = {
        "first_name": (form.get("patient_first") or "").strip() or None,
        "last_name": (form.get("patient_last") or "").strip() or None,
        "birthdate": (form.get("patient_birthdate") or "").strip() or None,
    }
    return report


def _decode_draft(b64):
    try:
        return json.loads(base64.b64decode(b64).decode())
    except Exception:
        return {}


def _diff_header(draft, final):
    """Per-field before/after for the scalar header fields -- the clean, easily
    aggregated signal (facility garble, missed dates, wrong sample id, etc.)."""
    changes = []
    for key, _ in HEADER_FIELDS:
        a = draft.get(key) or None
        b = final.get(key) or None
        if a != b:
            changes.append({"field": key, "from": a, "to": b})
    return changes


def _record_correction(draft, final, model, path):
    """Append one correction record to the JSONL log: the field-level header diff
    PLUS the complete draft and final, so later analysis can do fine-grained
    (row-level) work without us having to commit to a diff algorithm now. Logged on
    EVERY save -- a clean extraction (no changes) is signal too: it says the reader
    got this kind of report right."""
    dres = draft.get("results") or []
    fres = final.get("results") or []
    rec = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "source_image": final.get("source_image"),
        "facility": final.get("facility"),
        "model": model,
        "header_changes": _diff_header(draft, final),
        "results_changed": dres != fres,
        "n_results_draft": len(dres),
        "n_results_final": len(fres),
        "draft": draft,
        "final": final,
    }
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass
    return rec


REVIEW = """
{% if ok %}<div class="banner ok"><b>Saved.</b> File written to
  <span class=mono>{{ json_name }}</span>.</div>
{% else %}<div class="banner warn"><b>Saved the file, but the database check
  reported a problem.</b> Read it below before adding anything.</div>{% endif %}

{% if changed %}<div class="banner note"><b>Recorded {{ changed|length }}
  correction{{ '' if changed|length==1 else 's' }} for learning:</b>
  {{ changed|join(', ') }}. Logged with the original reading for later review.</div>
{% else %}<div class="banner note">No corrections needed &mdash; the reader had this
  one right. Logged as a clean read.</div>{% endif %}

<div class=card>
  <h2>Database preview &mdash; nothing added yet</h2>
  <p class=small>This is exactly what <span class=mono>load_labs --dry-run</span> reports.
  If it looks right, add it to the database.</p>
  <pre>{{ dryrun }}</pre>
</div>

<div class=card>
  <h2>Add to database</h2>
  <div class=actions>
    <form method=post action="{{ url_for('lab.commit') }}" style="display:inline">
{% if csrf_token|default('') %}<input type="hidden" name="csrf_token" value="{{ csrf_token }}">{% endif %}
      <input type=hidden name=json_path value="{{ json_path }}">
      <input type=hidden name=token value="{{ token }}">
      <button class="go commit" type=submit>Add to database</button>
    </form>
    <a class="go ghost" href="/">Done &mdash; keep the file only</a>
  </div>
  <p class=hint>"Keep the file only" leaves the JSON on disk; you can load it later
  by hand. Nothing is in the database until you click Add.</p>
</div>
"""


@bp.post("/save")
def save():
    report = _report_from_form(request.form)
    draft = _decode_draft(request.form.get("draft", ""))
    ext = request.form.get("ext", ".jpg")
    img_src = request.form.get("img_path", "")
    out_dir = CFG["out_dir"]
    os.makedirs(out_dir, exist_ok=True)
    json_path = lab_extract.unique_path(out_dir, lab_extract.canonical_name(report, ".json"))
    stem = os.path.splitext(os.path.basename(json_path))[0]
    report["source_image"] = stem + ext
    with open(json_path, "w") as fh:
        json.dump([report], fh, indent=2)
    if img_src and os.path.exists(img_src):
        try:
            shutil.copyfile(img_src, os.path.join(out_dir, stem + ext))
        except OSError:
            pass
        lab_extract.copy_to_photo_store(img_src, stem + ext)   # also -> Medical_Reports_Photos
    # capture what you changed, while it's free and unambiguous (the learning signal)
    corr = _record_correction(draft, report, CFG["model"], CFG["corrections_path"])
    changed = [next(lbl for k, lbl in HEADER_FIELDS if k == c["field"])
               for c in corr["header_changes"]]
    if corr["results_changed"]:
        changed.append("results")
    # database preview (the gate), shown but not committed
    proc = subprocess.run(
        _command("load_labs.py", "--file", json_path, "--dry-run"),
        capture_output=True, text=True, cwd=CFG["project_dir"])
    dryrun = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip() or "(no output)"
    body = render_template_string(REVIEW, ok=(proc.returncode == 0), dryrun=dryrun,
                                  json_path=json_path, json_name=os.path.basename(json_path),
                                  changed=changed, token=request.form.get("token", ""))
    return page("Saved", body)


DONE = """
{% if ok %}<div class="banner ok"><b>Added to the database.</b></div>
{% else %}<div class="banner warn"><b>The load reported a problem</b> &mdash; see below.
  Nothing partial is left; fix and try again.</div>{% endif %}
<div class=card><pre>{{ output }}</pre></div>
<a class="go primary" href="/">Read another report</a>
"""


@bp.post("/commit")
def commit():
    json_path = request.form.get("json_path", "")
    if not json_path or not os.path.exists(json_path):
        abort(400, "Saved file not found.")
    proc = subprocess.run(
        _command("load_labs.py", "--file", json_path),
        capture_output=True, text=True, cwd=CFG["project_dir"])
    output = (proc.stdout + ("\n" + proc.stderr if proc.stderr else "")).strip() or "(no output)"
    if proc.returncode == 0:
        token = request.form.get("token", "")
        entry = PENDING.get(token)
        # If this report came from a watched inbox folder, move the original to its
        # archive dir now that it's safely in the database (matches the CLI lifecycle).
        if entry and entry.get("archive_dir") and os.path.exists(entry.get("path", "")):
            os.makedirs(entry["archive_dir"], exist_ok=True)
            dest = lab_extract.unique_path(entry["archive_dir"], os.path.basename(entry["path"]))
            try:
                shutil.move(entry["path"], dest)
            except OSError:
                pass
        PENDING.pop(token, None)                          # off the to-do list once committed
    body = render_template_string(DONE, ok=(proc.returncode == 0), output=output)
    return page("Done", body)


# --------------------------------------------------------------------------- main
def main():
    home_default = albert_runtime.paddle_python()
    ap = argparse.ArgumentParser(description="Local web intake screen for the lab pipeline.")
    ap.add_argument("--project-dir", default=os.path.dirname(os.path.abspath(__file__)),
                    help="folder holding lab_extract.py / load_labs.py")
    ap.add_argument("--python", default=sys.executable, help="interpreter that runs lab_extract")
    ap.add_argument("--paddle-python", default=home_default)
    ap.add_argument("--out-dir", default=None, help="where saved JSON + renamed images go")
    ap.add_argument("--work-dir", default=None, help="scratch dir for uploads")
    ap.add_argument("--model", default="qwen2.5")
    ap.add_argument("--date-format", choices=["mdy", "dmy"], default="mdy")
    ap.add_argument("--extract-flags", default="", help='extra flags for lab_extract, e.g. "--stub"')
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    CFG.update(
        project_dir=os.path.abspath(args.project_dir),
        python=args.python, paddle_python=args.paddle_python,
        out_dir=os.path.abspath(args.out_dir or "Lab_Reports_Out"),   # cwd-relative
        work_dir=os.path.abspath(args.work_dir or tempfile.gettempdir()),
        model=args.model, date_fmt=args.date_format,
        extract_flags=args.extract_flags.split() if args.extract_flags else [],
    )
    CFG["corrections_path"] = os.path.abspath("corrections.jsonl")   # learning log at cwd root
    os.makedirs(CFG["out_dir"], exist_ok=True)
    app = Flask(__name__)
    app.register_blueprint(bp, url_prefix="/lab")
    app.add_url_rule("/", "root", lambda: redirect(url_for("lab.index")))
    print(f"lab intake -> http://{args.host}:{args.port}/lab   (out: {CFG['out_dir']})")
    app.run(host=args.host, port=args.port, debug=False)


if __name__ == "__main__":
    main()
