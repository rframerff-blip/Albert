#!/usr/bin/env python3
"""Blueprint: General Documents (a general document converter + database).

Mounted at /general-documents on the merged Hippocampus app.

One screen for importing, reading, titling and searching documents.
  Fields   Document Number (the system's number, automatic and permanent), a live
           Counter (this document's place among the ones still saved, e.g. 30 of 49),
           Title and Group Code (blank on import; the user types them), the document
           preview, and the extracted text (Qwen vision, PaddleOCR fallback).
  Buttons  Import Documents, Search, Back, Next, Save, Delete, Exit.
Import Documents reads images and PDFs from documents_in/ in a background
thread (the page shows the same progress overlay as Receipts). Save stores the
document and moves its file to documents_out/ as doc-0001-<original name>; an
unsaved draft leaves its file in documents_in/. Delete moves the original to
documents_deleted/ (saved files keep the doc-000N- name; a name clash gets a
suffix). Document numbers are permanent and never reused after a delete;
Back/Next step to the adjacent existing document, skipping any gaps.
Search has its own three boxes (Title, Group Code, Document Number); see
document_store for the rules. After Save a message stays at the top of the
screen until Exit, or until another document is pulled in (Back, Next, Search,
Import). Exit returns to Hippocampus via exit_nav and never stops the server.
"""
import io
import mimetypes
import os
import shutil
import threading
import time

import psycopg
from psycopg.rows import dict_row
from flask import (
    Blueprint, abort, current_app, jsonify, render_template_string, request,
    send_file, url_for,
)
import albert_settings

import document_extract
import document_store
import exit_nav

general_documents_bp = Blueprint(
    "general_documents", __name__, url_prefix="/general-documents")
TITLE = "General Documents"
CFG = {
    "db": albert_settings.hippo_db(),
    "user": None,
    "host": None,
    "pgport": None,
    "in_dir": None,          # filled by hippocampus_ui.main
    "out_dir": None,
    "deleted_dir": None,
    "ollama_url": "http://localhost:11434",
    "use_stub": False,
    "engine": "auto",
    "vision_model": None,
    "paddle_python": None,
}

# In-memory screen state (local single-user, same idea as the receipts screen).
STATE = {
    "queue": [],             # absolute paths still waiting in documents_in
    "path": None,            # inbox file being edited (or None)
    "draft": None,           # extraction result for that file
    "drafts": {},            # path -> extraction result (Back does not re-read)
    "search_ids": [],        # active Search match set
    "search_criteria": {},
    "search_vals": {},       # what the user typed in the three search boxes
    "flash": None,           # (msg, kind) consumed by the next GET /
    "saved_msg": None,       # the after-Save message; kept until exit / another doc
}

_JOB_LOCK = threading.Lock()
_JOB = {"running": False, "done": False, "phase": "", "message": "", "pos": 0,
        "total": 0, "started": None, "error": None}


# ------------------------------------------------------------------ db / dirs
def connect():
    kw = {"dbname": CFG["db"], "row_factory": dict_row}
    if CFG["user"]:
        kw["user"] = CFG["user"]
    if CFG["host"]:
        kw["host"] = CFG["host"]
    if CFG["pgport"]:
        kw["port"] = CFG["pgport"]
    return psycopg.connect(**kw)


def _dirs():
    in_dir = os.path.abspath(CFG.get("in_dir") or document_extract.IN_DIR)
    out_dir = os.path.abspath(CFG.get("out_dir") or document_extract.OUT_DIR)
    deleted = os.path.abspath(CFG.get("deleted_dir") or document_extract.DELETED_DIR)
    os.makedirs(in_dir, exist_ok=True)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(deleted, exist_ok=True)
    return in_dir, out_dir, deleted


def _load_inbox_queue():
    in_dir, _, _ = _dirs()
    return document_extract.list_inbox(in_dir)


def _read_file(path):
    return document_extract.extract_document(
        path,
        vision_model=CFG.get("vision_model") or None,
        url=CFG.get("ollama_url") or "http://localhost:11434",
        engine=CFG.get("engine") or "auto",
        paddle_python=CFG.get("paddle_python"),
        use_stub=bool(CFG.get("use_stub")),
    )


def _peek_number():
    try:
        with connect() as conn, conn.cursor() as cur:
            return document_store.next_number(cur)
    except Exception:                               # noqa: BLE001 -- display only
        return None


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{{ title }}</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f6f4f;
        --warn:#8a5a00; --err:#8a2020; --mut:#6b6a64; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:1100px; margin:24px auto 48px; padding:0 20px; }
h1 { font-size:20px; margin:0 0 2px; } .sub { color:var(--mut); margin:0 0 18px; }
.card { background:#fff; border:1px solid var(--line); border-radius:10px;
        padding:18px 20px; margin-bottom:16px; }
.banner { border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin-bottom:14px; }
.banner.ok { border-color:#bcd9c8; background:#eef7f1; }
.banner.saved { border-color:#8fc4a5; background:#e2f3e8; font-weight:600; }
.banner.err { border-color:#e0b8b8; background:#faeeee; color:var(--err); }
.banner.warn { border-color:#eecb94; background:#fdf2e2; color:var(--warn); }
label { display:block; font-size:12px; color:var(--mut); margin:10px 0 3px;
        text-transform:uppercase; letter-spacing:.4px; }
input[type=text], textarea { width:100%; padding:7px 9px; border:1px solid var(--line);
        border-radius:6px; font:inherit; background:#fff; }
input[readonly] { background:#f3f1ea; color:var(--mut); }
textarea { min-height:420px; resize:vertical; font:13px/1.45 ui-monospace,Menlo,monospace; }
.grid3 { display:grid; grid-template-columns:1fr 2fr 1fr; gap:0 18px; }
.counter-hero { font-size:2.15rem; font-weight:700; letter-spacing:.02em;
               font-variant-numeric:tabular-nums; line-height:1.15; margin:0 0 12px; }
input[type=number] { width:100%; padding:7px 9px; border:1px solid var(--line);
        border-radius:6px; font:inherit; background:#fff; }
.goto-row { display:flex; gap:8px; align-items:center; margin-top:4px; }
.goto-row .btn { flex:0 0 auto; }
.goto-row input { width:7.5em; flex:0 0 auto; }
.goto-row .goto-note { color:var(--mut); font-size:13px; }
.grid2 { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:6px; }
.btn { padding:9px 16px; border-radius:7px; border:1px solid var(--line);
       background:#fff; font:inherit; cursor:pointer; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.exit { border-color:#c9c6bb; color:var(--mut); }
.btn.danger { border-color:#e0b8b8; color:var(--err); }
.btn.danger:hover { background:#faeeee; }
.pos { float:right; color:var(--mut); font-size:13px; }
.mono { font-family:ui-monospace,Menlo,monospace; font-size:13px; }
.hint { font-size:12px; color:var(--mut); margin:8px 0 0; }
.preview-img { max-width:100%; border:1px solid var(--line); border-radius:6px; display:block; }
.preview-frame { width:100%; height:520px; border:1px solid var(--line); border-radius:6px; }
.nodoc { color:var(--mut); border:1px dashed var(--line); border-radius:6px; padding:30px 12px; text-align:center; }
@media (max-width:760px) {
  .grid3, .grid2 { grid-template-columns:1fr; }
  .btns .btn { flex:1 1 auto; min-height:44px; }
}
.progress-card { display:none; align-items:flex-start; gap:14px; }
.progress-card.busy { display:flex; }
.spinner { width:22px; height:22px; flex:0 0 22px; margin-top:2px;
           border:3px solid #dce8e1; border-top-color:var(--accent);
           border-radius:50%; animation:spin .8s linear infinite; }
@keyframes spin { to { transform:rotate(360deg); } }
.progress-copy { flex:1; min-width:0; }
.progress-copy strong { display:block; font-weight:600; }
.progress-copy .elapsed { color:var(--mut); font-size:13px; font-variant-numeric:tabular-nums; }
.bar { height:8px; background:var(--line); border-radius:99px; overflow:hidden; margin-top:10px; }
.bar > i { display:block; height:100%; width:32%; background:var(--accent);
           border-radius:99px; animation:indeterminate 1.2s ease-in-out infinite; }
@keyframes indeterminate { 0% { transform:translateX(-110%); } 100% { transform:translateX(320%); } }
form.import-busy .btn:not(.exit) { opacity:.5; pointer-events:none; cursor:default; }
form.leaving .btn { opacity:.5; pointer-events:none; cursor:default; }
.progress-card.failed { border-color:#e0b8b8; background:#faeeee; }
.progress-card.failed .spinner, .progress-card.failed .bar { visibility:hidden; }
.progress-card.leaving .elapsed { display:none; }
</style></head><body><div class=wrap>
<h1>{{ title }} <span class=pos>{{ pos }}</span></h1>
<p class=sub>Documents in, text out. Import Documents reads images and PDFs from
  <span class=mono>documents_in/</span>; Save files the original in
  <span class=mono>documents_out/</span>; Delete moves it to
  <span class=mono>documents_deleted/</span>.</p>
{% if saved_msg %}<div class="banner saved" id="saved-banner">{{ saved_msg }}</div>{% endif %}
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
<div id="import-progress" class="card progress-card{% if import_busy %} busy{% endif %}"
     data-progress-url="{{ progress_url }}" role="status" aria-live="polite">
  <div class="spinner" aria-hidden="true"></div>
  <div class="progress-copy">
    <strong id="import-status">{% if import_busy and msg %}{{ msg }}{% else %}Reading document with Qwen vision&hellip;{% endif %}</strong>
    <div class="elapsed" id="import-elapsed">Elapsed 0s</div>
    <div class="bar" aria-hidden="true"><i></i></div>
  </div>
</div>
{{ body | safe }}
</div>
<script>
(function () {
  var box = document.getElementById("import-progress");
  var form = document.getElementById("doc-form");
  if (!box || !form) return;
  var statusEl = document.getElementById("import-status");
  var elapsedEl = document.getElementById("import-elapsed");
  var progressUrl = box.getAttribute("data-progress-url") || "/general-documents/progress";
  // Never read the form.action property: buttons named "action" shadow it.
  var actionUrl = form.getAttribute("data-action-url") || form.getAttribute("action") || "/general-documents/action";
  var pollTimer = null, tickTimer = null, t0 = null, finished = false, startPending = false;

  function fmt(seconds) {
    var s = Math.max(0, Math.floor(Number(seconds) || 0));
    var m = Math.floor(s / 60), r = s % 60;
    return m ? (m + "m " + r + "s") : (r + "s");
  }
  function setStatus(text) { if (statusEl && text) statusEl.textContent = text; }
  function setButtonsDisabled(on, includeExit) {
    form.classList.toggle("import-busy", !!on);
    form.classList.toggle("leaving", !!(on && includeExit));
    Array.prototype.forEach.call(form.querySelectorAll("button"), function (b) {
      if (!includeExit && b.getAttribute("value") === "exit") return;
      b.disabled = !!on;
    });
  }
  function pinAction(act) {
    // Keep the chosen action in a hidden field so disabling the clicked
    // button cannot drop it from the POST.
    var hidden = form.querySelector("input[type=hidden][name=action][data-leave]");
    if (!hidden) {
      hidden = document.createElement("input");
      hidden.type = "hidden"; hidden.name = "action";
      hidden.setAttribute("data-leave", "1");
      form.appendChild(hidden);
    }
    hidden.value = act;
  }
  function stopTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
    if (window.__docImportPoll) { clearInterval(window.__docImportPoll); window.__docImportPoll = null; }
  }
  function tick() {
    if (!t0 || !elapsedEl) return;
    elapsedEl.textContent = "Elapsed " + fmt((Date.now() - t0) / 1000);
  }
  function showLeaveOverlay(msg) {
    finished = true; startPending = false; stopTimers();
    box.classList.remove("failed");
    box.classList.add("busy", "leaving");
    setStatus(msg);
    if (elapsedEl) elapsedEl.textContent = "";
    setButtonsDisabled(true, true);
  }
  function showWorkingOverlay(msg) {
    // Back/Next that has to read a document: show it is working (page reloads when done).
    box.classList.remove("failed");
    box.classList.add("busy");
    setStatus(msg);
    t0 = Date.now(); tick();
    tickTimer = setInterval(tick, 250);
    window.setTimeout(function () { setButtonsDisabled(true, false); }, 0);
  }
  function setBusy(on) {
    box.classList.toggle("busy", !!on);
    if (on) box.classList.remove("failed");
    setButtonsDisabled(on);
  }
  function fail(msg) {
    finished = true; startPending = false; stopTimers();
    setStatus(msg || "Import did not start. Try again.");
    setButtonsDisabled(false);
    box.classList.add("busy", "failed");
  }
  function applyLive(d) {
    if (!d) return;
    if (d.message) setStatus(d.message);
    if ((d.running || d.done) && typeof d.elapsed_s === "number") {
      t0 = Date.now() - (d.elapsed_s * 1000);
      if (elapsedEl) elapsedEl.textContent = "Elapsed " + fmt(d.elapsed_s);
    }
  }
  function handleSnapshot(d) {
    if (finished || !d) return;
    if (d.running || d.done) applyLive(d);
    if (d.done && !d.running) {
      finished = true; stopTimers();
      if (d.phase === "empty" || d.error) { fail(d.error || d.message || "No documents in documents_in/."); return; }
      window.location.reload();
      return;
    }
    if (!startPending && !d.running && !d.done) {
      fail("Import did not start. The server never began reading the document.");
    }
  }
  function startTimers() {
    stopTimers();
    if (!t0) t0 = Date.now();
    tick();
    tickTimer = setInterval(tick, 250);
    pollTimer = setInterval(function () {
      if (startPending || finished) return;
      fetch(progressUrl, { headers: { "Accept": "application/json" }, cache: "no-store" })
        .then(function (r) { return r.json(); }).then(handleSnapshot).catch(function () {});
    }, 500);
    window.__docImportPoll = pollTimer;
  }
  function startImport() {
    if (startPending) return;
    finished = false; t0 = Date.now();
    setBusy(true);
    setStatus("Preparing document\u2026");
    startPending = true;
    startTimers();
    var fd = new FormData(form);
    fd.set("action", "import");
    fd.set("async", "1");
    var post;
    try {
      post = fetch(actionUrl, { method: "POST", body: fd,
        headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" }, cache: "no-store" });
    } catch (err) { fail("Import could not be sent: " + err); return; }
    post.then(function (r) {
      if (!r.ok) throw new Error("Start failed (HTTP " + r.status + ")");
      return r.json();
    }).then(function (d) { startPending = false; handleSnapshot(d); })
      .catch(function (err) { fail("Import did not start: " + (err && err.message ? err.message : err)); });
  }
  // Enter in a text box must not fire the first button (Import). In the
  // Go To box it means Go To; in the other search boxes it means Search;
  // in the document boxes it does nothing.
  form.addEventListener("keydown", function (e) {
    if (e.key !== "Enter" || !e.target || e.target.tagName !== "INPUT") return;
    e.preventDefault();
    var name = e.target.name || "";
    if (name === "goto") {
      var gb = form.querySelector("button[value=goto]");
      if (gb && !gb.disabled) gb.click();
      return;
    }
    if (name.indexOf("s_") === 0) {
      var sb = form.querySelector("button[value=search]");
      if (sb) sb.click();
    }
  });
  form.addEventListener("submit", function (e) {
    var submitter = e.submitter || document.activeElement;
    var act = "";
    if (submitter) act = (submitter.getAttribute && submitter.getAttribute("value")) || submitter.value || "";
    if (act === "import") { e.preventDefault(); startImport(); return; }
    if (act === "exit") { pinAction(act); showLeaveOverlay("Exiting\u2026"); return; }
    var mode = (form.querySelector("input[name=mode]") || {}).value;
    if ((act === "next" || act === "back") && mode === "import") {
      pinAction(act);
      showWorkingOverlay("Reading the next document with Qwen vision\u2026 (a document already read opens at once)");
    }
  });
  if (box.classList.contains("busy")) {
    setBusy(true); startPending = false; startTimers();
    fetch(progressUrl, { headers: { "Accept": "application/json" }, cache: "no-store" })
      .then(function (r) { return r.json(); }).then(handleSnapshot).catch(function () {});
  }
})();
</script>
</body></html>"""

EDIT = """
<form id="doc-form" method=post action="{{ url_for('.action') }}" data-action-url="{{ url_for('.action') }}">
<input type=hidden name=doc_id value="{{ doc_id or '' }}">
<input type=hidden name=source_name value="{{ source_name or '' }}">
<input type=hidden name=original_filename value="{{ rec.original_filename or '' }}">
<input type=hidden name=mode value="{{ mode }}">

<div class=card>
  <div style="font-weight:600;margin-bottom:4px">Search</div>
  <div class=grid3>
    <div><label>Title</label>
      <input type=text name=s_title value="{{ sv.get('title', '') }}" autocomplete=off></div>
    <div><label>Group Code</label>
      <input type=text name=s_group_code value="{{ sv.get('group_code', '') }}" autocomplete=off></div>
    <div><label>Document Number</label>
      <input type=text name=s_number value="{{ sv.get('number', '') }}" autocomplete=off inputmode=numeric></div>
  </div>
  <label>Go to counter</label>
  <div class=goto-row>
    <button class="btn primary" name=action value=goto type=submit
            {% if goto_max < 1 %}disabled{% endif %}>Go To</button>
    <input type=number name=goto min=1 {% if goto_max >= 1 %}max="{{ goto_max }}"{% endif %}
           step=1 value="{{ sv.get('goto', '') }}" inputmode=numeric autocomplete=off
           {% if goto_max < 1 %}disabled placeholder="No documents"{% else %}placeholder="1–{{ goto_max }}"{% endif %}>
    {% if goto_max < 1 %}<span class=goto-note>No documents</span>{% endif %}
  </div>
  <p class=hint>Fill whichever you know: Title alone, Group Code alone, Document Number alone,
    or Title and Group Code together. A Document Number wins over the other two.
    Upper or lower case and stray punctuation do not matter. Go To jumps to a Counter
    position (1 to {{ goto_max if goto_max else 0 }}) and then Back and Next walk every document from there.</p>
</div>

<div class=card>
  <div class=counter-hero id=doc-counter>{{ counter_shown }}</div>
  <div style="font-weight:600;margin-bottom:4px">Document
    {% if doc_id %}<span class=mono>number {{ doc_id }}</span>{% endif %}
    {% if rec.original_filename %}<span class=mono> &middot; {{ rec.original_filename }}</span>{% endif %}
    {% if doc_id %}<span style="font-weight:400;margin-left:10px">{{ original_link(doc_id) }}</span>{% endif %}
  </div>
  <div class=grid3>
    <div><label>Document Number</label>
      <input type=text name=number value="{{ number_shown }}" readonly tabindex=-1></div>
    <div><label>Title</label>
      <input type=text name=title value="{{ rec.title or '' }}" autocomplete=off></div>
    <div><label>Group Code</label>
      <input type=text name=group_code value="{{ rec.group_code or '' }}" autocomplete=off></div>
  </div>
  <div class=grid2 style="margin-top:6px">
    <div><label>Document</label>
      {% if preview_url %}
        {% if preview_is_pdf %}<iframe class=preview-frame src="{{ preview_url }}" title="Document preview"></iframe>
        {% else %}<a href="{{ preview_url }}" target=_blank><img class=preview-img src="{{ preview_url }}" alt="Document preview"></a>{% endif %}
      {% else %}<div class=nodoc>No document on screen. Import Documents, or Search / Next / Back.</div>{% endif %}
    </div>
    <div><label>Extracted text</label>
      <textarea name=extracted_text spellcheck=false>{{ rec.extracted_text or '' }}</textarea></div>
  </div>
  <p class=hint>
    {% if mode == 'import' %}
      Import queue: document {{ import_pos }} of {{ import_total }}. Back and Next walk
      <span class=mono>documents_in/</span> without saving. Type a Title and Group Code, then Save.
    {% elif mode == 'search' %}
      Search active &mdash; match {{ search_pos }} of {{ search_total }}. Back and Next walk the
      matches; at either end you get &ldquo;No More Records&rdquo;.
    {% else %}
      Back and Next walk the saved documents by Document Number.
      The Document Number never changes; Counter is this document&rsquo;s place
      among the ones still saved.
      {% if waiting %}{{ waiting }} file(s) waiting in <span class=mono>documents_in/</span> &mdash; press Import Documents.{% endif %}
    {% endif %}
  </p>
</div>

<div class=btns>
  <button class="btn primary" name=action value=import type=submit>Import Documents</button>
  <button class="btn primary" name=action value=search type=submit>Search</button>
  <button class="btn primary" name=action value=back type=submit>Back</button>
  <button class="btn primary" name=action value=next type=submit>Next</button>
  <button class="btn primary" name=action value=save type=submit>Save</button>
  <button class="btn danger" name=action value=delete type=submit formnovalidate
          onclick="return confirm('Delete this document?\\n\\nOK = Yes\\nCancel = No')">Delete</button>
  <button class="btn exit" name=action value=exit type=submit formnovalidate>Exit</button>
</div>
</form>
"""


def page(body, pos="", msg=None, msg_kind="ok", import_busy=False):
    return render_template_string(
        PAGE, body=body, pos=pos, msg=msg, msg_kind=msg_kind, title=TITLE,
        import_busy=import_busy, saved_msg=STATE.get("saved_msg"),
        progress_url=url_for(".import_progress"))


def _blank_rec():
    return {"title": "", "group_code": "", "extracted_text": "", "original_filename": ""}


def _rec_for_form(row):
    out = _blank_rec()
    if row:
        for k in out:
            out[k] = row.get(k) or ""
    return out


def _counts(doc_id=None, is_new=False):
    """(position, total) among saved documents, or (0, 0) if the table cannot be read."""
    try:
        with connect() as conn, conn.cursor() as cur:
            return document_store.counter(cur, None if is_new else doc_id)
    except Exception:                               # noqa: BLE001 -- display only
        return 0, 0


def _counter_text(doc_id=None, is_new=False):
    """Live Counter label from the database, or a dash if the table cannot be read."""
    pos, total = _counts(doc_id, is_new=is_new)
    return document_store.format_counter(pos, total, is_new=is_new)


def render_screen(rec=None, doc_id=None, source_name=None, mode="idle", msg=None,
                  msg_kind="ok", search_pos=0, search_total=0, import_pos=0,
                  import_total=0, pos="", import_busy=False):
    row = _rec_for_form(rec)
    preview_url, is_pdf = None, False
    if doc_id:
        preview_url = url_for(".saved_file", doc_id=doc_id)
        is_pdf = ((rec or {}).get("stored_path") or "").lower().endswith(".pdf") or \
            (row.get("original_filename") or "").lower().endswith(".pdf")
    elif source_name:
        preview_url = url_for(".inbox_file", name=source_name)
        is_pdf = source_name.lower().endswith(".pdf")
    if doc_id:
        number_shown = str(doc_id)
        pos, total = _counts(doc_id)
        counter_shown = document_store.format_counter(pos, total)
    else:
        n = _peek_number()
        number_shown = str(n) if n else ""
        # An unsaved import draft previews the position it will take when saved.
        pos, total = _counts(is_new=True)
        if source_name or mode == "import":
            counter_shown = document_store.format_counter(pos, total, is_new=True)
        else:
            counter_shown = "—"
    try:
        waiting = len(_load_inbox_queue()) if mode == "idle" else 0
    except OSError:
        waiting = 0
    body = render_template_string(
        EDIT, rec=row, doc_id=doc_id, source_name=source_name or "", mode=mode,
        sv=STATE.get("search_vals") or {}, number_shown=number_shown,
        counter_shown=counter_shown, goto_max=total,
        preview_url=preview_url, preview_is_pdf=is_pdf, waiting=waiting,
        original_link=lambda did: __import__("originals").link_html("document", did),
        search_pos=search_pos, search_total=search_total,
        import_pos=import_pos, import_total=import_total)
    return page(body, pos=pos, msg=msg, msg_kind=msg_kind, import_busy=import_busy)


# ------------------------------------------------------------------ state helpers
def _set_flash(msg, kind="ok"):
    STATE["flash"] = (msg, kind)


def _pop_flash():
    flash = STATE.pop("flash", None)
    STATE["flash"] = None
    return (flash[0], flash[1]) if flash else (None, "ok")


def _clear_saved():
    STATE["saved_msg"] = None


def _clear_search():
    STATE["search_ids"] = []
    STATE["search_criteria"] = {}


def _reset_state():
    STATE.update(queue=[], path=None, draft=None, drafts={}, search_ids=[],
                 search_criteria={}, search_vals={}, flash=None, saved_msg=None)


def _basename_or_none(path):
    return os.path.basename(path) if path else None


def _path_from_name(name):
    """documents_in path for a form-supplied file name, only if it is really there."""
    if not name or os.path.basename(name) != name:
        return None
    in_dir, _, _ = _dirs()
    path = os.path.join(in_dir, name)
    return path if os.path.isfile(path) else None


# ------------------------------------------------------------------ import job
def _job_snapshot():
    with _JOB_LOCK:
        started = _JOB["started"]
        elapsed = (time.time() - started) if started else 0.0
        return {"running": _JOB["running"], "done": _JOB["done"], "phase": _JOB["phase"],
                "message": _JOB["message"], "pos": _JOB["pos"], "total": _JOB["total"],
                "elapsed_s": round(elapsed, 1), "error": _JOB["error"]}


def _job_update(**kw):
    with _JOB_LOCK:
        _JOB.update(kw)


def _job_is_running():
    with _JOB_LOCK:
        return bool(_JOB["running"])


def _format_job_message(phase, pos, total, detail=None):
    n = f"document {pos} of {total}" if total else "document"
    page_note = f" ({detail})" if detail and phase in ("vision", "paddle") else ""
    labels = {
        "start": f"Preparing {n}\u2026",
        "prepare": f"Preparing {n}\u2026",
        "vision": f"Reading {n}{page_note} with Qwen vision\u2026",
        "paddle": f"Vision incomplete \u2014 running PaddleOCR fallback for {n}{page_note}\u2026",
        "done": f"Finished reading {n}.",
        "error": detail or f"Failed reading {n}.",
        "empty": "No documents in documents_in/.",
    }
    return labels.get(phase, detail or labels["start"])


def _on_extract_progress(phase, detail=None):
    with _JOB_LOCK:
        pos, total = _JOB["pos"], _JOB["total"]
        _JOB["phase"] = phase
        _JOB["message"] = _format_job_message(phase, pos, total, detail)


def _reset_import_job():
    """Drop leftover job state. Tests call this between cases."""
    document_extract.set_progress_hook(None)
    with _JOB_LOCK:
        _JOB.update(running=False, done=False, phase="", message="", pos=0,
                    total=0, started=None, error=None)
    STATE["flash"] = None


def _wants_json():
    if (request.form.get("async") or "").strip() == "1":
        return True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    return request.accept_mimetypes.best_match(["application/json", "text/html"]) == "application/json"


def _start_import_job():
    """Start a background import. Returns 'started', 'running' or 'empty'."""
    with _JOB_LOCK:
        if _JOB["running"]:
            return "running"
        queue = _load_inbox_queue()
        if not queue:
            _JOB.update(running=False, done=True, phase="empty",
                        message=_format_job_message("empty", 0, 0), pos=0, total=0,
                        started=time.time(), error=None)
            _set_flash("No documents in documents_in/.", "warn")
            return "empty"
        _JOB.update(running=True, done=False, error=None, started=time.time(),
                    phase="start", pos=1, total=len(queue),
                    message=_format_job_message("start", 1, len(queue)))
    document_extract.set_progress_hook(_on_extract_progress)
    app = current_app._get_current_object()
    threading.Thread(target=_run_import_job, args=(app,), name="document-import",
                     daemon=True).start()
    return "started"


def _run_import_job(app):
    try:
        with app.app_context():
            _import_first_document()
        with _JOB_LOCK:
            pos, total = _JOB["pos"], _JOB["total"]
        _job_update(phase="done", message=_format_job_message("done", pos, total),
                    running=False, done=True, error=None)
    except Exception as e:                           # noqa: BLE001
        _set_flash(f"Import failed: {e}", "err")
        with _JOB_LOCK:
            pos, total = _JOB["pos"] or 1, _JOB["total"]
        _job_update(phase="error", message=_format_job_message("error", pos, total, str(e)),
                    running=False, done=True, error=str(e))
    finally:
        document_extract.set_progress_hook(None)


def _read_into_state(path):
    """Read one inbox file (or reuse the cached read). Returns (draft, msg, kind)."""
    name = os.path.basename(path)
    cached = STATE["drafts"].get(path)
    if cached is not None:
        return cached, f"Loaded {name}.", "ok"
    try:
        draft = _read_file(path)
        STATE["drafts"][path] = draft
        how = {"vision": "", "ocr": " (vision failed; read by PaddleOCR - check it)",
               "stub": ""}.get(draft.get("extraction_method"), "")
        extra = f" Warning: {'; '.join(draft['warnings'])}" if draft.get("warnings") else ""
        return draft, f"Loaded {name}.{how}{extra}", "warn" if extra else "ok"
    except Exception as e:                           # noqa: BLE001
        return {"original_filename": name}, f"Could not read {name}: {e}", "err"


def _import_first_document():
    """Fill STATE from documents_in and read the first file. 'empty' or 'ok'."""
    queue = _load_inbox_queue()
    _clear_search()
    STATE["search_vals"] = {}
    _clear_saved()                                   # a document is being pulled in
    if not queue:
        STATE.update(queue=[], path=None, draft=None)
        _set_flash("No documents in documents_in/.", "warn")
        return "empty"
    path = queue[0]
    draft, msg, kind = _read_into_state(path)
    STATE.update(queue=queue, path=path, draft=draft)
    _set_flash(msg, kind)
    return "ok"


def import_neighbor(direction, path, queue):
    """Next or previous inbox path, or None off the end ('next' on no path = first)."""
    if not queue:
        return None
    if path and path in queue:
        idx = queue.index(path)
        if direction == "next":
            return queue[idx + 1] if idx + 1 < len(queue) else None
        return queue[idx - 1] if idx > 0 else None
    return queue[0] if direction == "next" else None


def _fresh_import_queue():
    queue = STATE.get("queue") or []
    on_disk = _load_inbox_queue()
    if not queue:
        return list(on_disk)
    disk = set(on_disk)
    return [p for p in queue if p in disk] or list(on_disk)


def _show_import_draft(path, draft, msg, kind):
    full = _load_inbox_queue()
    pos = full.index(path) + 1 if path in full else 1
    return render_screen(
        rec=draft, source_name=os.path.basename(path), mode="import",
        import_pos=pos, import_total=len(full), msg=msg, msg_kind=kind,
        pos=f"import {pos} of {len(full)}")


def _step_import(direction):
    """Back/Next through documents_in/ without saving."""
    queue = _fresh_import_queue()
    path = STATE.get("path")
    target = import_neighbor(direction, path, queue)
    if not target:
        if path and path in queue and STATE.get("draft") is not None:
            return _show_import_draft_end(path)
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    _clear_saved()
    draft, msg, kind = _read_into_state(target)
    STATE.update(queue=queue, path=target, draft=draft)
    return _show_import_draft(target, draft, msg, kind)


def _show_import_draft_end(path):
    full = _load_inbox_queue()
    pos = full.index(path) + 1 if path in full else 1
    return render_screen(
        rec=STATE.get("draft"), source_name=os.path.basename(path), mode="import",
        import_pos=pos, import_total=len(full), msg="No More Records", msg_kind="warn",
        pos=f"import {pos} of {len(full)}")


# ------------------------------------------------------------------ search / saved walk
def _form_doc_id(form):
    try:
        return int(form.get("doc_id") or 0) or None
    except ValueError:
        return None


def _search_vals(form):
    return {"title": form.get("s_title", ""), "group_code": form.get("s_group_code", ""),
            "number": form.get("s_number", ""), "goto": form.get("goto", "")}


def _form_rec(form):
    return {k: form.get(k, "") for k in ("title", "group_code", "extracted_text", "original_filename")}


def _screen_for_row(row, mode, msg, kind, search_pos=0, search_total=0, pos=""):
    return render_screen(rec=row, doc_id=row["id"], mode=mode, msg=msg, msg_kind=kind,
                         search_pos=search_pos, search_total=search_total, pos=pos)


def _do_goto(form):
    """Open the saved document at a Counter position. Clears any search walk."""
    vals = _search_vals(form)
    STATE["search_vals"] = vals
    rec, source_name = _form_rec(form), form.get("source_name") or None
    doc_id = _form_doc_id(form)
    mode = form.get("mode") or "idle"
    try:
        with connect() as conn, conn.cursor() as cur:
            _, total = document_store.counter(cur, None)
            pos = document_store.parse_goto(vals.get("goto"), total)
            target = document_store.id_at_position(cur, pos)
            row = document_store.get_document(cur, target) if target else None
    except ValueError as e:
        return render_screen(rec=rec, doc_id=doc_id, source_name=source_name,
                             mode=mode, msg=str(e), msg_kind="warn")
    except Exception as e:                           # noqa: BLE001
        return render_screen(rec=rec, doc_id=doc_id, source_name=source_name,
                             mode=mode, msg=f"Go To failed: {e}", msg_kind="err")
    if row is None:
        return render_screen(rec=rec, doc_id=doc_id, source_name=source_name,
                             mode=mode, msg=f"Enter 1–{total}" if total else "No documents",
                             msg_kind="warn")
    _clear_search()
    _clear_saved()
    STATE.update(path=None, draft=None, queue=[])
    STATE["search_vals"] = vals                      # keep what was typed, including Go To
    return _screen_for_row(row, "idle", f"Document {row['id']} ({pos} of {total}).", "ok",
                           pos=f"document {row['id']} ({pos} of {total})")


def _do_search(form):
    vals = _search_vals(form)
    STATE["search_vals"] = vals
    try:
        criteria = document_store.search_criteria(
            vals["title"], vals["group_code"], vals["number"])
    except ValueError as e:
        return render_screen(rec=_form_rec(form), doc_id=_form_doc_id(form),
                             source_name=form.get("source_name") or None,
                             mode=form.get("mode") or "idle", msg=str(e), msg_kind="err")
    if not criteria:
        return render_screen(rec=_form_rec(form), doc_id=_form_doc_id(form),
                             source_name=form.get("source_name") or None,
                             mode=form.get("mode") or "idle",
                             msg="Enter a Title, a Group Code, or a Document Number to search.",
                             msg_kind="warn")
    try:
        with connect() as conn, conn.cursor() as cur:
            ids = document_store.find_matching_ids(cur, criteria)
            row = document_store.get_document(cur, ids[0]) if ids else None
    except Exception as e:                           # noqa: BLE001
        return render_screen(mode="idle", msg=f"Search failed: {e}", msg_kind="err")
    STATE["search_criteria"] = criteria
    if not ids or row is None:
        STATE["search_ids"] = []
        return render_screen(mode="search", search_pos=0, search_total=0,
                             msg="No matching documents.", msg_kind="warn")
    STATE["search_ids"] = ids
    STATE.update(path=None, draft=None, queue=[])
    _clear_saved()                                   # another document is pulled in
    return _screen_for_row(row, "search", f"Match 1 of {len(ids)}.", "ok", 1, len(ids),
                           f"match 1 of {len(ids)}")


def _step_search(direction, form):
    ids = STATE.get("search_ids") or []
    if not ids:
        return _do_search(form)
    cur_id = _form_doc_id(form)
    prev_id, next_id = document_store.match_nav(ids, cur_id)
    if cur_id not in ids:
        target = ids[0] if direction == "next" else None
    else:
        target = next_id if direction == "next" else prev_id
    with connect() as conn, conn.cursor() as cur:
        if not target:
            row = document_store.get_document(cur, cur_id) if cur_id else None
            pos = ids.index(cur_id) + 1 if cur_id in ids else 0
            if row is None:
                return render_screen(mode="search", msg="No More Records", msg_kind="warn")
            return _screen_for_row(row, "search", "No More Records", "warn", pos, len(ids),
                                   f"match {pos} of {len(ids)}")
        row = document_store.get_document(cur, target)
    if row is None:
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    _clear_saved()
    pos = ids.index(target) + 1
    return _screen_for_row(row, "search", f"Match {pos} of {len(ids)}.", "ok", pos, len(ids),
                           f"match {pos} of {len(ids)}")


def _step_saved(direction, doc_id):
    """Back/Next through saved documents by number. Next on a blank screen opens the first."""
    try:
        with connect() as conn, conn.cursor() as cur:
            this, prev_id, next_id, pos, total = document_store.nav(cur, doc_id)
            target = (next_id if doc_id is not None else this) if direction == "next" else prev_id
            if not target:
                row = document_store.get_document(cur, doc_id) if doc_id else None
                return render_screen(rec=row, doc_id=doc_id if row else None, mode="idle",
                                     msg="No More Records", msg_kind="warn",
                                     pos=f"document {doc_id}" if row else "")
            row = document_store.get_document(cur, target)
            _, _, _, pos, total = document_store.nav(cur, target)
    except Exception as e:                           # noqa: BLE001
        return render_screen(doc_id=doc_id, mode="idle",
                             msg=f"Could not load document: {e}", msg_kind="err")
    if row is None:
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    _clear_saved()
    return _screen_for_row(row, "idle", f"Document {row['id']} ({pos} of {total}).", "ok",
                           pos=f"document {row['id']} ({pos} of {total})")


# ------------------------------------------------------------------ save / delete
def _blank_or(value):
    return value if value else "(blank)"


def saved_message(doc_id, title, group_code, counter=None):
    mid = f" \u2014 Counter: {counter}" if counter else ""
    return (f"Saved Document {doc_id}{mid} \u2014 Title: {_blank_or(title)}, "
            f"Group Code: {_blank_or(group_code)}")


def _do_save(form, source_name, doc_id):
    fields = document_store.fields_from_form(form)
    mode = form.get("mode") or "idle"
    if doc_id:
        try:
            with connect() as conn, conn.cursor() as cur:
                if document_store.get_document(cur, doc_id) is None:
                    return render_screen(rec=_form_rec(form), mode="idle",
                                         msg=f"Not saved \u2014 Document {doc_id} no longer exists.",
                                         msg_kind="err")
                document_store.update_document(cur, doc_id, fields)
                conn.commit()
                row = document_store.get_document(cur, doc_id)
        except Exception as e:                       # noqa: BLE001
            return render_screen(rec=_form_rec(form), doc_id=doc_id, mode=mode,
                                 msg=f"Not saved \u2014 {e}", msg_kind="err")
        STATE["saved_msg"] = saved_message(doc_id, row["title"], row["group_code"],
                                         _counter_text(doc_id))
        ids = STATE.get("search_ids") or []
        pos = ids.index(doc_id) + 1 if doc_id in ids else 0
        if pos:
            return _screen_for_row(row, "search", None, "ok", pos, len(ids),
                                   f"match {pos} of {len(ids)}")
        return _screen_for_row(row, "idle", None, "ok", pos=f"document {doc_id}")

    src = _path_from_name(source_name)
    if not src:
        return render_screen(
            rec=_form_rec(form), mode=mode, msg="Nothing to save \u2014 press Import Documents "
            "to bring a document in first.", msg_kind="warn")
    _, out_dir, _ = _dirs()
    dest = None
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                new_id = document_store.insert_document(cur, fields)
                dest = document_extract.unique_path(
                    out_dir, document_store.stored_name(new_id, os.path.basename(src)))
                shutil.move(src, dest)
                document_store.set_stored_path(cur, new_id, dest)
            conn.commit()
            with conn.cursor() as cur:
                row = document_store.get_document(cur, new_id)
    except Exception as e:                           # noqa: BLE001
        if dest and os.path.exists(dest) and not os.path.exists(src):
            try:
                shutil.move(dest, src)               # put the original back
            except OSError:
                pass
        return render_screen(rec=_form_rec(form), source_name=source_name, mode=mode,
                             msg=f"Not saved \u2014 {e}", msg_kind="err")
    full = STATE.get("path")
    STATE["drafts"].pop(src, None)
    STATE["queue"] = [p for p in (STATE.get("queue") or []) if p != src]
    if full == src:
        STATE.update(path=None, draft=None)
    STATE["saved_msg"] = saved_message(new_id, row["title"], row["group_code"],
                                         _counter_text(new_id))
    return _screen_for_row(row, "idle", None, "ok", pos=f"document {new_id}")


def _existing_path(*candidates):
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _move_to_deleted(src, dest_name=None):
    """Move src into documents_deleted/, keeping dest_name (or the original
    basename). unique_path adds a -2, -3, ... suffix if that name is taken.
    Returns the destination path, or None if src is already gone."""
    if not src or not os.path.isfile(src):
        return None
    _, _, deleted = _dirs()
    name = dest_name or os.path.basename(src)
    dest = document_extract.unique_path(deleted, name)
    shutil.move(src, dest)
    return dest


def _saved_file_path(row):
    """Where a saved document's original lives, if the file is still on disk."""
    if not row:
        return None
    stored = row.get("stored_path") or ""
    _, out_dir, _ = _dirs()
    return _existing_path(
        stored,
        os.path.join(out_dir, os.path.basename(stored)) if stored else None,
        os.path.join(out_dir, document_store.stored_name(
            row["id"], row.get("original_filename"))) if row.get("id") else None,
    )


def _do_delete(doc_id, source_name, form):
    if doc_id:
        moved = None
        src = None
        try:
            with connect() as conn, conn.cursor() as cur:
                row = document_store.get_document(cur, doc_id)
                if row is None:
                    return render_screen(mode="idle",
                                         msg=f"Document {doc_id} is already gone.",
                                         msg_kind="warn")
                src = _saved_file_path(row)
                dest_name = None
                if src:
                    dest_name = os.path.basename(src)
                elif row.get("original_filename") or row.get("id"):
                    dest_name = document_store.stored_name(
                        doc_id, row.get("original_filename"))
                ids = STATE.get("search_ids") or []
                nxt = None
                if doc_id in ids:
                    i = ids.index(doc_id)
                    nxt = ids[i + 1] if i + 1 < len(ids) else (ids[i - 1] if i > 0 else None)
                    STATE["search_ids"] = [x for x in ids if x != doc_id]
                moved = _move_to_deleted(src, dest_name)
                document_store.delete_document(cur, doc_id)
                conn.commit()
                _clear_saved()
                note = (" The file is in documents_deleted/." if moved
                        else " (No file was found to move.)")
                msg = f"Deleted Document {doc_id}.{note}"
                if nxt and nxt in (STATE.get("search_ids") or []):
                    nxt_row = document_store.get_document(cur, nxt)
                    remaining = STATE["search_ids"]
                    pos = remaining.index(nxt) + 1
                    return _screen_for_row(
                        nxt_row, "search", msg, "ok", pos, len(remaining),
                        f"match {pos} of {len(remaining)}")
        except Exception as e:                       # noqa: BLE001
            if moved and src and os.path.isfile(moved) and not os.path.exists(src):
                try:
                    shutil.move(moved, src)
                except OSError:
                    pass
            return render_screen(rec=_form_rec(form), doc_id=doc_id, mode=form.get("mode") or "idle",
                                 msg=f"Not deleted \u2014 {e}", msg_kind="err")
        return render_screen(mode="idle", msg=msg, msg_kind="ok")
    # An unsaved draft: move its file from documents_in to documents_deleted.
    src = _path_from_name(source_name)
    try:
        moved = _move_to_deleted(src)
    except OSError as e:
        return render_screen(rec=_form_rec(form), source_name=source_name,
                             mode=form.get("mode") or "import",
                             msg=f"Not deleted \u2014 could not move the file: {e}",
                             msg_kind="err")
    if src:
        STATE["drafts"].pop(src, None)
    STATE.update(path=None, draft=None)
    note = (" The file is in documents_deleted/." if moved
            else " (No file was found to move.)")
    return render_screen(mode="idle", msg=f"Draft discarded.{note}", msg_kind="ok")


# ------------------------------------------------------------------ routes
@general_documents_bp.get("/")
def index():
    """Open the screen: blank, ready for Import or Search."""
    _clear_search()
    STATE["search_vals"] = {}
    if _job_is_running():
        snap = _job_snapshot()
        path = STATE.get("path")
        return render_screen(
            rec=STATE.get("draft"), source_name=_basename_or_none(path),
            mode="import" if path else "idle", import_pos=snap.get("pos") or 1,
            import_total=snap.get("total") or 0, import_busy=True,
            msg=snap.get("message") or "Import in progress\u2026", msg_kind="ok")
    _clear_saved()                                   # a fresh visit, not the page after Save
    flash_msg, flash_kind = _pop_flash()
    path = STATE.get("path")
    if path and os.path.exists(path) and STATE.get("draft") is not None:
        return _show_import_draft(path, STATE["draft"], flash_msg, flash_kind)
    return render_screen(mode="idle", msg=flash_msg, msg_kind=flash_kind)


@general_documents_bp.get("/progress")
def import_progress():
    """JSON status for the in-flight Import Documents job."""
    return jsonify(_job_snapshot())


def _send_preview(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".tif", ".tiff"):                     # browsers do not show TIFF
        from PIL import Image
        with Image.open(path) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PNG")
        buf.seek(0)
        return send_file(buf, mimetype="image/png")
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return send_file(path, mimetype=mime)


@general_documents_bp.get("/file/<int:doc_id>")
def saved_file(doc_id):
    """The saved original, for the preview."""
    with connect() as conn, conn.cursor() as cur:
        row = document_store.get_document(cur, doc_id)
    if row is None or not row.get("stored_path"):
        abort(404)
    path = row["stored_path"]
    if not os.path.isfile(path):                     # the project folder was moved
        _, out_dir, _ = _dirs()
        path = os.path.join(out_dir, os.path.basename(path))
    if not os.path.isfile(path):
        abort(404)
    return _send_preview(path)


@general_documents_bp.get("/inbox/<name>")
def inbox_file(name):
    """An unsaved file in documents_in/, for the preview. Plain file names only."""
    path = _path_from_name(name)
    if not path or os.path.splitext(name)[1].lower() not in document_extract.EXTS:
        abort(404)
    return _send_preview(path)


@general_documents_bp.post("/action")
def action():
    act = (request.form.get("action") or "").strip()
    mode = (request.form.get("mode") or "idle").strip()
    doc_id = _form_doc_id(request.form)
    source_name = (request.form.get("source_name") or "").strip() or None

    if act == "exit":
        _reset_state()
        return exit_nav.leave_redirect("home", module="general_documents")

    if act == "import":
        status = _start_import_job()
        snap = _job_snapshot()
        if _wants_json():
            return jsonify(snap)
        if status == "empty":
            return render_screen(mode="idle", msg="No documents in documents_in/.", msg_kind="warn")
        return render_screen(
            mode="import", import_pos=snap.get("pos") or 1, import_total=snap.get("total") or 0,
            import_busy=True, msg=snap.get("message") or "Import in progress\u2026", msg_kind="ok")

    if act in ("next", "back"):
        if mode == "search" or STATE.get("search_ids"):
            return _step_search(act, request.form)
        if mode == "import" or STATE.get("path"):
            return _step_import(act)
        return _step_saved(act, doc_id)

    if act == "goto":
        return _do_goto(request.form)
    if act == "search":
        return _do_search(request.form)
    if act == "delete":
        return _do_delete(doc_id, source_name, request.form)
    if act == "save":
        return _do_save(request.form, source_name, doc_id)
    return render_screen(msg=f"Unknown action: {act}", msg_kind="err", mode=mode)
