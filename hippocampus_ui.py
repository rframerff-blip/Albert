#!/usr/bin/env python3
"""
hippocampus_ui.py  --  the front door to the whole system, in one local web page.

INGEST   choose files -> each is auto-classified (conversation vs exact-value) ->
         routed to the pipeline that fits -> staged -> you give ONE confirm before
         anything hits the database. Minimal intervention: complete items just need
         the confirm; a lab missing a required field asks only for that field.

RETRIEVE one query box, three buttons -- lab reports (System B), conversations
         (System A), or combined (both, fused).

EXIT     stops the local server.

Classification today: images / PDFs -> lab report (exact-value -> System B);
JSON / text exports -> AI conversation (System A). Extend _classify as new types appear.

The lab pipeline is wired to the tools you've tested (lab_extract.py, load_labs.py).
The conversation-ingest command and the three retrieval commands are in the CONFIG
block below as COMMAND TEMPLATES -- point them at your actual System-A scripts; their
exact arguments are yours, not assumed here.

RUN
  pip install flask --break-system-packages
  python3 hippocampus_ui.py            # http://127.0.0.1:5000
  options: --port --model --paddle-python --python --project-dir --out-dir --extract-flags
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser

from flask import Flask, request, render_template_string, abort, redirect, url_for

import albert_runtime
import exit_nav
import lab_files

import lab_extract            # build_summary, canon_facility, canonical_name, unique_path
import table_parse            # canon_name, norm_unit
import lab_intake             # the lab verify+capture flow, mounted as a blueprint at /lab
import patient_store          # patient identity + list/add/update (multi-patient support)
import grok_export            # find/move xAI prod-grok-backend.json into AI_In
import claude_export          # find/move Anthropic conversations.json into AI_In
import gemini_export          # find/move Google Takeout Gemini MyActivity.html into AI_In
import ai_load_log            # AI-load.log summaries after Commit AIs

from blueprints.labs import labs_bp
from blueprints.drugs import drugs_bp
from blueprints.ask import ask_bp
from blueprints.workouts import workouts_bp
from blueprints.notes import notes_bp
from blueprints.purchasing import purchasing_bp
from blueprints.llm import llm_bp
from blueprints import voice as voice_mod
from blueprints.money import money_bp
from blueprints.money.routes import install_csrf
from blueprints.receipts import receipts_bp
from blueprints.general_documents import general_documents_bp
from blueprints.gcal_page import gcal_bp
from originals import originals_bp
import albert_settings

app = Flask(__name__)
CFG = {}
DB_NAME = albert_settings.hippo_db()
STAGE = {}                    # token -> list of staged item dicts (in-memory; local single-user)

# Sibling editors used to be separate Flask processes on ports 5002–5006. They are
# now Flask blueprints on this same app (see blueprints/), so navigation is just a
# relative url_for — works over Tailscale, no hardcoded 127.0.0.1 ports.
app.register_blueprint(labs_bp)
app.register_blueprint(drugs_bp)
app.register_blueprint(ask_bp)
app.register_blueprint(workouts_bp)
app.register_blueprint(notes_bp)
app.register_blueprint(purchasing_bp)
app.register_blueprint(llm_bp)
app.register_blueprint(voice_mod.voice_bp)
app.register_blueprint(money_bp)
app.register_blueprint(receipts_bp)
app.register_blueprint(general_documents_bp)
app.register_blueprint(gcal_bp)
app.register_blueprint(originals_bp)
app.register_blueprint(lab_intake.bp, url_prefix="/lab")

# ----------------------------------------------------------------- COMMAND TEMPLATES
# List form: each element is substituted with {py}/{proj}; the file or query is appended
# as the final argument (so spaces in a query are safe). EDIT to match your scripts.
CONV_INGEST_CMD = ["{py}", "{proj}/load_memories.py"]          # <- chain normalizer/chunk inside a wrapper if needed
RETRIEVE_CMDS = {
    "lab":          ["{py}", "{proj}/trend.py"],               # <- exact-value retrieval (System B)
    "conversation": ["{py}", "{proj}/recall.py"],              # <- semantic retrieval (System A)
    "combined":     ["{py}", "{proj}/retrieve_unified.py"],    # <- fused across both stores
}

# "Process AIs" -> normalizer.py. Parses a raw export for a KNOWN source and APPENDS
# to a combined normalized.json (de-duped by source+conversation_id). The UI detects
# each file's source and invokes:  NORMALIZER --<source> <raw_file> --out <normalized.json>
NORMALIZER = ["{py}", "{proj}/normalizer.py"]

# "Commit AIs" -> load_memories.py. Reads a normalized JSON and embeds each answer into
# the memories table (dedup via UNIQUE(source, conversation_id, answer_md5)). The JSON
# path is appended, so this runs:  load_memories.py --file <normalized.json>
AI_COMMIT_CMD = ["{py}", "{proj}/load_memories.py", "--no-log", "--file"]

# After loading, Commit AIs runs this ONCE to build paragraph-level chunk vectors for the
# newly-added memories (incremental: only parents with no chunks yet). This completes
# System A -- a memory isn't fully searchable until it's chunked.
AI_CHUNK_CMD = ["{py}", "{proj}/chunk_memories.py"]

AI_NORMALIZED = "normalized.json"     # the combined file the normalizer writes into AI_Json

LAB_EXTS = {".jpg", ".jpeg", ".png", ".pdf", ".tiff", ".tif", ".webp", ".heic"}
CONV_EXTS = {".json", ".txt", ".md", ".html", ".htm", ".jsonl"}
AI_EXTS = {".json", ".html", ".htm"}   # Claude/Grok = .json, Gemini = .html
REQUIRED = [("facility", "Clinic / lab name"), ("panel_category", "Panel"),
            ("test_date", "Draw date (YYYY-MM-DD)")]


def _command(template, *args):
    interpreter, *parts = (tok.replace("{py}", CFG["python"]).replace("{proj}", CFG["project_dir"])
                           for tok in template)
    return albert_runtime.python_command(*parts, *args, interpreter=interpreter)


def _classify(filename, path):
    """conversation (System A) vs lab (exact-value, System B). Today's two types only."""
    ext = os.path.splitext(filename)[1].lower()
    if ext in LAB_EXTS:
        return "lab"
    if ext in CONV_EXTS:
        return "conversation"
    # unknown extension: sniff for a JSON conversation export, else default conversation
    try:
        with open(path, "rb") as fh:
            head = fh.read(2048).lstrip()
        if head[:1] in (b"{", b"["):
            return "conversation"
    except OSError:
        pass
    return "conversation"


# ----------------------------------------------------------------- styling
from ui_css import CSS

SHELL = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{{ heading }}</title>
<style>{{ css|safe }}</style></head><body><div class=wrap>
<div class=top>
  <h1>{{ heading }}</h1>
  <div class=row style="gap:8px">
    {% if show_exit %}
    {% if top_level %}
    <form method=post action="{{ url_for('stop_server') }}" style="margin:0"
          onsubmit="return confirmStopHippocampus(this)">
      <input type=hidden name=confirm value="">
      <button class=exit type=submit>Exit</button>
    </form>
    {% elif leave_endpoint %}
    <form method=post action="{{ url_for(leave_endpoint) }}" style="margin:0">
      {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
      <button class=exit type=submit>Exit</button>
    </form>
    {% else %}
    <form method=get action="{{ url_for('home') }}" style="margin:0">
      <button class=exit type=submit>Exit</button>
    </form>
    {% endif %}
    {% endif %}
  </div>
</div>
{% if show_sub %}
<p class=sub>One front door: take things in, or pull things back out.</p>
{% endif %}
{{ body|safe }}</div>
<script>
(function(){var b=document.querySelector('.banner.flash');
if(b)setTimeout(function(){b.remove();},2000);})();
function confirmStopHippocampus(form){
  var a=prompt("Are you sure you want to stop Hippocampus?");
  if(a==null) return false;
  a=String(a).trim().toLowerCase();
  if(a==="y"||a==="yes"){ form.confirm.value="yes"; return true; }
  return false;
}
</script>
</body></html>"""


def page(body, top_level=False, show_exit=True, heading="Hippocampus",
         show_sub=True, leave_endpoint=None, exit_to=""):
    """Wrap a front-door subpage. Only the home screen (top_level=True) has
    the Exit that stops the server; every other screen's Exit returns home
    unless `leave_endpoint` is set, in which case Exit posts there and
    honors return_to (e.g. back to Albert).
    `heading` is the top-bar title. Archive Labs lives on the home Medical
    card, not in this chrome.
    """
    return render_template_string(
        SHELL, css=CSS, body=body, top_level=top_level, show_exit=show_exit,
        heading=heading, show_sub=show_sub, leave_endpoint=leave_endpoint,
        exit_to=exit_to)


HOME = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
{% if ask_name %}
<div class=card>
  <h2>Your name</h2>
  <p class=small style="margin-top:0">Optional. Albert uses this in conversation. You can skip and set it later in the settings file.</p>
  <form method=post action="{{ url_for('save_user_name') }}">
    <div class=row>
      <input type=text name=name maxlength=80 autocomplete=name placeholder="Your name">
      <button class="btn primary" type=submit>Save</button>
      <button class="btn ghost" type=submit name=skip value=1>Skip</button>
    </div>
  </form>
</div>
{% endif %}
<div class=card>
  <h2>Ask</h2>
  <p class=small style="margin-top:0">Conversational questions over everything
    &mdash; labs (live SQL), saved AI knowledge, your notes, or the frontier AI
    for what's new. Answered from the query cache when a validated match exists; only
    novel questions cost an AI call.</p>
  <div class=row>
    <a class="btn primary" href="{{ url_for('ask.home') }}">Ask a question &rarr;</a>
    <a class="btn ghost" href="{{ url_for('last_qa') }}">Last Q&amp;A Pair &rarr;</a>
    <a class="btn ghost" href="{{ url_for('llm.home') }}">Local LLM servers &rarr;</a>
  </div>
  <p class=hint>Same app, different path; <b>Exit</b> brings you back here.
    Validated SQL is cached automatically; answers are cached only via
    &ldquo;Save this Q&amp;A&rdquo;. Last Q&amp;A pair: most recently loaded turn,
    plus newest ask-date coverage per AI.</p>
</div>

<div class=card>
  <h2>Albert</h2>
  <label>Talk to Hippocampus &mdash; tap, speak, hear the answer</label>
  <div class=row style="margin-top:14px">
    <a class="btn primary" href="{{ url_for('voice.page') }}">Albert &rarr;</a>
    <span class=hint>Works in any browser (phone, Mac, here). Add it to your home screen.
      Answers only from notes and validated queries; say &ldquo;Ask Claude &hellip;&rdquo; for the cloud.</span>
  </div>
</div>

<div class=card>
  <h2>Notes</h2>
  <label>The catchall &mdash; phone numbers, names, goals, appointments</label>
  <div class=row style="margin-top:14px">
    <a class="btn primary" href="{{ url_for('notes.index') }}">Notes &rarr;</a>
    <span class=hint>Searchable by meaning from Ask. Edit, add, or delete anytime.</span>
  </div>
</div>

<div class=card>
  <h2>Calendar</h2>
  <label>Google Calendar &mdash; upcoming events and reminders</label>
  <div class=row style="margin-top:14px">
    <a class="btn primary" href="{{ url_for('gcal.index') }}">Calendar &rarr;</a>
    <a class="btn ghost" href="{{ url_for('gcal.connect') }}" target="_blank" rel="noopener" title="Sign in to Google Calendar again (opens Google in a new tab)">Reconnect</a>
    <a class="btn ghost" href="{{ url_for('drugs.calendar') }}">Drug calendar</a>
    <a class="btn ghost" href="{{ url_for('workouts.calendar') }}">Workout calendar</a>
    <span class=hint>Connect once, then say &ldquo;remind me to ... tomorrow at 3&rdquo; or &ldquo;what's on my calendar today&rdquo;.</span>
  </div>
</div>

<div class=card>
  <h2>Financial</h2>
  <div class=row style="align-items:flex-start">
    <a class="btn primary" href="{{ url_for('money.index') }}">Money Machine &rarr;</a>
    <div class=btn-stack style="align-self:flex-start">
      <a class="btn primary" href="{{ url_for('purchasing.index') }}">Purchasing &rarr;</a>
      <a class="btn primary" href="{{ url_for('receipts.index') }}">Receipts &rarr;</a>
    </div>
    <a class="btn primary" href="{{ url_for('general_documents.index') }}">General Documents &rarr;</a>
  </div>
  <p class=hint>Money Machine: paper calls, locked at the next US open, then graded.
    No orders. Purchasing: orders for DrugMaster &mdash; saved here, sent through
    GrokSlack. Receipts: import from <span class=mono>receipts_in/</span>, verify OCR
    fields, search saved expenses. General Documents: import images and PDFs from
    <span class=mono>documents_in/</span>, read them into text, title and file them,
    search by Title, Group Code or Document Number.</p>
</div>

<div class=card>
  <h2>Medical</h2>
  <p class=small style="margin-top:0">Open a focused editor. Each lives under this
    same app; its <b>Exit</b> brings you back here.</p>
  <div class=row>
    <a class="btn primary" href="{{ url_for('patients') }}">Patients &rarr;</a>
    <div class=btn-stack>
      <a class="btn primary" href="{{ url_for('labs.index') }}">Lab Records Database &rarr;</a>
      <form method=get action="{{ url_for('archive_labs') }}" style="margin:0">
        <button class=ghost type=submit style="padding:7px 13px;font-size:14px">Archive Labs</button>
      </form>
    </div>
    <a class="btn primary" href="{{ url_for('drugs.tracking') }}">Drug database &rarr;</a>
    <a class="btn primary" href="{{ url_for('workouts.log') }}">Workout database &rarr;</a>
  </div>
  <p class=hint>Patients: who lab reports belong to; age is computed from birth date,
    and the patient key never changes. Lab records: fix committed reports, patients
    and results. Drug database: the drug masterlist plus each patient's medication
    courses and log. Workout database: exercises, routines, and workout logs.</p>
</div>

<div class=card>
  <h2>Take in</h2>
  <div>
    <label>Process lab reports already sitting in the inbox folder</label>
    <form method=post action="/ingest_inbox">
      <div class=row style="margin-top:8px">
        <button class=ghost type=submit>Process Lab_Reports_In &rarr;</button>
        <span class=hint>Reads every report in <span class=mono>Lab_Reports_In/</span>;
          each still goes through the verify check, and its original moves to
          <span class=mono>Lab_Reports_Processed/</span> once committed.</span>
      </div>
    </form>
  </div>
  <div style="border-top:1px solid var(--line);margin:18px 0 0;padding-top:16px">
    <label>&hellip; or process AI conversation exports sitting in the AI inbox</label>
    <div class=row style="margin-top:8px">
      <a class="btn ghost" href="{{ url_for('grok_import_page') }}">Import Grok export &rarr;</a>
      <a class="btn ghost" href="{{ url_for('claude_import_page') }}">Import Claude export &rarr;</a>
      <a class="btn ghost" href="{{ url_for('gemini_import_page') }}">Import Gemini export &rarr;</a>
    </div>
    <p class=hint>Grok: <span class=mono>prod-grok-backend.json</span>.
      Claude: <span class=mono>conversations.json</span>.
      Gemini: Takeout <span class=mono>MyActivity.html</span> (Gemini Apps).
      All land in <span class=mono>AI_In/</span>.</p>
    <form method=post action="/process_ais" style="margin-top:12px">
      <div class=row>
        <button class=ghost type=submit>Process AIs &rarr;</button>
        <span class=hint>Normalizes each export in <span class=mono>AI_In/</span>
          (Claude <span class=mono>.json</span>, Grok <span class=mono>.json</span>,
          Gemini <span class=mono>.html</span> &mdash; source auto-detected) into
          <span class=mono>AI_Json/normalized.json</span>, then moves each original to
          <span class=mono>AIOut/</span>.</span>
      </div>
    </form>
    <form method=post action="/commit_ais" style="margin-top:12px">
      <div class=row>
        <button class=commit type=submit>Commit AIs &rarr;</button>
        <span class=hint>Embeds every JSON in <span class=mono>AI_Json/</span> into the
          <span class=mono>memories</span> table, builds the paragraph
          <span class=mono>chunks</span>, then files the JSON into
          <span class=mono>Json_Out/</span> marked <span class=mono>_commit</span>.
          Load summary appends to
          <span class=mono>{{ ai_load_log_path }}</span>.</span>
      </div>
    </form>
  </div>
</div>

<div class=card>
  <h2>Support This Work</h2>
  <p class=small style="margin-top:0">Albert is free. If it helps you, you can support its development on Ko-fi.</p>
  <div class=row>
    <a class="btn ghost" href="https://ko-fi.com/lifefaithmatters" target="_blank" rel="noopener">Support on Ko-fi</a>
  </div>
</div>
"""



PATIENTS = """
<div class=card>
  <h2>Patients</h2>
  {% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
  <p class=small style="margin-top:0">Who lab reports belong to. Age is computed from
    birth date &mdash; never stored &mdash; and the key (patient_id) never changes, so
    editing a patient safely updates every report already linked to them.</p>
  {% for p in patients %}
  <form method=post action="/patients/save" class=patient-form>
    <input type=hidden name=patient_id value="{{ p.patient_id }}">
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <div class=patient-field>
      <input type=text name=name value="{{ ((p.first_name or '') ~ ' ' ~ (p.last_name or ''))|trim }}" autocomplete=name>
      <label class=under>Name</label>
    </div>
    <div class=patient-field>
      <input type=text class=data name=birthdate value="{{ p.birthdate_iso }}" placeholder="YYYY-MM-DD" autocomplete=off>
      <label class=under>Birthdate</label>
    </div>
    <div class=patient-field-row>
      <div class=patient-field>
        <div class=robox>{{ p.age if p.age is not none else '&mdash;'|safe }}</div>
        <label class=under>Age</label>
      </div>
      <div class=patient-field>
        <div class=robox>{{ p.report_count }}</div>
        <label class=under>Reports</label>
      </div>
      <button class="ghost patient-actions" type=submit>Save</button>
    </div>
  </form>
  {% endfor %}
  <form method=post action="/patients/add" class=patient-form>
    {% if exit_to %}<input type=hidden name=return_to value="{{ exit_to }}">{% endif %}
    <div class=patient-field>
      <input type=text name=name placeholder="Name (last name required)" required autocomplete=name>
      <label class=under>Name</label>
    </div>
    <div class=patient-field>
      <input type=text class=data name=birthdate placeholder="YYYY-MM-DD" autocomplete=off>
      <label class=under>Birthdate</label>
    </div>
    <div class=patient-field-row>
      <button class="primary patient-actions" type=submit>Add patient</button>
    </div>
  </form>
</div>
"""


def _home_page(msg=None, msg_kind="note", flash=None, flash_kind="ok"):
    """Render the front door. `flash` is the top-of-page banner
    (e.g. Archive Labs "Done.")."""
    return page(render_template_string(
        HOME,
        flash=flash, flash_kind=flash_kind,
        ask_name=albert_settings.name_prompt_needed(),
        ai_load_log_path=ai_load_log.default_log_path(
            CFG.get("project_dir") or os.path.dirname(os.path.abspath(__file__)))),
        top_level=True)


@app.post("/settings/name")
def save_user_name():
    if request.form.get("skip"):
        albert_settings.remember_name_skip()
    else:
        albert_settings.remember_user_name(request.form.get("name"))
    try:
        voice_mod.reload_persona()
    except Exception:
        pass
    return redirect(url_for("home"))


def _patients_page(msg=None, msg_kind="note"):
    """Patient editor. A DB hiccup degrades to an empty list + warning rather
    than a 500. Exit returns to Albert when opened with return_to=albert,
    otherwise to the front door. Never stops the server."""
    patients = []
    try:
        import psycopg
        with psycopg.connect(dbname=DB_NAME) as conn, conn.cursor() as cur:
            patients = patient_store.list_patients(cur)
    except Exception as e:
        if msg is None:
            msg, msg_kind = f"Could not read patients: {e}", "warn"
    exit_to = exit_nav.resolve_key("home", module="patients")
    return page(render_template_string(
        PATIENTS, patients=patients, msg=msg, msg_kind=msg_kind,
        exit_to=exit_to),
        heading="Patients", show_sub=False,
        leave_endpoint="patients_leave", exit_to=exit_to)


@app.get("/")
def home():
    return _home_page()


ARCHIVE_CONFIRM = """
<div class="banner note"><b>Archive Labs</b> &mdash; review what will be moved from
  <span class=mono>Lab_Reports_Out/</span> into <span class=mono>Medical_Archive/</span>
  (existing files will not be overwritten). Nothing has been moved yet.</div>
<div class=card>
  <h2>{{ files|length }} file(s) in Lab_Reports_Out</h2>
  {% if files %}
  <ul style="margin:0;padding-left:1.2em;max-height:360px;overflow:auto">
    {% for f in files %}<li class=fname style="margin:4px 0">{{ f }}</li>{% endfor %}
  </ul>
  <form method=post action="/archive_labs/confirm" class=row style="margin-top:18px">
    <button class=primary type=submit>Confirm archive</button>
    <a class="btn ghost" href="/">Cancel &mdash; leave files where they are</a>
  </form>
  {% else %}
  <p class=small style="margin:0">Nothing to archive &mdash; the folder is empty.</p>
  <div class=row style="margin-top:16px"><a class="btn primary" href="/">Back</a></div>
  {% endif %}
</div>
"""


def _lab_out_files():
    """Basenames currently sitting in Lab_Reports_Out (skips .DS_Store and dirs)."""
    out_dir = CFG.get("out_dir") or os.path.abspath("Lab_Reports_Out")
    if not os.path.isdir(out_dir):
        return out_dir, []
    names = sorted(
        n for n in os.listdir(out_dir)
        if not n.startswith(".") and os.path.isfile(os.path.join(out_dir, n))
        and not os.path.islink(os.path.join(out_dir, n)))
    return out_dir, names


@app.get("/archive_labs")
def archive_labs():
    """List Lab_Reports_Out and ask before moving files."""
    out_dir, files = _lab_out_files()
    if not os.path.isdir(out_dir):
        return _home_page(flash=f"Archive: {out_dir} does not exist.", flash_kind="warn")
    return page(render_template_string(ARCHIVE_CONFIRM, files=files))


@app.post("/archive_labs/confirm")
def archive_labs_confirm():
    """Move the reviewed folder's files into the local archive on either OS."""
    try:
        lab_files.transfer(CFG["out_dir"], os.path.abspath("Medical_Archive"))
        return _home_page(flash="Done.", flash_kind="ok flash")
    except OSError as e:
        return _home_page(flash=f"Archive failed: {e}", flash_kind="warn")


# ----------------------------------------------------------------- Grok export import
GROK_EXPORT_URL = "https://accounts.x.ai/data"
GROK_IMPORT = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>Import Grok export</b> &mdash; looks under
  <span class=mono>{{ downloads }}</span> for
  <span class=mono>prod-grok-backend.json</span> (the conversations file from the
  xAI data download). Confirm moves it into <span class=mono>AI_In/</span> for
  Process AIs. Nothing is moved until you confirm.</div>

<div class=card>
  <h2>Download (if you need a fresh export)</h2>
  <p class=small style="margin-top:0">Opens the official xAI page. After the ZIP
    unpacks, the chat file lands at
    <span class=mono>Downloads/ttl&hellip;/export_data/&lt;id&gt;/prod-grok-backend.json</span>.</p>
  <form method=post action="{{ url_for('grok_open_export') }}">
    <button class=ghost type=submit>Open xAI export page &rarr;</button>
  </form>
</div>

<div class=card>
  <h2>{{ exports|length }} export file(s) found</h2>
  {% if exports %}
  <form method=post action="{{ url_for('grok_import_confirm') }}">
    <table style="width:100%;border-collapse:collapse;margin:8px 0 14px">
      <thead><tr>
        <th style="text-align:left;font-size:11px;color:var(--muted)"> </th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">FILE</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">MODIFIED</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">SIZE</th>
      </tr></thead>
      <tbody>
      {% for f in exports %}
        <tr>
          <td style="padding:6px 4px;vertical-align:top">
            <input type=radio name=path value="{{ f.path }}" {{ 'checked' if loop.first }}></td>
          <td style="padding:6px 4px">
            <div class=fname>{{ f.name }}</div>
            <div class=small style="word-break:break-all">{{ f.parent }}</div></td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.mtime }}</td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.size }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <div class=row>
      <button class=primary type=submit>Confirm &mdash; move to AI_In</button>
      <a class="btn ghost" href="/">Cancel</a>
    </div>
  </form>
  {% else %}
  <p class=small>No <span class=mono>prod-grok-backend.json</span> found under Downloads.
    Download from xAI first, then refresh.</p>
  <div class=row>
    <a class="btn ghost" href="{{ url_for('grok_import_page') }}">Refresh</a>
    <a class="btn ghost" href="/">Back</a>
  </div>
  {% endif %}
</div>
"""


def _grok_import_page(flash=None, flash_kind="ok"):
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = grok_export.find_grok_exports(ddir)
    return page(render_template_string(
        GROK_IMPORT, exports=exports, downloads=ddir,
        flash=flash, flash_kind=flash_kind))


@app.get("/grok_import")
def grok_import_page():
    """List prod-grok-backend.json under Downloads; confirm before moving to AI_In."""
    return _grok_import_page()


@app.post("/grok_open_export")
def grok_open_export():
    """Open the official xAI data-download page in the local browser."""
    try:
        webbrowser.open(GROK_EXPORT_URL)
        return _grok_import_page(
            flash=f"Opened {GROK_EXPORT_URL}. After download + unzip, refresh this page.",
            flash_kind="note")
    except Exception as e:
        return _grok_import_page(flash=f"Could not open browser: {e}", flash_kind="warn")


@app.post("/grok_import/confirm")
def grok_import_confirm():
    """Move the chosen (or only) prod-grok-backend.json into AI_In."""
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = grok_export.find_grok_exports(ddir)
    allowed = {e["path"] for e in exports}
    src = request.form.get("path") or ""
    if src not in allowed:
        return _grok_import_page(flash="Choose an export from the list.", flash_kind="warn")
    ai_in = os.path.abspath(CFG.get("ai_in_dir") or "AI_In")
    try:
        dest = grok_export.move_to_ai_in(src, ai_in, unique_path_fn=unique_path_local)
    except Exception as e:
        return _grok_import_page(flash=f"Move failed: {e}", flash_kind="warn")
    return _home_page(
        flash=f"Done. Moved to AI_In/{os.path.basename(dest)} — run Process AIs next.",
        flash_kind="ok flash")


# ----------------------------------------------------------------- Claude export import
CLAUDE_EXPORT_URL = "https://claude.ai/settings/data-privacy-controls"
CLAUDE_IMPORT = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>Import Claude export</b> &mdash; looks under
  <span class=mono>{{ downloads }}</span> for
  <span class=mono>conversations.json</span> (Anthropic data export), either loose
  or inside a ZIP. Confirm moves/extracts it into <span class=mono>AI_In/</span>
  for Process AIs. Nothing changes until you confirm.</div>

<div class=card>
  <h2>Download (if you need a fresh export)</h2>
  <p class=small style="margin-top:0">Opens Claude <b>Settings &rarr; Privacy</b>.
    Click <b>Export data</b>; Anthropic emails a download link (24h). Unzip and leave
    the ZIP or <span class=mono>conversations.json</span> in Downloads.</p>
  <form method=post action="{{ url_for('claude_open_export') }}">
    <button class=ghost type=submit>Open Claude Privacy / Export data &rarr;</button>
  </form>
</div>

<div class=card>
  <h2>{{ exports|length }} export file(s) found</h2>
  {% if exports %}
  <form method=post action="{{ url_for('claude_import_confirm') }}">
    <table style="width:100%;border-collapse:collapse;margin:8px 0 14px">
      <thead><tr>
        <th style="text-align:left;font-size:11px;color:var(--muted)"> </th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">FILE</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">MODIFIED</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">SIZE</th>
      </tr></thead>
      <tbody>
      {% for f in exports %}
        <tr>
          <td style="padding:6px 4px;vertical-align:top">
            <input type=radio name=path value="{{ f.path }}" {{ 'checked' if loop.first }}></td>
          <td style="padding:6px 4px">
            <div class=fname>{{ f.name }}</div>
            <div class=small>{{ f.kind }}{% if f.member %} &middot; extract{% endif %}</div>
            <div class=small style="word-break:break-all">{{ f.parent }}</div></td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.mtime }}</td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.size }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <div class=row>
      <button class=primary type=submit>Confirm &mdash; move/extract to AI_In</button>
      <a class="btn ghost" href="/">Cancel</a>
    </div>
  </form>
  {% else %}
  <p class=small>No Claude <span class=mono>conversations.json</span> found under
    Downloads. Export from Claude first, then refresh.</p>
  <div class=row>
    <a class="btn ghost" href="{{ url_for('claude_import_page') }}">Refresh</a>
    <a class="btn ghost" href="/">Back</a>
  </div>
  {% endif %}
</div>
"""


def _claude_import_page(flash=None, flash_kind="ok"):
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = claude_export.find_claude_exports(ddir)
    return page(render_template_string(
        CLAUDE_IMPORT, exports=exports, downloads=ddir,
        flash=flash, flash_kind=flash_kind))


@app.get("/claude_import")
def claude_import_page():
    """List Claude conversations.json under Downloads; confirm before AI_In."""
    return _claude_import_page()


@app.post("/claude_open_export")
def claude_open_export():
    try:
        webbrowser.open(CLAUDE_EXPORT_URL)
        return _claude_import_page(
            flash=f"Opened {CLAUDE_EXPORT_URL}. Export your data, then refresh this page.",
            flash_kind="note")
    except Exception as e:
        return _claude_import_page(flash=f"Could not open browser: {e}", flash_kind="warn")


@app.post("/claude_import/confirm")
def claude_import_confirm():
    """Move loose conversations.json, or extract it from a ZIP, into AI_In."""
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = claude_export.find_claude_exports(ddir)
    by_path = {e["path"]: e for e in exports}
    src = request.form.get("path") or ""
    if src not in by_path:
        return _claude_import_page(flash="Choose an export from the list.", flash_kind="warn")
    row = by_path[src]
    ai_in = os.path.abspath(CFG.get("ai_in_dir") or "AI_In")
    try:
        dest = claude_export.move_to_ai_in(
            src, ai_in, kind=row["kind"], member=row.get("member"),
            unique_path_fn=unique_path_local)
    except Exception as e:
        return _claude_import_page(flash=f"Import failed: {e}", flash_kind="warn")
    verb = "Extracted" if row["kind"] == "zip" else "Moved"
    return _home_page(
        flash=f"Done. {verb} to AI_In/{os.path.basename(dest)} — run Process AIs next.",
        flash_kind="ok flash")


# ----------------------------------------------------------------- Gemini export import
GEMINI_EXPORT_URL = "https://takeout.google.com/"
GEMINI_IMPORT = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>Import Gemini export</b> &mdash; looks under
  <span class=mono>{{ downloads }}</span> for Google Takeout
  <span class=mono>MyActivity.html</span> (Gemini Apps), either loose or inside a
  <span class=mono>takeout-*.zip</span>. Confirm moves/extracts it into
  <span class=mono>AI_In/</span> for Process AIs. Nothing changes until you confirm.</div>

<div class=card>
  <h2>Download (if you need a fresh export)</h2>
  <p class=small style="margin-top:0">Opens <b>Google Takeout</b>. For AI conversations
    only (~64 products listed &mdash; pick just this path):</p>
  <ol class=small style="margin:8px 0 12px;padding-left:1.3em;line-height:1.55">
    <li><b>Deselect all</b> products.</li>
    <li>Check <b>My Activity</b> only.</li>
    <li>Click <b>All activity data included</b>.</li>
    <li>In that popup: <b>Deselect all</b>, then check only <b>Gemini Apps</b> &rarr; OK.</li>
    <li><b>Next step</b> &rarr; create the export; download the ZIP into Downloads when ready.</li>
  </ol>
  <p class=small style="margin:0 0 12px">Do <b>not</b> select the standalone <b>Gemini</b>
    product &mdash; that is Gems (custom bots), not chat history. Skip Drive, Photos, Mail, etc.
    The file we need is
    <span class=mono>Takeout/My Activity/Gemini Apps/MyActivity.html</span>
    inside the ZIP.</p>
  <form method=post action="{{ url_for('gemini_open_export') }}">
    <button class=ghost type=submit>Open Google Takeout &rarr;</button>
  </form>
</div>

<div class=card>
  <h2>{{ exports|length }} export file(s) found</h2>
  {% if exports %}
  <form method=post action="{{ url_for('gemini_import_confirm') }}">
    <table style="width:100%;border-collapse:collapse;margin:8px 0 14px">
      <thead><tr>
        <th style="text-align:left;font-size:11px;color:var(--muted)"> </th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">FILE</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">MODIFIED</th>
        <th style="text-align:left;font-size:11px;color:var(--muted)">SIZE</th>
      </tr></thead>
      <tbody>
      {% for f in exports %}
        <tr>
          <td style="padding:6px 4px;vertical-align:top">
            <input type=radio name=path value="{{ f.path }}" {{ 'checked' if loop.first }}></td>
          <td style="padding:6px 4px">
            <div class=fname>{{ f.name }}</div>
            <div class=small>{{ f.kind }}{% if f.member %} &middot; extract{% endif %}</div>
            <div class=small style="word-break:break-all">{{ f.parent }}</div></td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.mtime }}</td>
          <td class=small style="padding:6px 4px;vertical-align:top">{{ f.size }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <div class=row>
      <button class=primary type=submit>Confirm &mdash; move/extract to AI_In</button>
      <a class="btn ghost" href="/">Cancel</a>
    </div>
  </form>
  {% else %}
  <p class=small>No Gemini <span class=mono>MyActivity.html</span> found under
    Downloads. Create a Takeout (Gemini Apps only), then refresh.</p>
  <div class=row>
    <a class="btn ghost" href="{{ url_for('gemini_import_page') }}">Refresh</a>
    <a class="btn ghost" href="/">Back</a>
  </div>
  {% endif %}
</div>
"""


def _gemini_import_page(flash=None, flash_kind="ok"):
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = gemini_export.find_gemini_exports(ddir)
    return page(render_template_string(
        GEMINI_IMPORT, exports=exports, downloads=ddir,
        flash=flash, flash_kind=flash_kind))


@app.get("/gemini_import")
def gemini_import_page():
    """List Gemini Takeout MyActivity.html under Downloads; confirm before AI_In."""
    return _gemini_import_page()


@app.post("/gemini_open_export")
def gemini_open_export():
    try:
        webbrowser.open(GEMINI_EXPORT_URL)
        return _gemini_import_page(
            flash=f"Opened {GEMINI_EXPORT_URL}. Select Gemini Apps only, then refresh this page.",
            flash_kind="note")
    except Exception as e:
        return _gemini_import_page(flash=f"Could not open browser: {e}", flash_kind="warn")


@app.post("/gemini_import/confirm")
def gemini_import_confirm():
    """Move loose MyActivity.html, or extract it from a Takeout ZIP, into AI_In."""
    ddir = os.path.expanduser(CFG.get("downloads_dir") or "~/Downloads")
    exports = gemini_export.find_gemini_exports(ddir)
    by_path = {e["path"]: e for e in exports}
    src = request.form.get("path") or ""
    if src not in by_path:
        return _gemini_import_page(flash="Choose an export from the list.", flash_kind="warn")
    row = by_path[src]
    ai_in = os.path.abspath(CFG.get("ai_in_dir") or "AI_In")
    try:
        dest = gemini_export.move_to_ai_in(
            src, ai_in, kind=row["kind"], member=row.get("member"),
            unique_path_fn=unique_path_local)
    except Exception as e:
        return _gemini_import_page(flash=f"Import failed: {e}", flash_kind="warn")
    verb = "Extracted" if row["kind"] == "zip" else "Moved"
    return _home_page(
        flash=f"Done. {verb} to AI_In/{os.path.basename(dest)} — run Process AIs next.",
        flash_kind="ok flash")


@app.get("/patients")
def patients():
    return _patients_page()


def _patient_name_from_form():
    """Prefer the one-line name field; fall back to first/last if posted."""
    raw = request.form.get("name")
    if raw is not None:
        return patient_store.split_patient_name(raw)
    return ((request.form.get("first_name") or "").strip(),
            (request.form.get("last_name") or "").strip())


@app.post("/patients/add")
def patients_add():
    import psycopg
    first, last = _patient_name_from_form()
    bd = request.form.get("birthdate")
    try:
        with psycopg.connect(dbname=DB_NAME) as conn, conn.cursor() as cur:
            patient_store.get_or_create_patient(cur, first, last, bd)
            conn.commit()
        return _patients_page(f"Saved patient {(first or '').strip()} {(last or '').strip()}.".strip(), "ok")
    except Exception as e:
        return _patients_page(f"Could not add patient: {e}", "warn")


@app.post("/patients/save")
def patients_save():
    import psycopg
    pid = request.form.get("patient_id")
    first, last = _patient_name_from_form()
    bd = request.form.get("birthdate")
    try:
        with psycopg.connect(dbname=DB_NAME) as conn, conn.cursor() as cur:
            patient_store.update_patient(cur, int(pid), first, last, bd)
            conn.commit()
        return _patients_page(f"Updated patient {(first or '').strip()} {(last or '').strip()}.".strip(), "ok")
    except Exception as e:
        return _patients_page(f"Could not save patient: {e}", "warn")


@app.post("/patients/exit")
def patients_leave():
    """Return to Albert when this screen was opened from there, otherwise home.
    Never stops the server."""
    return exit_nav.leave_redirect("home", module="patients")


# ----------------------------------------------------------------- ingest
def _stage_lab(filename, img_path):
    """Labs are NOT committed here. Each is staged for the lab_intake verify screen --
    the necessary check where corrections get caught and fed to the learning loop.
    Returns a (filename, verify_token) the review page links to."""
    token = uuid.uuid4().hex
    lab_intake.PENDING[token] = {"path": img_path, "filename": filename,
                                 "ext": os.path.splitext(filename)[1] or ".jpg"}
    return {"filename": filename, "token": token}


def _stage_conversation(filename, path):
    return {"id": uuid.uuid4().hex[:8], "type": "conversation", "filename": filename,
            "path": path, "status": "ready",
            "summary": "Will load via the conversation pipeline (normalize → memories → chunks)."}


REVIEW = """
<div class="banner note"><b>{{ (labs|length) + (convs|length) }} file(s) sorted.</b>
  Lab reports go through the verify check one at a time; conversations feed straight through.</div>

{% if labs %}
<div class=card>
  <h2>Lab reports &middot; exact-value &middot; each needs the verify check</h2>
  {% for lab in labs %}
    <div class="item">
      <div class=row style="justify-content:space-between">
        <span class=fname>{{ lab.filename }}</span>
        <a class="btn primary" href="{{ url_for('lab.verify', token=lab.token) }}">Verify &amp; save &rarr;</a>
      </div>
    </div>
  {% endfor %}
  <p class=hint>The verify screen pre-fills what the reader found; you confirm or correct,
    and any correction is logged for the learning loop. Nothing is written until you commit there.</p>
</div>
{% endif %}

{% if convs %}
<form method=post action="/commit">
  <input type=hidden name=token value="{{ token }}">
  <div class=card>
    <h2>Conversations &middot; feed straight through</h2>
    {% for it in convs %}
      <div class="item">
        <div class=row style="justify-content:space-between">
          <span class=fname>{{ it.filename }}</span>
          <span class="badge conv">CONVERSATION</span></div>
        <div class=small style="margin-top:6px">{{ it.summary }}</div>
      </div>
    {% endfor %}
    <div class=row style="margin-top:16px">
      <button class=commit type=submit>Commit {{ convs|length }} conversation(s)</button>
      <a class="btn ghost" href="/">Cancel</a>
    </div>
  </div>
</form>
{% endif %}

{% if not labs and not convs %}
<div class="banner warn">Nothing could be prepared from those files.</div>
<a class="btn primary" href="/">Back</a>
{% endif %}
"""


@app.post("/ingest")
def ingest():
    files = request.files.getlist("files")
    if not files or not files[0].filename:
        abort(400, "No files uploaded.")
    labs, convs = [], []
    for f in files:
        ext = os.path.splitext(f.filename)[1] or ".bin"
        fd, path = tempfile.mkstemp(suffix=ext, dir=CFG["work_dir"])
        os.close(fd)
        f.save(path)
        if _classify(f.filename, path) == "lab":
            labs.append(_stage_lab(f.filename, path))
        else:
            convs.append(_stage_conversation(f.filename, path))
    token = uuid.uuid4().hex
    if convs:
        STAGE[token] = convs
    body = render_template_string(REVIEW, labs=labs, convs=convs, token=token)
    return page(body)


INBOX_EMPTY = """
<div class="banner warn">Nothing to process &mdash; <span class=mono>{{ in_dir }}</span>
  {{ 'has no lab reports in it.' if exists else 'does not exist yet.' }}</div>
<p class=hint>Drop report photos or PDFs into that folder, then click the button again.</p>
<a class="btn primary" href="/">Back</a>
"""


@app.post("/ingest_inbox")
def ingest_inbox():
    """Process lab reports already sitting in Lab_Reports_In. Each is staged for the
    same verify check; on commit its original is moved to Lab_Reports_Processed."""
    in_dir = os.path.abspath(CFG.get("in_dir") or "Lab_Reports_In")
    processed_dir = os.path.abspath(CFG.get("processed_dir") or "Lab_Reports_Processed")
    exists = os.path.isdir(in_dir)
    found = sorted(f for f in (os.listdir(in_dir) if exists else [])
                   if os.path.splitext(f)[1].lower() in LAB_EXTS)
    if not found:
        return page(render_template_string(INBOX_EMPTY, in_dir=in_dir, exists=exists))
    labs = []
    for name in found:
        src = os.path.join(in_dir, name)
        token = uuid.uuid4().hex
        lab_intake.PENDING[token] = {"path": src, "filename": name,
                                     "ext": os.path.splitext(name)[1] or ".jpg",
                                     "archive_dir": processed_dir}   # move original here on commit
        labs.append({"filename": name, "token": token})
    body = render_template_string(REVIEW, labs=labs, convs=[], token=uuid.uuid4().hex)
    return page(body)


def _detect_ai_source(path):
    """Which agent produced this export? Filename hint first, then content sniff.
    Gemini is HTML; Claude JSON carries 'chat_messages'; Grok JSON 'parent_response_id'."""
    name = os.path.basename(path).lower()
    ext = os.path.splitext(name)[1]
    if "gemini" in name or ext in (".html", ".htm"):
        return "gemini"
    if "claude" in name:
        return "claude"
    if "grok" in name:
        return "grok"
    if ext in (".json", ".jsonl"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                head = fh.read(200_000)
        except OSError:
            return None
        if '"chat_messages"' in head:
            return "claude"
        if '"parent_response_id"' in head or '"responses"' in head:
            return "grok"
    return None


AI_RESULT = """
<div class="banner {{ 'ok' if all_ok else 'warn' }}">
  <b>{{ done }} of {{ total }} normalized</b>{% if done %} into
  <span class=mono>{{ norm_rel }}</span>{% endif %}.
  {{ '' if all_ok else 'Anything unrecognized was left in AI_In — see below.' }}</div>
{% if not rows %}
  <div class="banner warn">Nothing to process &mdash; <span class=mono>{{ in_dir }}</span>
    {{ 'has no exports in it.' if exists else 'does not exist yet.' }}</div>
{% endif %}
{% for r in rows %}
  <div class="item">
    <div class=row style="justify-content:space-between">
      <span class=fname>{{ r.filename }}{% if r.source %} <span class="badge conv">{{ r.source }}</span>{% endif %}</span>
      <span class="status {{ 'ok' if r.ok else 'need' }}">{{ 'normalized' if r.ok else 'skipped' }}</span>
    </div>
    <div class=small style="margin-top:6px">{{ r.detail }}</div>
    {% if r.output %}<pre>{{ r.output }}</pre>{% endif %}
  </div>
{% endfor %}
<a class="btn primary" href="/">Back to the front door</a>
"""


@app.post("/process_ais")
def process_ais():
    """Normalize raw AI exports in AI_In -> one combined normalized.json in AI_Json,
    archiving each original to AIOut. Source (claude/gemini/grok) is auto-detected so
    the right normalizer parser runs."""
    in_dir = os.path.abspath(CFG.get("ai_in_dir") or "AI_In")
    json_dir = os.path.abspath(CFG.get("ai_json_dir") or "AI_Json")
    out_dir = os.path.abspath(CFG.get("ai_out_dir") or "AIOut")
    normalized = os.path.join(json_dir, AI_NORMALIZED)
    exists = os.path.isdir(in_dir)
    found = sorted(f for f in (os.listdir(in_dir) if exists else [])
                   if os.path.splitext(f)[1].lower() in AI_EXTS)
    rows, done = [], 0
    for name in found:
        src = os.path.join(in_dir, name)
        source = _detect_ai_source(src)
        if source is None:
            rows.append({"filename": name, "source": "", "ok": False,
                         "detail": "couldn't tell which agent this is — rename it to include "
                                   "claude / gemini / grok, or check the export format.",
                         "output": ""})
            continue
        os.makedirs(json_dir, exist_ok=True)
        cmd = _command(NORMALIZER, f"--{source}", src, "--out", normalized)
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=CFG["project_dir"])
        if p.returncode == 0:
            os.makedirs(out_dir, exist_ok=True)
            shutil.move(src, unique_path_local(out_dir, name))
            done += 1
            added_note = ""
            for line in (p.stdout or "").splitlines():
                if line.startswith("Added:"):
                    added_note = line.strip()
                    break
            warn = ""
            if "Added: claude=0, gemini=0, grok=0" in (p.stdout or ""):
                warn = (" Normalizer added 0 conversations — already in "
                        "normalized.json, or the export had no usable turns.")
            if "WARNING: skipped" in (p.stdout or ""):
                for line in (p.stdout or "").splitlines():
                    if line.startswith("WARNING: skipped"):
                        warn += " " + line.strip()
                        break
            rows.append({"filename": name, "source": source, "ok": True,
                         "detail": f"→ appended to {os.path.relpath(normalized)}  "
                                   f"(original → {os.path.relpath(out_dir)}/)"
                                   + (f" {added_note}." if added_note else "")
                                   + warn,
                         "output": p.stdout.strip()[:600]})
        else:
            rows.append({"filename": name, "source": source, "ok": False,
                         "detail": "normalizer failed; left in AI_In.",
                         "output": (p.stderr or p.stdout or "no output").strip()})
    body = render_template_string(AI_RESULT, rows=rows, done=done, total=len(found),
                                  all_ok=(found and done == len(found)),
                                  in_dir=in_dir, exists=exists,
                                  norm_rel=os.path.relpath(normalized))
    return page(body)


def unique_path_local(directory, filename):
    """Non-clobbering path in `directory` for `filename` (appends -2, -3, ...)."""
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    n = 2
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{base}-{n}{ext}")
        n += 1
    return candidate


AI_COMMIT_RESULT = """
<div class="banner {{ 'ok' if all_ok and inserted > 0 else 'warn' }}">
  <b>{{ done }} of {{ total }} file(s) processed.</b>
  {% if inserted is not none %}
    New Q&amp;A pairs inserted: <b>{{ inserted }}</b>
    {% if skipped is not none %}&nbsp;({{ skipped }} already in DB, skipped){% endif %}.
  {% endif %}
  {% if done and inserted == 0 %}
    &mdash; nothing new was added (export content already loaded, or empty).
  {% endif %}
  {{ '' if all_ok else ' Some files reported a problem and were left in AI_Json — see below.' }}
</div>
{% if not rows %}
  <div class="banner warn">Nothing to commit &mdash; <span class=mono>{{ json_dir }}</span>
    {{ 'has no JSON in it.' if exists else 'does not exist yet.' }}</div>
  <p class=hint>Run <b>Process AIs</b> first to fill <span class=mono>AI_Json/</span>.</p>
{% endif %}
{% for r in rows %}
  <div class="item">
    <div class=row style="justify-content:space-between">
      <span class=fname>{{ r.filename }}</span>
      <span class="status {{ 'ok' if r.ok else 'need' }}">{{ 'committed' if r.ok else 'problem' }}</span>
    </div>
    <div class=small style="margin-top:6px">{{ r.detail }}</div>
    {% if r.output %}<pre>{{ r.output }}</pre>{% endif %}
  </div>
{% endfor %}
{% if chunk %}
  <div class="item">
    <div class=row style="justify-content:space-between">
      <span class=fname>chunk_memories.py &mdash; build paragraph vectors</span>
      <span class="status {{ 'ok' if chunk.ok else 'need' }}">{{ 'chunked' if chunk.ok else 'problem' }}</span>
    </div>
    <div class=small style="margin-top:6px">{{ chunk.detail }}</div>
    {% if chunk.output %}<pre>{{ chunk.output }}</pre>{% endif %}
  </div>
{% endif %}
{% if load_log %}
  <div class="item">
    <div class=row style="justify-content:space-between">
      <span class=fname>AI-load.log</span>
      <span class="status ok">appended</span>
    </div>
    <div class=small style="margin-top:6px">Load summary written to
      <span class=mono>{{ load_log_path }}</span></div>
    <pre>{{ load_log }}</pre>
  </div>
{% endif %}
<a class="btn primary" href="/">Back to the front door</a>
"""


def _parse_ai_load_stats(stdout: str) -> dict:
    """Pull the AI_LOAD_STATS:{json} line emitted by load_memories.py."""
    prefix = "AI_LOAD_STATS:"
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line.startswith(prefix):
            try:
                return json.loads(line[len(prefix):])
            except json.JSONDecodeError:
                return {}
    return {}


def _parse_insert_totals(stdout: str):
    """Return (inserted, skipped) from load_memories summary line, or (None, None)."""
    import re
    m = re.search(r"Done\.\s*Inserted\s+(\d+),\s*skipped\s+(\d+)", stdout or "")
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


@app.post("/commit_ais")
def commit_ais():
    """Load each normalized JSON in AI_Json into the memories table, then run
    chunk_memories once (incremental) to build the paragraph vectors -- this is what
    makes the new conversations actually searchable. Committed JSON moves to Json_Out."""
    json_dir = os.path.abspath(CFG.get("ai_json_dir") or "AI_Json")
    out_dir = os.path.abspath(CFG.get("ai_jsonout_dir") or "Json_Out")
    exists = os.path.isdir(json_dir)
    found = sorted(f for f in (os.listdir(json_dir) if exists else [])
                   if f.lower().endswith(".json"))
    rows, done = [], 0
    merged_stats = {}
    inserted_total, skipped_total = 0, 0
    saw_totals = False
    for name in found:
        src = os.path.join(json_dir, name)
        cmd = _command(AI_COMMIT_CMD, src)
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=CFG["project_dir"])
        if p.returncode == 0:
            os.makedirs(out_dir, exist_ok=True)
            stem, ext = os.path.splitext(name)
            dest = unique_path_local(out_dir, f"{stem}_commit{ext}")   # mark as committed
            shutil.move(src, dest)
            done += 1
            ai_load_log.merge_stats(merged_stats, _parse_ai_load_stats(p.stdout))
            ins, sk = _parse_insert_totals(p.stdout)
            if ins is not None:
                saw_totals = True
                inserted_total += ins
                skipped_total += sk
            detail = f"JSON → {os.path.relpath(dest)}"
            if ins is not None:
                detail = (f"inserted {ins} new Q&A pair(s), skipped {sk} duplicate(s); "
                          + detail)
                if ins == 0:
                    detail = ("No new rows — every pair was already in the database. "
                              + detail)
            rows.append({"filename": name, "ok": True,
                         "detail": detail,
                         "output": p.stdout.strip()[:800]})
        else:
            rows.append({"filename": name, "ok": False,
                         "detail": "left in AI_Json; nothing committed.",
                         "output": (p.stderr or p.stdout or "loader produced no output").strip()})

    # Complete System A: chunk the newly-loaded memories (incremental). Runs once, and
    # only if something loaded -- incremental mode also sweeps up any earlier un-chunked
    # memories, so a prior chunk failure self-heals on the next successful commit.
    chunk = None
    if done > 0:
        cp = subprocess.run(_command(AI_CHUNK_CMD),
                            capture_output=True, text=True, cwd=CFG["project_dir"])
        ok = cp.returncode == 0
        chunk = {"ok": ok,
                 "detail": ("paragraph vectors built — the new conversations are now searchable."
                            if ok else
                            "memories are loaded, but chunking failed. It'll be retried on your "
                            "next commit, or run  python3 chunk_memories.py  to finish now."),
                 "output": (cp.stdout + ("\n" + cp.stderr if cp.stderr else "")).strip()[:800]
                           or "(no output)"}

    load_log = None
    load_log_path = ai_load_log.default_log_path(CFG.get("project_dir"))
    if merged_stats:
        load_log = ai_load_log.append_ai_load_log(load_log_path, merged_stats)
    elif done > 0 and saw_totals and inserted_total == 0:
        # Record the no-op so AI-load.log explains a "successful" commit with no growth.
        prior = os.path.getsize(load_log_path) if os.path.exists(load_log_path) else 0
        line = (f"{ai_load_log.upload_date_str()}  No new Q&A pairs "
                f"(all duplicates / already loaded).\n")
        with open(load_log_path, "a", encoding="utf-8") as fh:
            if prior > 0:
                fh.write("\n")
            fh.write(line)
        load_log = line

    all_ok = bool(found) and done == len(found) and (chunk is None or chunk["ok"])
    body = render_template_string(
        AI_COMMIT_RESULT, rows=rows, done=done, total=len(found),
        all_ok=all_ok, json_dir=json_dir, exists=exists, chunk=chunk,
        load_log=load_log, load_log_path=load_log_path,
        inserted=inserted_total if saw_totals else None,
        skipped=skipped_total if saw_totals else None)
    return page(body)


# ----------------------------------------------------------------- commit (conversations)
def _commit_conversation(it):
    cmd = _command(CONV_INGEST_CMD, it["path"])
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=CFG["project_dir"])
    ok = p.returncode == 0
    return ok, (p.stdout + ("\n" + p.stderr if p.stderr else "")).strip() or "(no output)"


RESULT = """
<div class="banner {{ 'ok' if all_ok else 'warn' }}">
  <b>{{ done }} of {{ total }} committed.</b>
  {{ '' if all_ok else 'Some items reported a problem — see below.' }}</div>
{% for r in rows %}
  <div class="item">
    <div class=row style="justify-content:space-between">
      <span class=fname>{{ r.filename }}</span>
      <span class="status {{ 'ok' if r.ok else 'need' }}">{{ 'committed' if r.ok else 'problem' }}</span>
    </div>
    <pre>{{ r.output }}</pre>
  </div>
{% endfor %}
<a class="btn primary" href="/">Back to the front door</a>
"""


@app.post("/commit")
def commit():
    token = request.form.get("token", "")
    items = STAGE.pop(token, None)
    if items is None:
        abort(400, "Nothing staged (did the page expire?).")
    rows, done = [], 0
    for it in items:                         # conversations only -- labs go via /lab/verify
        ok, output = _commit_conversation(it)
        done += 1 if ok else 0
        rows.append({"filename": it["filename"], "ok": ok, "output": output})
    body = render_template_string(RESULT, rows=rows, done=done, total=len(items),
                                  all_ok=(done == len(items)))
    return page(body)


# ----------------------------------------------------------------- retrieve
RETRIEVED = """
<div class="banner note"><b>{{ mode_label }}</b> &nbsp; query: <span class=mono>{{ query }}</span></div>
<div class=card><pre>{{ output }}</pre></div>
<a class="btn primary" href="/">Back to the front door</a>
"""

# Conversation / Combined search: top-k hits kept in memory so a number pick can
# open the full thread (or lab report) without re-embedding. Local single-user;
# tokens are short-lived.
CONV_HITS = {}                    # token -> {query, hits, mode}
CONV_HITS_MAX = 20

CONV_RESULTS = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>{{ mode_label }}</b> &nbsp; query:
  <span class=mono>{{ query }}</span></div>

{% if not hits %}
<div class=card><p class=small style="margin:0">No matches.</p></div>
{% else %}
<div class=card>
  <h2>Top {{ hits|length }} match{{ '' if hits|length == 1 else 'es' }}</h2>
  {% for h in hits %}
  <div class=item>
    {% if h.kind == 'lab' %}
    <div><b>[{{ loop.index }}]</b>
      <span class=mono>sim={{ '%.3f'|format(h.sim) }}</span>
      &middot; <span class=badge lab>LAB</span>
      {{ h.panel_category }} &middot; {{ h.facility }}
      {% if h.test_date %}<span class=small> &middot; {{ h.test_date }}</span>{% endif %}
    </div>
    {% if h.summary %}
    <div class=small style="margin-top:6px">Summary:</div>
    <div style="white-space:pre-wrap;margin-top:2px">{{ h.summary }}</div>
    {% endif %}
    {% if h.lab_values %}
    <div class=small style="margin-top:8px">{{ h.lab_values|length }} value{{ '' if h.lab_values|length == 1 else 's' }}
      (open to see all)</div>
    {% endif %}
    {% else %}
    <div><b>[{{ loop.index }}]</b>
      <span class=mono>sim={{ '%.3f'|format(h.sim) }}</span>
      {% if mode == 'combined' %}&middot; <span class=badge conv>CHAT</span>{% endif %}
      &middot; {{ h.source }}
      &middot; {{ h.title }}
      {% if h.created_at %}<span class=small> &middot; {{ h.created_at }}</span>{% endif %}
    </div>
    <div class=small style="margin-top:6px">Matched span:</div>
    <div style="white-space:pre-wrap;margin-top:2px">{{ h.chunk_text }}</div>
    {% if h.question %}
    <div class=small style="margin-top:8px">Preceding question:
      {{ h.question[:160] }}{% if h.question|length > 160 %}&hellip;{% endif %}</div>
    {% endif %}
    {% endif %}
  </div>
  {% endfor %}

  <form method=post action="{{ url_for('conversation_open') }}" style="margin-top:16px">
    <input type=hidden name=token value="{{ token }}">
    <label for=choice>{% if mode == 'combined' %}Open match #{% else %}Open full conversation #{% endif %}</label>
    <div class=row>
      <input class=choice id=choice type=number name=choice min=1 max={{ hits|length }}
             value=1 required>
      <button class=primary type=submit>Open</button>
    </div>
    {% if mode == 'combined' %}
    <p class=hint>Enter 1&ndash;{{ hits|length }}. CHAT opens the whole conversation thread;
      LAB opens the full lab report with values.</p>
    {% else %}
    <p class=hint>Enter a number from 1 to {{ hits|length }} to read the whole chat
      thread for that match (all turns, not just the matched span).</p>
    {% endif %}
  </form>
</div>
{% endif %}

<div class=row style="margin-top:8px">
  <a class="btn ghost" href="/">Back to the front door</a>
</div>
"""

CONV_FULL = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>Full conversation</b> &nbsp; {{ hit.source }}
  &middot; {{ hit.title }}
  {% if hit.created_at %}<span class=small> &middot; {{ hit.created_at }}</span>{% endif %}
  &nbsp; <span class=mono>({{ turns|length }} turn{{ '' if turns|length == 1 else 's' }})</span>
</div>

{% if not turns %}
<div class=card><p class=small style="margin:0">No turns found for this conversation.</p></div>
{% else %}
{% for t in turns %}
<div class="item{{ ' need' if t.matched else '' }}">
  {% if t.matched %}<div class=small style="margin-bottom:6px">&#9733; matched this search</div>{% endif %}
  {% if t.question %}
  <div class=small>You</div>
  <div style="white-space:pre-wrap">{{ t.question }}</div>
  {% endif %}
  <div class=small style="margin-top:10px">Assistant</div>
  <div style="white-space:pre-wrap">{{ t.answer }}</div>
</div>
{% endfor %}
{% endif %}

<div class=row style="margin-top:12px">
  <a class="btn primary" href="{{ url_for('conversation_results', token=token) }}">Back to matches</a>
  <a class="btn ghost" href="/">Front door</a>
</div>
"""

LAB_FULL = """
{% if flash %}<div class="banner {{ flash_kind }}">{{ flash }}</div>{% endif %}
<div class="banner note"><b>Lab report</b> &nbsp; {{ hit.panel_category }}
  &middot; {{ hit.facility }}
  {% if hit.test_date %}<span class=small> &middot; draw {{ hit.test_date }}</span>{% endif %}
  {% if hit.report_date %}<span class=small> &middot; report {{ hit.report_date }}</span>{% endif %}
</div>

<div class=card>
  <h2>Summary</h2>
  {% if hit.summary %}
  <div style="white-space:pre-wrap">{{ hit.summary }}</div>
  {% else %}
  <p class=small style="margin:0">(no summary)</p>
  {% endif %}
</div>

<div class=card>
  <h2>Values ({{ hit.lab_values|length }})</h2>
  {% if hit.lab_values %}
  <table style="width:100%;border-collapse:collapse;margin-top:4px">
    <thead><tr>
      <th style="text-align:left;font-size:11px;color:var(--muted);padding:4px 6px">TEST</th>
      <th style="text-align:left;font-size:11px;color:var(--muted);padding:4px 6px">VALUE</th>
      <th style="text-align:left;font-size:11px;color:var(--muted);padding:4px 6px">UNIT</th>
      <th style="text-align:left;font-size:11px;color:var(--muted);padding:4px 6px">REF</th>
      <th style="text-align:left;font-size:11px;color:var(--muted);padding:4px 6px">FLAG</th>
    </tr></thead>
    <tbody>
    {% for v in hit.lab_values %}
      <tr>
        <td style="padding:5px 6px;border-top:1px solid var(--line)">{{ v.test_name }}</td>
        <td class=mono style="padding:5px 6px;border-top:1px solid var(--line)">{{ v.value_text }}</td>
        <td class=small style="padding:5px 6px;border-top:1px solid var(--line)">{{ v.unit or '' }}</td>
        <td class=small style="padding:5px 6px;border-top:1px solid var(--line)">{{ v.ref_range or '' }}</td>
        <td class=small style="padding:5px 6px;border-top:1px solid var(--line)">{{ v.flag or '' }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
  {% else %}
  <p class=small style="margin:0">No discrete values on this report.</p>
  {% endif %}
</div>

<div class=row style="margin-top:12px">
  <a class="btn primary" href="{{ url_for('conversation_results', token=token) }}">Back to matches</a>
  <a class="btn ghost" href="/">Front door</a>
</div>
"""


def _mode_label(mode):
    return {
        "lab": "Lab reports (System B)",
        "conversation": "Conversations (System A)",
        "combined": "Combined (both stores)",
    }.get(mode, mode)


def _remember_conv_hits(query, hits, mode="conversation"):
    """Store search hits under a fresh token; drop oldest if the cache grows."""
    token = uuid.uuid4().hex[:12]
    CONV_HITS[token] = {"query": query, "hits": hits, "mode": mode}
    while len(CONV_HITS) > CONV_HITS_MAX:
        CONV_HITS.pop(next(iter(CONV_HITS)))
    return token


def _run_conversation_search(query, k=5):
    """Embed query and return up to k distinct parent-answer hits (recall.search)."""
    import psycopg
    from psycopg.rows import dict_row
    import recall
    model = recall.load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        rows = recall.search(conn, model, query, k=k)
    hits = []
    for r in rows:
        hits.append({
            "kind": "memory",
            "source": r["source"],
            "conversation_id": r["conversation_id"],
            "title": r["title"] or "(untitled)",
            "created_at": str(r["created_at"] or ""),
            "sim": 1.0 - float(r["distance"]),
            "chunk_text": r["chunk_text"],
            "question": r["question"] or "",
            "parent_id": r["parent_id"],
        })
    return hits


def _run_combined_search(query, k=5):
    """Fused top-k across conversation chunks + lab summaries (retrieve_unified)."""
    import psycopg
    from psycopg.rows import dict_row
    import retrieve_unified as ru
    model = ru.load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        rows = ru.unified_search(conn, model, query, k=k)
    hits = []
    for h in rows:
        if h.get("kind") == "lab":
            hits.append({
                "kind": "lab",
                "report_id": h["id"],
                "facility": h.get("facility") or "",
                "panel_category": h.get("panel_category") or "",
                "test_date": str(h.get("test_date") or ""),
                "report_date": str(h.get("report_date") or ""),
                "summary": h.get("summary") or "",
                "sim": float(h["sim"]),
                # lab_values (not "values") — Jinja treats .values as dict.values()
                "lab_values": [
                    {
                        "test_name": v.get("test_name") or "",
                        "value_text": v.get("value_text") or "",
                        "unit": v.get("unit") or "",
                        "ref_range": v.get("ref_range") or "",
                        "flag": v.get("flag") or "",
                    }
                    for v in (h.get("values") or [])
                ],
            })
        else:
            hits.append({
                "kind": "memory",
                "source": h["source"],
                "conversation_id": h["conversation_id"],
                "title": h.get("title") or "(untitled)",
                "created_at": str(h.get("created_at") or ""),
                "sim": float(h["sim"]),
                "chunk_text": h.get("chunk_text") or "",
                "question": h.get("question") or "",
                "parent_id": h.get("parent_id"),
            })
    return hits


def _load_conversation_turns(source, conversation_id, match_parent_id=None):
    """All Q&A rows for one chat thread, in insert order; flag the matched answer."""
    import psycopg
    from psycopg.rows import dict_row
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, question, answer
                FROM   memories
                WHERE  source = %s AND conversation_id = %s
                ORDER  BY id
                """,
                (source, conversation_id),
            )
            rows = cur.fetchall()
    turns = []
    for r in rows:
        turns.append({
            "id": r["id"],
            "question": (r["question"] or "").strip(),
            "answer": (r["answer"] or "").strip(),
            "matched": (match_parent_id is not None and r["id"] == match_parent_id),
        })
    return turns


def _conversation_results_page(token, flash=None, flash_kind="warn"):
    packed = CONV_HITS.get(token)
    if not packed:
        return page(render_template_string(
            '<div class="banner warn">Search results expired. Run the query again '
            'from the front door.</div>'
            '<a class="btn primary" href="/">Back</a>'))
    mode = packed.get("mode") or "conversation"
    return page(render_template_string(
        CONV_RESULTS, query=packed["query"], hits=packed["hits"], token=token,
        mode=mode, mode_label=_mode_label(mode),
        flash=flash, flash_kind=flash_kind))


@app.post("/retrieve")
def retrieve():
    query = (request.form.get("query") or "").strip()
    mode = request.form.get("mode", "combined")
    if mode not in RETRIEVE_CMDS:
        abort(400, "Unknown retrieval mode.")

    # Conversations / Combined: structured top-5 + number picker to open the full item.
    if mode in ("conversation", "combined"):
        if not query:
            abort(400, "Query required.")
        try:
            hits = (_run_combined_search(query, k=5) if mode == "combined"
                    else _run_conversation_search(query, k=5))
        except Exception as e:
            body = render_template_string(
                RETRIEVED, mode_label=_mode_label(mode),
                query=query, output=f"Search failed: {e}")
            return page(body)
        token = _remember_conv_hits(query, hits, mode=mode)
        return _conversation_results_page(token)

    cmd = _command(RETRIEVE_CMDS[mode], query)
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=CFG["project_dir"])
    output = (p.stdout + ("\n" + p.stderr if p.stderr else "")).strip() or "(no output)"
    body = render_template_string(
        RETRIEVED, mode_label=_mode_label(mode), query=query, output=output)
    return page(body)


@app.get("/retrieve/conversation/<token>")
def conversation_results(token):
    """Re-show the numbered match list without re-running the embedding search."""
    return _conversation_results_page(token)


@app.post("/retrieve/conversation/open")
def conversation_open():
    """Open match #1..N: full chat thread (memory) or full lab report (lab)."""
    token = (request.form.get("token") or "").strip()
    packed = CONV_HITS.get(token)
    if not packed:
        return page(render_template_string(
            '<div class="banner warn">Search results expired. Run the query again '
            'from the front door.</div>'
            '<a class="btn primary" href="/">Back</a>'))
    hits = packed["hits"]
    raw = (request.form.get("choice") or "").strip()
    try:
        choice = int(raw)
    except ValueError:
        return _conversation_results_page(
            token, flash="Enter a whole number from 1 to %d." % max(1, len(hits)))
    if not hits or choice < 1 or choice > len(hits):
        return _conversation_results_page(
            token, flash="Choose a number from 1 to %d." % max(1, len(hits) or 1))
    hit = hits[choice - 1]
    if hit.get("kind") == "lab":
        return page(render_template_string(LAB_FULL, hit=hit, token=token))
    turns = _load_conversation_turns(
        hit["source"], hit["conversation_id"], match_parent_id=hit.get("parent_id"))
    return page(render_template_string(
        CONV_FULL, hit=hit, turns=turns, token=token))


# ----------------------------------------------------------------- last Q&A
LAST_QA = """
<div class="banner note"><b>Last loaded Q&amp;A</b> &mdash; newest row by database id
  (most recently ingested), not necessarily the newest chat by ask-date.
  {% if row %}
  &nbsp; <span class=mono>#{{ row.id }}</span>
  &middot; {{ row.source }}
  {% if row.title %}&middot; {{ row.title }}{% endif %}
  {% endif %}
</div>

{% if freshest %}
<div class="banner ok"><b>Newest ask-date in DB:</b> {{ freshest.asked_label }}
  &nbsp;· {{ freshest.source }}
  {% if freshest.title %}· {{ freshest.title }}{% endif %}
  &nbsp; <span class=mono>#{{ freshest.id }}</span>
</div>
{% endif %}

{% if by_source %}
<div class=card>
  <h2>Per-source coverage</h2>
  <table style="width:100%;border-collapse:collapse">
    <thead><tr>
      <th style="text-align:left;font-size:11px;color:var(--muted)">SOURCE</th>
      <th style="text-align:left;font-size:11px;color:var(--muted)">PAIRS</th>
      <th style="text-align:left;font-size:11px;color:var(--muted)">NEWEST ASK</th>
      <th style="text-align:left;font-size:11px;color:var(--muted)">LAST LOADED</th>
    </tr></thead>
    <tbody>
    {% for s in by_source %}
      <tr>
        <td style="padding:5px 6px;border-top:1px solid var(--line)">{{ s.source }}</td>
        <td class=mono style="padding:5px 6px;border-top:1px solid var(--line)">{{ s.n }}</td>
        <td style="padding:5px 6px;border-top:1px solid var(--line)">{{ s.newest_ask }}</td>
        <td class=small style="padding:5px 6px;border-top:1px solid var(--line)">{{ s.last_loaded }}</td>
      </tr>
    {% endfor %}
    </tbody>
  </table>
</div>
{% endif %}

{% if not row %}
<div class=card><p class=small style="margin:0">No conversation turns in the database yet.
  Commit AIs to load some.</p></div>
{% else %}
<div class=card>
  <h2>Originally asked</h2>
  <p style="margin:0;font-size:18px;font-weight:600">{{ asked_label }}</p>
  {% if row.created_at %}<p class=small style="margin:6px 0 0">raw:
    <span class=mono>{{ row.created_at }}</span></p>{% endif %}
  {% if row.ingested_at %}<p class=small style="margin:4px 0 0">loaded into DB:
    <span class=mono>{{ row.ingested_at }}</span></p>{% endif %}
</div>
<div class=item>
  <div class=small>You</div>
  <div style="white-space:pre-wrap">{% if row.question %}{{ row.question }}{% else %}<span class=small>(no question text)</span>{% endif %}</div>
  <div class=small style="margin-top:12px">Assistant</div>
  <div style="white-space:pre-wrap">{{ row.answer or '' }}</div>
</div>
{% endif %}

<div class=row style="margin-top:12px">
  <a class="btn primary" href="/">Back to the front door</a>
  <a class="btn ghost" href="{{ url_for('last_qa') }}">Refresh</a>
</div>
"""


def _newest_asked_row(cur):
    """Find the memory row whose created_at parses to the latest calendar date.

    created_at is free text (ISO for Claude/Grok, Takeout prose for Gemini), so
    we scan ids + dates rather than ORDER BY created_at.
    """
    cur.execute(
        "SELECT id, source, title, created_at, question, answer, ingested_at "
        "FROM memories")
    best = None
    best_key = None
    for r in cur.fetchall():
        d = ai_load_log.parse_pair_date(r.get("created_at"))
        if d is None:
            continue
        key = (d, r["id"])
        if best_key is None or key > best_key:
            best_key = key
            best = dict(r)
    return best


def _source_coverage(cur):
    """Per-source pair counts + newest ask date + last ingest time."""
    cur.execute(
        """
        SELECT source, count(*) AS n, max(ingested_at) AS last_loaded
        FROM   memories
        GROUP  BY source
        ORDER  BY source
        """
    )
    rows = [dict(r) for r in cur.fetchall()]
    cur.execute("SELECT source, created_at FROM memories")
    newest = {}
    for r in cur.fetchall():
        d = ai_load_log.parse_pair_date(r.get("created_at"))
        if d is None:
            continue
        src = r["source"]
        if src not in newest or d > newest[src]:
            newest[src] = d
    out = []
    for r in rows:
        d = newest.get(r["source"])
        out.append({
            "source": r["source"],
            "n": r["n"],
            "newest_ask": d.strftime("%m-%d-%Y") if d else "unknown",
            "last_loaded": str(r["last_loaded"]) if r.get("last_loaded") else "—",
        })
    return out


@app.get("/last_qa")
def last_qa():
    """Show the most recently ingested Q&A turn and when it was originally asked."""
    import psycopg
    from psycopg.rows import dict_row
    row = freshest = None
    by_source = []
    try:
        with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, source, title, created_at, question, answer, ingested_at
                    FROM   memories
                    ORDER  BY id DESC
                    LIMIT  1
                    """
                )
                row = cur.fetchone()
                freshest = _newest_asked_row(cur)
                by_source = _source_coverage(cur)
    except Exception as e:
        return page(render_template_string(
            '<div class="banner warn">Could not read memories: {{ err }}</div>'
            '<a class="btn primary" href="/">Back</a>',
            err=str(e)))

    asked_label = "unknown"
    if row:
        row = dict(row)
        asked_label = ai_load_log.format_pair_date(row.get("created_at"))
        if asked_label == "unknown" and not row.get("created_at"):
            asked_label = "unknown (no date on this turn)"
        if row.get("ingested_at") is not None:
            row["ingested_at"] = str(row["ingested_at"])

    if freshest:
        if freshest.get("ingested_at") is not None:
            freshest["ingested_at"] = str(freshest["ingested_at"])
        freshest["asked_label"] = ai_load_log.format_pair_date(
            freshest.get("created_at"))

    return page(render_template_string(
        LAST_QA, row=row, asked_label=asked_label,
        freshest=freshest, by_source=by_source))


# ----------------------------------------------------------------- exit
@app.post("/exit")
def stop_server():
    """Top-level Exit only. Sub-screens must never reach this route.

    A typed yes (y / yes, any case) is required in the confirm field;
    anything else returns to the home screen and leaves the server running.
    """
    if not exit_nav.is_shutdown_confirm(request.form.get("confirm")):
        return redirect(url_for("home"))
    threading.Timer(0.6, lambda: os._exit(0)).start()   # flush the response, then stop
    return page('<div class="banner ok"><b>Hippocampus stopped.</b> You can close this tab.</div>',
                top_level=False, show_exit=False)


# ----------------------------------------------------------------- main
# CSRF covers /money's POSTs only. Every other view is exempt, so the existing
# forms keep working. This has to run after ALL views are registered — including
# lab_intake, which is mounted at /lab with the other blueprints above.
install_csrf(app)


def main():
    ap = argparse.ArgumentParser(description="Hippocampus front-door web UI.")
    ap.add_argument("--project-dir", default=str(albert_runtime.data_root()))
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--paddle-python", default=albert_runtime.paddle_python())
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--in-dir", default=None, help="inbox folder for the batch button (cwd-relative)")
    ap.add_argument("--processed-dir", default=None, help="originals archived here after commit")
    ap.add_argument("--ai-in-dir", default=None, help="AI exports inbox (cwd-relative)")
    ap.add_argument("--ai-json-dir", default=None, help="normalized AI JSON lands here")
    ap.add_argument("--ai-out-dir", default=None, help="AI originals archived here after processing")
    ap.add_argument("--ai-jsonout-dir", default=None, help="committed AI JSON filed here (marked _commit)")
    ap.add_argument("--downloads-dir", default=None,
                    help="where Grok export files land (default: ~/Downloads)")
    ap.add_argument("--work-dir", default=None)
    ap.add_argument("--receipts-in-dir", default=None,
                    help="expense receipt inbox (cwd-relative; default receipts_in)")
    ap.add_argument("--receipts-saved-dir", default=None,
                    help="expense receipts archived here after Save (default receipts_saved)")
    ap.add_argument("--documents-in-dir", default=None,
                    help="General Documents inbox (cwd-relative; default documents_in)")
    ap.add_argument("--documents-out-dir", default=None,
                    help="General Documents originals filed here after Save (default documents_out)")
    ap.add_argument("--documents-deleted-dir", default=None,
                    help="General Documents originals moved here on Delete (default documents_deleted)")
    ap.add_argument("--model", default="qwen2.5")
    ap.add_argument("--vision-model", default=None,
                    help="vision fallback for labs/receipts when PaddleOCR fails "
                         "(default $VISION_MODEL or qwen3.6:35b)")
    ap.add_argument("--date-format", choices=["mdy", "dmy"], default="mdy")
    ap.add_argument("--extract-flags", default="")
    ap.add_argument("--port", type=int, default=5001)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    CFG.update(project_dir=os.path.abspath(args.project_dir), python=args.python,
               host=args.host, port=args.port,          # so launched tools can point back here
               paddle_python=args.paddle_python,
               out_dir=os.path.abspath(args.out_dir or "Lab_Reports_Out"),   # cwd-relative
               in_dir=os.path.abspath(args.in_dir or "Lab_Reports_In"),
               processed_dir=os.path.abspath(args.processed_dir or "Lab_Reports_Processed"),
               ai_in_dir=os.path.abspath(args.ai_in_dir or "AI_In"),
               ai_json_dir=os.path.abspath(args.ai_json_dir or "AI_Json"),
               ai_out_dir=os.path.abspath(args.ai_out_dir or "AIOut"),
               ai_jsonout_dir=os.path.abspath(args.ai_jsonout_dir or "Json_Out"),
               downloads_dir=os.path.abspath(os.path.expanduser(
                   args.downloads_dir or "~/Downloads")),
               work_dir=os.path.abspath(args.work_dir or tempfile.gettempdir()),
               receipts_in_dir=os.path.abspath(args.receipts_in_dir or "receipts_in"),
               receipts_saved_dir=os.path.abspath(
                   args.receipts_saved_dir or "receipts_saved"),
               documents_in_dir=os.path.abspath(args.documents_in_dir or "documents_in"),
               documents_out_dir=os.path.abspath(args.documents_out_dir or "documents_out"),
               documents_deleted_dir=os.path.abspath(
                   args.documents_deleted_dir or "documents_deleted"),
               model=args.model,
               vision_model=args.vision_model,
               extract_flags=args.extract_flags.split() if args.extract_flags else [])
    os.makedirs(CFG["out_dir"], exist_ok=True)
    os.makedirs(CFG["receipts_in_dir"], exist_ok=True)
    os.makedirs(CFG["receipts_saved_dir"], exist_ok=True)
    os.makedirs(CFG["documents_in_dir"], exist_ok=True)
    os.makedirs(CFG["documents_out_dir"], exist_ok=True)
    os.makedirs(CFG["documents_deleted_dir"], exist_ok=True)
    # Share config with the lab_intake blueprint (already mounted at /lab above,
    # before CSRF exemption, so its POSTs stay exempt like the other non-money forms).
    lab_intake.CFG.update(CFG, date_fmt=getattr(args, "date_format", "mdy"),
                          corrections_path=os.path.abspath("corrections.jsonl"))

    # Expense receipts: OCR verify screen at /receipts (System B, parallel to labs).
    from blueprints import receipts as receipts_mod
    receipts_mod.CFG.update(
        db=DB_NAME,
        in_dir=CFG["receipts_in_dir"],
        saved_dir=CFG["receipts_saved_dir"],
        corrections_path=os.path.abspath("receipt_corrections.jsonl"),
        model=args.model,
        paddle_python=args.paddle_python,
        vision_model=args.vision_model,
        use_stub=("--stub" in (CFG.get("extract_flags") or [])),
    )

    # General Documents: image/PDF -> text converter + database at /general-documents.
    from blueprints import general_documents as gendocs_mod
    gendocs_mod.CFG.update(
        db=DB_NAME,
        in_dir=CFG["documents_in_dir"],
        out_dir=CFG["documents_out_dir"],
        deleted_dir=CFG["documents_deleted_dir"],
        vision_model=args.vision_model,
        paddle_python=args.paddle_python,
        use_stub=("--stub" in (CFG.get("extract_flags") or [])),
    )

    # Albert: load the embedding model + schema hash now, not on the first
    # spoken question (voice_spec.md section 6, warm-up).
    threading.Thread(target=voice_mod.warm, name="albert-warm", daemon=True).start()
    # Purchasing: read the Slack threads of sent orders for replies (read-only
    # on Slack; Albert's own voice questions are not polled -- QUEUE-FLOW is off).
    try:
        import slack_inbox
        if not slack_inbox.ensure_purchasing_poller():
            print("note: SLACK_BOT_TOKEN not set -- purchasing replies won't be checked")
    except Exception as e:                                        # noqa: BLE001
        print(f"note: purchasing reply checker not started: {e}")
    try:                                   # vendor replies for watched orders: Gmail + DrugMaster's thread
        import reply_capture
        reply_capture.ensure_watcher()
    except Exception as e:                                        # noqa: BLE001
        print(f"note: vendor reply capture not started: {e}")

    print(f"Hippocampus -> http://{args.host}:{args.port}  "
          f"(labs/receipts/drugs/ask/workouts/llm/voice/money mounted as blueprints)")
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
