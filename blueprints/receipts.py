#!/usr/bin/env python3
"""Blueprint: expense receipts (System B verify screen).

Mounted at /receipts on the merged Hippocampus app.

One edit-default screen for both inbox import (OCR) and database search.
Buttons: Import Receipts, Back, Next, Save, Save and Exit, Exit No Save, Delete, Search.
Import Receipts runs in a background thread; the page shows a spinner, status
text, and elapsed time, and polls /receipts/progress until the draft is ready.
Exit returns to Hippocampus via exit_nav.
"""
import base64
import datetime
import json
import os
import shutil
import threading
import time

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from flask import (
    Blueprint, current_app, jsonify, redirect, render_template_string, request,
    url_for,
)
import albert_settings

import exit_nav
from werkzeug.utils import secure_filename
import receipt_extract
import receipt_store

receipts_bp = Blueprint("receipts", __name__, url_prefix="/receipts")
CFG = {
    "db": albert_settings.hippo_db(),
    "user": None,
    "host": None,
    "pgport": None,
    "in_dir": None,          # filled by hippocampus_ui.main
    "saved_dir": None,
    "corrections_path": None,
    "model": "qwen2.5",
    "ollama_url": "http://localhost:11434",
    "use_stub": False,
    "engine": "auto",
}

# In-memory import queue (local single-user, same idea as lab_intake.PENDING).
STATE = {
    "queue": [],             # absolute paths still waiting in receipts_in
    "path": None,            # current inbox file being edited (or None)
    "draft": None,           # OCR draft dict for corrections logging
    "search_ids": [],        # active Search match set
    "search_criteria": {},   # criteria that produced search_ids
    "flash": None,           # (msg, kind) consumed by the next GET /
}

# Live import status (local single-user). Import starts a background
# thread; the page polls /receipts/progress for real phase text.
_JOB_LOCK = threading.Lock()
_JOB = {
    "running": False,
    "done": False,
    "phase": "",
    "message": "",
    "pos": 0,
    "total": 0,
    "started": None,
    "error": None,
}


# Back/Next inbox walk gate (local single-user). Only one Back/Next step that
# reads an inbox receipt may run at a time. A second Back/Next that arrives
# while one is still reading (double click, second tab, reload + press) waits
# for it and gets the same result page, without starting another read.
_STEP_GATE = threading.Condition()
_STEP = {"active": False, "gen": 0, "results": {}, "kind": None,
         "started": None, "await_reload": False}


FIELDS = [
    ("merchant_name", "Merchant"),
    ("transaction_date", "Date (YYYY-MM-DD)"),
    ("total_amount", "Total"),
    ("currency", "Currency"),
    ("category", "Category"),
    ("notes", "Notes"),
]


# ------------------------------------------------------------------ db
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
    in_dir = os.path.abspath(CFG.get("in_dir") or receipt_extract.IN_DIR)
    saved = os.path.abspath(CFG.get("saved_dir") or receipt_extract.SAVED_DIR)
    os.makedirs(in_dir, exist_ok=True)
    os.makedirs(saved, exist_ok=True)
    return in_dir, saved


def _corrections_path():
    return os.path.abspath(
        CFG.get("corrections_path") or "receipt_corrections.jsonl")


# ------------------------------------------------------------------ corrections
def _encode_draft(draft):
    return base64.b64encode(json.dumps(draft or {}).encode()).decode()


def _decode_draft(b64):
    try:
        return json.loads(base64.b64decode(b64 or "").decode())
    except Exception:
        return {}


def _diff_fields(draft, final):
    changes = []
    for key, _ in FIELDS:
        a = draft.get(key)
        b = final.get(key)
        # normalize empties
        if a == "":
            a = None
        if b == "":
            b = None
        if key == "total_amount":
            try:
                a = float(a) if a is not None else None
            except (TypeError, ValueError):
                pass
            try:
                b = float(b) if b is not None else None
            except (TypeError, ValueError):
                pass
        if a != b:
            changes.append({"field": key, "from": a, "to": b})
    return changes


def record_correction(draft, final):
    """Append one correction record (clean reads included), like lab_intake."""
    rec = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "source_image": final.get("source_image"),
        "merchant_name": final.get("merchant_name"),
        "model": CFG.get("model"),
        "header_changes": _diff_fields(draft or {}, final),
        "draft": draft or {},
        "final": final,
    }
    path = _corrections_path()
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass
    return rec


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Receipts</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f6f4f;
        --warn:#8a5a00; --err:#8a2020; --mut:#6b6a64; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:720px; margin:24px auto 48px; padding:0 20px; }
h1 { font-size:20px; margin:0 0 2px; } .sub { color:var(--mut); margin:0 0 18px; }
.card { background:#fff; border:1px solid var(--line); border-radius:10px;
        padding:18px 20px; margin-bottom:16px; }
.banner { border:1px solid var(--line); border-radius:8px; padding:10px 14px;
          margin-bottom:14px; }
.banner.ok { border-color:#bcd9c8; background:#eef7f1; }
.banner.err { border-color:#e0b8b8; background:#faeeee; color:var(--err); }
.banner.warn { border-color:#eecb94; background:#fdf2e2; color:var(--warn); }
label { display:block; font-size:12px; color:var(--mut); margin:10px 0 3px;
        text-transform:uppercase; letter-spacing:.4px; }
input[type=text], input[type=date], textarea { width:100%; padding:7px 9px; border:1px solid var(--line);
        border-radius:6px; font:inherit; background:#fff; }
a.btn { display:inline-block; text-decoration:none; color:var(--ink); text-align:center; }
a.btn.primary { color:#fff; }
a.btn.exit { color:var(--mut); }
.search-row { display:grid; grid-template-columns:1fr 1fr auto; gap:10px 12px; align-items:end;
              padding:10px 0; border-bottom:1px solid var(--line); }
.search-row:last-child { border-bottom:0; padding-bottom:0; }
.search-row.with-filter { grid-template-columns:1.35fr 1fr 1fr auto; }
.search-row label { margin:0 0 3px; }
.search-row .go-btn { min-width:68px; height:36px; padding:0 16px; }
.table-wrap { overflow-x:auto; -webkit-overflow-scrolling:touch; }
table.rlist { width:100%; border-collapse:collapse; font-size:14px; }
table.rlist th, table.rlist td { padding:8px 10px; border-bottom:1px solid var(--line);
        text-align:left; vertical-align:top; }
table.rlist th { font-size:12px; text-transform:uppercase; letter-spacing:.4px;
        color:var(--mut); background:#f5f3ec; }
table.rlist td.num, table.rlist th.num { text-align:right; white-space:nowrap;
        font-variant-numeric:tabular-nums; }
table.rlist tfoot td { font-weight:600; background:#f5f3ec; border-top:2px solid var(--line); }
.rlinks a { color:var(--accent); text-decoration:none; white-space:nowrap; }
.rlinks a:hover { text-decoration:underline; }
.rlinks .sep { color:var(--mut); margin:0 4px; }
.empty-row { color:var(--mut); text-align:center; padding:18px 10px !important; }
textarea { min-height:88px; resize:vertical; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:18px; }
.btn { padding:9px 16px; border-radius:7px; border:1px solid var(--line);
       background:#fff; font:inherit; cursor:pointer; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
.btn.exit { border-color:#c9c6bb; color:var(--mut); }
.btn.saveexit { border-color:var(--accent); color:var(--accent); }
.btn.danger { border-color:#e0b8b8; color:var(--err); }
.btn.danger:hover { background:#faeeee; }
.pos { float:right; color:var(--mut); font-size:13px; }
.mono { font-family:ui-monospace,Menlo,monospace; font-size:13px; }
.hint { font-size:12px; color:var(--mut); margin:8px 0 0; }
@media (max-width:640px) {
  .grid { grid-template-columns:1fr; }
  .search-row, .search-row.with-filter { grid-template-columns:1fr; }
  .search-row .go-btn { width:100%; min-height:44px; }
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
.progress-copy .elapsed { color:var(--mut); font-size:13px;
                           font-variant-numeric:tabular-nums; }
.bar { height:8px; background:var(--line); border-radius:99px;
       overflow:hidden; margin-top:10px; }
.bar > i { display:block; height:100%; width:32%; background:var(--accent);
           border-radius:99px; animation:indeterminate 1.2s ease-in-out infinite; }
@keyframes indeterminate {
  0% { transform:translateX(-110%); }
  100% { transform:translateX(320%); }
}
form.import-busy .btn:not(.exit) { opacity:.5; pointer-events:none; cursor:default; }
form.leaving .btn { opacity:.5; pointer-events:none; cursor:default; }
.progress-card.failed { border-color:#e0b8b8; background:#faeeee; }
.progress-card.failed .spinner,
.progress-card.failed .bar { visibility:hidden; }
.progress-card.leaving .elapsed { display:none; }
</style></head><body><div class=wrap>
<h1>Receipts <span class=pos>{{ pos }}</span></h1>
<p class=sub>Expense receipts &mdash; edit is the default. Import OCR-fills from
  <span class=mono>receipts_in/</span>; Save moves the original to
  <span class=mono>receipts_saved/</span>.</p>
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
<div id="import-progress" class="card progress-card{% if import_busy %} busy{% endif %}"
     data-progress-url="{{ progress_url }}"
     role="status" aria-live="polite">
  <div class="spinner" aria-hidden="true"></div>
  <div class="progress-copy">
    <strong id="import-status">{% if import_busy and msg %}{{ msg }}{% else %}Reading receipt with Qwen vision&hellip;{% endif %}</strong>
    <div class="elapsed" id="import-elapsed">Elapsed 0s</div>
    <div class="bar" aria-hidden="true"><i></i></div>
  </div>
</div>
{{ body | safe }}
</div>
<script>
(function () {
  var box = document.getElementById("import-progress");
  var form = document.getElementById("receipt-form") || document.querySelector("form[method]");
  if (!box || !form) return;
  var statusEl = document.getElementById("import-status");
  var elapsedEl = document.getElementById("import-elapsed");
  var progressUrl = box.getAttribute("data-progress-url") || "/receipts/progress";
  // Never read the form.action property: buttons named "action" shadow it,
  // and a fetch to that value never reaches /receipts/action.
  var actionUrl = form.getAttribute("data-action-url") || form.getAttribute("action") || "/receipts/action";
  var pollTimer = null, tickTimer = null, t0 = null, finished = false, startPending = false;
  var stepBusy = false;

  function fmt(seconds) {
    var s = Math.max(0, Math.floor(Number(seconds) || 0));
    var m = Math.floor(s / 60), r = s % 60;
    return m ? (m + "m " + r + "s") : (r + "s");
  }
  function setStatus(text) {
    if (statusEl && text) statusEl.textContent = text;
  }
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
      hidden.type = "hidden";
      hidden.name = "action";
      hidden.setAttribute("data-leave", "1");
      form.appendChild(hidden);
    }
    hidden.value = act;
  }
  function showLeaveOverlay(msg) {
    finished = true;
    startPending = false;
    stopTimers();
    box.classList.remove("failed");
    box.classList.add("busy", "leaving");
    setStatus(msg);
    if (elapsedEl) elapsedEl.textContent = "";
    setButtonsDisabled(true, true);
  }
  function showStepOverlay(msg) {
    stopTimers();
    box.classList.remove("failed", "leaving");
    box.classList.add("busy");
    setStatus(msg);
    t0 = Date.now();
    tick();
    tickTimer = setInterval(tick, 250);
    setButtonsDisabled(true, true);
  }
  function setBusy(on) {
    box.classList.toggle("busy", !!on);
    if (on) box.classList.remove("failed");
    setButtonsDisabled(on);
  }
  function stopTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
    if (window.__receiptImportPoll) {
      clearInterval(window.__receiptImportPoll);
      window.__receiptImportPoll = null;
    }
  }
  function tick() {
    if (!t0 || !elapsedEl) return;
    elapsedEl.textContent = "Elapsed " + fmt((Date.now() - t0) / 1000);
  }
  function fail(msg) {
    finished = true;
    startPending = false;
    stepBusy = false;
    stopTimers();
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
      finished = true;
      stopTimers();
      if (d.phase === "empty" || d.error) {
        fail(d.error || d.message || "No receipts in receipts_in/.");
        return;
      }
      window.location.reload();
      return;
    }
    if (!startPending && !d.running && !d.done) {
      fail("Import did not start. The server never began reading the receipt.");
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
        .then(function (r) { return r.json(); })
        .then(handleSnapshot)
        .catch(function () {});
    }, 500);
    window.__receiptImportPoll = pollTimer;
  }
  function startImport() {
    if (startPending) return;
    finished = false;
    t0 = Date.now();
    setBusy(true);
    setStatus("Processing\u2026");
    startPending = true;
    startTimers();
    var fd = new FormData(form);
    fd.set("action", "import");
    fd.set("async", "1");
    var post;
    try {
      post = fetch(actionUrl, {
        method: "POST",
        body: fd,
        headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
        cache: "no-store"
      });
    } catch (err) {
      fail("Import could not be sent: " + err);
      return;
    }
    post.then(function (r) {
      if (!r.ok) throw new Error("Start failed (HTTP " + r.status + ")");
      return r.json();
    }).then(function (d) {
      startPending = false;
      handleSnapshot(d);
    }).catch(function (err) {
      fail("Import did not start: " + (err && err.message ? err.message : err));
    });
  }
  form.addEventListener("submit", function (e) {
    var submitter = e.submitter || document.activeElement;
    var act = "";
    if (submitter) {
      act = (submitter.getAttribute && submitter.getAttribute("value")) || submitter.value || "";
    }
    if (act === "import") {
      e.preventDefault();
      // Import reads a receipt (slow). Share the Back/Next lock so a second
      // Import, or Import while Back/Next is reading, cannot start a read.
      if (stepBusy) {
        return;
      }
      stepBusy = true;
      startImport();
      return;
    }
    if (act === "save_exit" || act === "exit") {
      pinAction(act);
      showLeaveOverlay(act === "save_exit" ? "Saving and exiting\u2026" : "Exiting\u2026");
      return;
    }
    if (act === "next" || act === "back") {
      // Back/Next can read the next receipt (slow). Lock the buttons and show
      // Processing until the result page replaces this one.
      if (stepBusy) {
        e.preventDefault();
        return;
      }
      stepBusy = true;
      pinAction(act);
      showStepOverlay("Processing\u2026");
      return;
    }
    if (stepBusy) {
      e.preventDefault();
    }
  });
  window.addEventListener("pageshow", function (e) {
    // Back/forward cache can restore this page with the buttons still locked.
    if (e.persisted && stepBusy) {
      stepBusy = false;
      stopTimers();
      box.classList.remove("busy", "leaving");
      setButtonsDisabled(false, true);
    }
  });
  if (box.classList.contains("busy")) {
    setBusy(true);
    startPending = false;
    startTimers();
    fetch(progressUrl, { headers: { "Accept": "application/json" }, cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(handleSnapshot)
      .catch(function () {});
  }
})();
</script>
</body></html>"""

EDIT = """
<form id="receipt-form" method=post action="{{ url_for('.action') }}" data-action-url="{{ url_for('.action') }}">
<input type=hidden name=receipt_id value="{{ receipt_id or '' }}">
<input type=hidden name=source_path value="{{ source_path or '' }}">
<input type=hidden name=draft value="{{ draft_b64 }}">
<input type=hidden name=mode value="{{ mode }}">
<input type=hidden name=search_pos value="{{ search_pos }}">
<input type=hidden name=search_total value="{{ search_total }}">

<div class=card>
  <div style="font-weight:600;margin-bottom:4px">receipt
    {% if receipt_id %}<span class=mono>id {{ receipt_id }}</span>{% endif %}
    {% if source_path %}<span class=mono> · {{ source_name }}</span>{% endif %}
    {% if receipt_id %}<span style="font-weight:400;margin-left:10px">{{ original_link(receipt_id) }}</span>{% endif %}
  </div>
  <div class=grid>
    <div><label>Merchant</label>
      <input type=text name=merchant_name value="{{ rec.merchant_name or '' }}"
             autocomplete=off></div>
    <div><label>Date (YYYY-MM-DD)</label>
      <input type=text name=transaction_date
             value="{{ rec.transaction_date or '' }}" placeholder="YYYY-MM-DD"></div>
    <div><label>Total</label>
      <input type=text name=total_amount
             value="{{ rec.total_amount if rec.total_amount is not none else '' }}"></div>
    <div><label>Currency</label>
      <input type=text name=currency value="{{ rec.currency or 'USD' }}" maxlength=3></div>
    <div><label>Category</label>
      <input type=text name=category value="{{ rec.category or '' }}"
             placeholder="Meals, Groceries, Travel…"></div>
  </div>
  <label>Notes</label>
  <textarea name=notes>{{ rec.notes or '' }}</textarea>
  <input type=hidden name=source_image value="{{ rec.source_image or '' }}">
  <p class=hint>
    {% if mode == 'import' %}
      Import queue: receipt {{ import_pos }} of {{ import_total }}.
      Back and Next walk the inbox without saving.
    {% elif mode == 'search' %}
      Search active — match {{ search_pos }} of {{ search_total }}.
      Back and Next walk matches; at either end you get &ldquo;No More Records&rdquo;.
    {% else %}
      Back and Next walk saved receipts. Search uses Merchant, and if filled
      also Date, Total, and/or Category (AND of whatever is present).
      Import Receipts OCR-fills from the inbox.
    {% endif %}
  </p>
</div>

<div class=btns>
  <button class="btn primary" name=action value=import type=submit>Import Receipts</button>
  <button class="btn primary" name=action value=add type=submit formnovalidate
          formaction="{{ url_for('.add') }}" formmethod=get>Add</button>
  <button class="btn primary" name=action value=back type=submit>Back</button>
  <button class="btn primary" name=action value=next type=submit>Next</button>
  <button class="btn primary" name=action value=save type=submit>Save</button>
  <button class="btn saveexit" name=action value=save_exit type=submit>Save and Exit</button>
  <button class="btn exit" name=action value=exit type=submit formnovalidate>Exit No Save</button>
  <button class="btn danger" name=action value=delete type=submit formnovalidate
          onclick="return confirm('Delete this receipt?\\n\\nOK = Yes\\nCancel = No')">Delete</button>
  <button class="btn" name=action value=search type=submit>Search</button>
</div>
</form>
<div class=btns style="margin-top:12px">
  <a class="btn primary" href="{{ list_url }}">List Receipts and Totals</a>
</div>
"""


MANUAL = """
<form id="receipt-add-form" method=post action="{{ url_for('.add') }}"
      enctype="multipart/form-data">
<div class=card>
  <div style="font-weight:600;margin-bottom:4px">add receipt <span class=mono>manual entry</span></div>
  <div class=grid>
    <div><label>Merchant</label>
      <input type=text name=merchant_name value="{{ rec.merchant_name or '' }}"
             autocomplete=off></div>
    <div><label>Date (YYYY-MM-DD)</label>
      <input type=text name=transaction_date
             value="{{ rec.transaction_date or '' }}" placeholder="YYYY-MM-DD"></div>
    <div><label>Total</label>
      <input type=text name=total_amount
             value="{{ rec.total_amount if rec.total_amount is not none else '' }}"></div>
    <div><label>Currency</label>
      <input type=text name=currency value="{{ rec.currency or 'USD' }}" maxlength=3></div>
    <div><label>Category</label>
      <input type=text name=category value="{{ rec.category or '' }}"
             placeholder="Meals, Groceries, Travel&hellip;"></div>
  </div>
  <label>Notes</label>
  <textarea name=notes>{{ rec.notes or '' }}</textarea>
  <label>Image (optional)</label>
  <input type=file name=image accept="image/*,application/pdf,.heic">
  <p class=hint>
    Type the receipt in by hand. Merchant is required. Line items go in Notes,
    the same way imported receipts keep them. An attached image is copied to
    <span class=mono>receipts_saved/</span>. Save stores it like an imported
    receipt, so Back, Next, Search and editing work on it. Cancel returns
    without saving.
  </p>
</div>

<div class=btns>
  <button class="btn primary" name=action value=save type=submit>Save</button>
  <button class="btn exit" name=action value=cancel type=submit formnovalidate>Cancel</button>
</div>
</form>
"""



LIST_SCREEN = """
<div class=card>
  <div style="font-weight:600;margin-bottom:6px">List Receipts and Totals</div>

  <form class="search-row" method=get action="{{ url_for('.list_totals') }}">
    <input type=hidden name=mode value=date>
    {% if return_to %}<input type=hidden name=return_to value="{{ return_to }}">{% endif %}
    <div><label for="date-from">From</label>
      <input id="date-from" type=date name=from value="{{ form_vals.date.from }}"></div>
    <div><label for="date-to">To</label>
      <input id="date-to" type=date name=to value="{{ form_vals.date.to }}"></div>
    <div><button class="btn primary go-btn" type=submit>Go</button></div>
  </form>

  <form class="search-row with-filter" method=get action="{{ url_for('.list_totals') }}">
    <input type=hidden name=mode value=category>
    {% if return_to %}<input type=hidden name=return_to value="{{ return_to }}">{% endif %}
    <div><label for="cat-name">Category</label>
      <input id="cat-name" type=text name=category list="receipt-categories"
             value="{{ form_vals.category.category }}" placeholder="Category…" autocomplete=off></div>
    <div><label for="cat-from">From</label>
      <input id="cat-from" type=date name=from value="{{ form_vals.category.from }}"></div>
    <div><label for="cat-to">To</label>
      <input id="cat-to" type=date name=to value="{{ form_vals.category.to }}"></div>
    <div><button class="btn primary go-btn" type=submit>Go</button></div>
  </form>

  <form class="search-row with-filter" method=get action="{{ url_for('.list_totals') }}">
    <input type=hidden name=mode value=merchant>
    {% if return_to %}<input type=hidden name=return_to value="{{ return_to }}">{% endif %}
    <div><label for="merch-name">Merchant</label>
      <input id="merch-name" type=text name=merchant list="receipt-merchants"
             value="{{ form_vals.merchant.merchant }}" placeholder="Merchant…" autocomplete=off></div>
    <div><label for="merch-from">From</label>
      <input id="merch-from" type=date name=from value="{{ form_vals.merchant.from }}"></div>
    <div><label for="merch-to">To</label>
      <input id="merch-to" type=date name=to value="{{ form_vals.merchant.to }}"></div>
    <div><button class="btn primary go-btn" type=submit>Go</button></div>
  </form>

  <datalist id="receipt-categories">
    {% for c in categories %}<option value="{{ c }}">{% endfor %}
  </datalist>
  <datalist id="receipt-merchants">
    {% for m in merchants %}<option value="{{ m }}">{% endfor %}
  </datalist>
</div>

{% if ran %}
<div class=card>
  <div style="font-weight:600;margin-bottom:8px">{{ heading }}
    <span class=mono style="font-weight:400;color:var(--mut)"> · {{ rows|length }} {{ 'receipt' if rows|length == 1 else 'receipts' }}</span>
  </div>
  <div class=table-wrap>
    <table class=rlist>
      <thead>
        <tr>
          <th>Date</th>
          <th>Merchant</th>
          <th>Category</th>
          <th class=num>Amount</th>
          <th>Notes</th>
          <th>Receipt</th>
        </tr>
      </thead>
      <tbody>
        {% if rows %}
          {% for r in rows %}
          <tr>
            <td style="white-space:nowrap">{{ r.date_str }}</td>
            <td>{{ r.merchant_name or '—' }}</td>
            <td>{{ r.category or '—' }}</td>
            <td class=num>{{ r.amount_str }}</td>
            <td>{{ r.notes_short }}</td>
            <td class=rlinks>
              <a href="{{ r.edit_url }}">Open</a>
              {% if r.orig_url %}<span class=sep>·</span><a href="{{ r.orig_url }}" target="_blank" rel="noopener">Original</a>{% endif %}
            </td>
          </tr>
          {% endfor %}
        {% else %}
          <tr><td colspan=6 class=empty-row>No receipts found</td></tr>
        {% endif %}
      </tbody>
      <tfoot>
        {% if total_lines %}
          {% for cur, amt_str in total_lines %}
          <tr>
            <td colspan=3>{{ 'Total' if loop.first else 'Total (' ~ cur ~ ')' }}</td>
            <td class=num>{{ amt_str }}</td>
            <td colspan=2>{% if loop.first and missing_amt %}<span class=hint>{{ missing_amt }} with no amount not counted</span>{% endif %}</td>
          </tr>
          {% endfor %}
        {% else %}
          <tr>
            <td colspan=3>Total</td>
            <td class=num>0.00</td>
            <td colspan=2>{% if missing_amt %}<span class=hint>{{ missing_amt }} with no amount not counted</span>{% endif %}</td>
          </tr>
        {% endif %}
      </tfoot>
    </table>
  </div>
</div>
{% endif %}

<div class=btns>
  <a class="btn" href="{{ back_url }}">Back to Receipts</a>
  <a class="btn exit" href="{{ exit_url }}">Exit</a>
</div>
"""

def page(body, pos="", msg=None, msg_kind="ok", import_busy=False):
    return render_template_string(
        PAGE, body=body, pos=pos, msg=msg, msg_kind=msg_kind,
        import_busy=import_busy,
        progress_url=url_for(".import_progress"),
    )


def _blank_rec():
    return {
        "merchant_name": "",
        "transaction_date": "",
        "total_amount": "",
        "currency": "USD",
        "category": "",
        "notes": "",
        "source_image": "",
    }


def _rec_for_form(row):
    """DB row or draft dict -> form-friendly strings."""
    if not row:
        return _blank_rec()
    out = _blank_rec()
    out["merchant_name"] = row.get("merchant_name") or ""
    td = row.get("transaction_date")
    if hasattr(td, "isoformat"):
        out["transaction_date"] = td.isoformat()
    else:
        out["transaction_date"] = td or ""
    ta = row.get("total_amount")
    out["total_amount"] = "" if ta is None else str(ta)
    out["currency"] = row.get("currency") or "USD"
    out["category"] = row.get("category") or ""
    out["notes"] = row.get("notes") or ""
    out["source_image"] = row.get("source_image") or ""
    return out


def render_screen(rec=None, receipt_id=None, source_path=None, draft=None,
                  mode="idle", msg=None, msg_kind="ok",
                  search_pos=0, search_total=0,
                  import_pos=0, import_total=0, pos="",
                  import_busy=False):
    body = render_template_string(
        EDIT,
        rec=_rec_for_form(rec),
        receipt_id=receipt_id,
        source_path=source_path or "",
        source_name=os.path.basename(source_path or ""),
        draft_b64=_encode_draft(draft or {}),
        mode=mode,
        search_pos=search_pos,
        search_total=search_total,
        import_pos=import_pos,
        import_total=import_total,
        original_link=lambda rid: __import__("originals").link_html("receipt", rid),
        list_url=url_for(".list_totals", **exit_nav.keep(exit_nav.key_from_request())),
    )
    return page(body, pos=pos, msg=msg, msg_kind=msg_kind,
                import_busy=import_busy)


# ------------------------------------------------------------------ import helpers
def _set_flash(msg, kind="ok"):
    STATE["flash"] = (msg, kind)


def _pop_flash():
    flash = STATE.pop("flash", None)
    if not flash:
        return None, "ok"
    return flash[0], flash[1]


def _job_snapshot():
    with _JOB_LOCK:
        started = _JOB["started"]
        elapsed = (time.time() - started) if started else 0.0
        return {
            "running": _JOB["running"],
            "done": _JOB["done"],
            "phase": _JOB["phase"],
            "message": _JOB["message"],
            "pos": _JOB["pos"],
            "total": _JOB["total"],
            "elapsed_s": round(elapsed, 1),
            "error": _JOB["error"],
        }


def _job_update(**kwargs):
    with _JOB_LOCK:
        _JOB.update(kwargs)


def _job_is_running():
    with _JOB_LOCK:
        return bool(_JOB["running"])


def _format_job_message(phase, pos, total, detail=None):
    n = f"receipt {pos} of {total}" if total else "receipt"
    labels = {
        "start": f"Preparing {n}\u2026",
        "prepare": f"Rotating and resizing {n}\u2026",
        "vision": f"Reading {n} with Qwen vision\u2026",
        "paddle": f"Vision incomplete \u2014 running PaddleOCR fallback for {n}\u2026",
        "done": f"Finished reading {n}.",
        "error": detail or f"Failed reading {n}.",
        "empty": "No receipts in receipts_in/.",
    }
    return labels.get(phase, detail or labels["start"])


def _on_extract_progress(phase, detail=None):
    with _JOB_LOCK:
        pos, total = _JOB["pos"], _JOB["total"]
        _JOB["phase"] = phase
        _JOB["message"] = _format_job_message(phase, pos, total, detail)


def _reset_import_job():
    """Drop leftover job state. Tests call this between cases."""
    receipt_extract.set_progress_hook(None)
    with _JOB_LOCK:
        _JOB.update(running=False, done=False, phase="", message="",
                    pos=0, total=0, started=None, error=None)
    STATE["flash"] = None


def _wants_json():
    if (request.form.get("async") or "").strip() == "1":
        return True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json"


def _start_import_job():
    """Start a background import, or report already-running / empty inbox.

    Returns 'started', 'running', 'empty', or 'blocked' (a Back/Next read
    holds the gate, so no import read is started).
    """
    with _STEP_GATE:
        if _STEP["active"]:
            if _STEP["kind"] == "import":
                return "running"
            # Back/Next is reading a receipt. Do not start another read.
            _STEP["await_reload"] = True
            return "blocked"
        with _JOB_LOCK:
            if _JOB["running"]:
                return "running"
        queue = _load_inbox_queue()
        if not queue:
            with _JOB_LOCK:
                _JOB.update(
                    running=False, done=True, phase="empty",
                    message=_format_job_message("empty", 0, 0),
                    pos=0, total=0, started=time.time(), error=None)
            _set_flash("No receipts in receipts_in/.", "warn")
            return "empty"
        # Hold the Back/Next gate until the import thread finishes reading.
        _STEP["active"] = True
        _STEP["kind"] = "import"
        _STEP["gen"] += 1
        _STEP["started"] = time.time()
    with _JOB_LOCK:
        _JOB.update(
            running=True, done=False, error=None, started=time.time(),
            phase="start", pos=1, total=len(queue),
            message=_format_job_message("start", 1, len(queue)),
        )
    receipt_extract.set_progress_hook(_on_extract_progress)
    app = current_app._get_current_object()
    try:
        threading.Thread(
            target=_run_import_job, args=(app,),
            name="receipt-import", daemon=True,
        ).start()
    except Exception:
        _release_import_gate()
        raise
    return "started"

def _run_import_job(app):
    try:
        with app.app_context():
            _import_first_receipt()
        with _JOB_LOCK:
            pos, total = _JOB["pos"], _JOB["total"]
        _job_update(
            phase="done",
            message=_format_job_message("done", pos, total),
            running=False, done=True, error=None)
    except Exception as e:
        _set_flash(f"Import failed: {e}", "err")
        with _JOB_LOCK:
            pos, total = _JOB["pos"] or 1, _JOB["total"]
        _job_update(
            phase="error",
            message=_format_job_message("error", pos, total, str(e)),
            running=False, done=True, error=str(e))
    finally:
        receipt_extract.set_progress_hook(None)
        _release_import_gate()


def _release_import_gate():
    with _STEP_GATE:
        if _STEP["active"] and _STEP["kind"] == "import":
            _STEP["active"] = False
            _STEP["kind"] = None
            _STEP_GATE.notify_all()


def _load_inbox_queue():
    in_dir, _ = _dirs()
    return receipt_extract.list_inbox(in_dir)


def _receipt_vision_enabled():
    """VL-4B (8 GB) goes straight to PaddleOCR for receipts. Other editions,
    and installs without an edition file, still try Qwen vision first."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "windows", "installer", "edition.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("edition") != "VL-4B"
    except (OSError, ValueError):
        return True


def _ocr_file(path):
    return receipt_extract.extract_receipt(
        path,
        engine=CFG.get("engine") or "auto",
        model=CFG.get("model") or "qwen2.5",
        url=CFG.get("ollama_url") or "http://localhost:11434",
        use_stub=bool(CFG.get("use_stub")),
        paddle_python=CFG.get("paddle_python"),
        vision_model=CFG.get("vision_model") or None,   # None -> $VISION_MODEL / qwen3.6:35b
        use_vision=_receipt_vision_enabled(),
    )


def _vision_note(draft):
    """' (read by the vision model)' when the OCR path failed and vision filled in."""
    return " (OCR failed; read by the vision model - check it)" \
        if (draft or {}).get("extraction_method") == "vision" else ""


def _import_first_receipt(msg_prefix=None):
    """Fill STATE from receipts_in and OCR the first file. No HTTP response.

    Returns 'empty' if the inbox has nothing, otherwise 'ok' (including when
    OCR failed; that is recorded as flash + an empty draft).
    """
    queue = _load_inbox_queue()
    STATE["search_ids"] = []
    STATE["search_criteria"] = {}
    if not queue:
        STATE["queue"] = []
        STATE["path"] = None
        STATE["draft"] = None
        _set_flash("No receipts in receipts_in/.", "warn")
        return "empty"
    path = queue[0]
    prefix = (msg_prefix + " ") if msg_prefix else ""
    try:
        draft = _ocr_file(path)
        msg, kind = (
            f"{prefix}Loaded {os.path.basename(path)}.{_vision_note(draft)}",
            "ok")
    except Exception as e:
        draft = {}
        msg, kind = f"OCR failed for {os.path.basename(path)}: {e}", "err"
    STATE["queue"] = queue
    STATE["path"] = path
    STATE["draft"] = draft
    _set_flash(msg, kind)
    return "ok"


def _begin_import(msg_prefix=None):
    """Synchronous import used only when a caller wants the finished page."""
    status = _import_first_receipt(msg_prefix)
    msg, kind = _pop_flash()
    if status == "empty":
        return render_screen(mode="idle", msg=msg or "No receipts in receipts_in/.",
                             msg_kind=kind or "warn")
    path = STATE.get("path")
    draft = STATE.get("draft") or {}
    queue = STATE.get("queue") or []
    return render_screen(
        rec=draft, source_path=path, draft=draft, mode="import",
        import_pos=1, import_total=len(queue),
        msg=msg, msg_kind=kind,
        pos=f"import 1 of {len(queue)}")


def _fresh_import_queue():
    """STATE queue intersected with what is still in receipts_in/."""
    queue = STATE.get("queue") or []
    on_disk = _load_inbox_queue()
    if not queue:
        return list(on_disk)
    disk = set(on_disk)
    return [p for p in queue if p in disk]


def import_neighbor(direction, path, queue):
    """Next or previous inbox path, or None if the walk ran off the end.

    direction is 'next' or 'back'. If there is no current path, Next starts
    at the first remaining file and Back is off the end.
    """
    if not queue:
        return None
    if path and path in queue:
        idx = queue.index(path)
        if direction == "next":
            return queue[idx + 1] if idx + 1 < len(queue) else None
        return queue[idx - 1] if idx > 0 else None
    if direction == "next":
        return queue[0]
    return None


def _show_import_path(path, *, stay=None, end=False):
    """OCR (or stay put) and render one inbox file, or the No More Records end."""
    if end or not path:
        rec, receipt_id, source_path, draft = None, None, None, None
        mode, ipos, itotal, pos = "idle", 0, 0, ""
        if stay:
            rec, source_path, draft = stay.get("rec"), stay.get("source_path"), stay.get("draft")
            receipt_id = stay.get("receipt_id")
            mode = stay.get("mode") or "import"
            ipos, itotal = stay.get("import_pos") or 0, stay.get("import_total") or 0
            pos = stay.get("pos") or ""
        return render_screen(
            rec=rec, receipt_id=receipt_id, source_path=source_path, draft=draft,
            mode=mode, import_pos=ipos, import_total=itotal,
            msg="No More Records", msg_kind="warn", pos=pos)
    full = _load_inbox_queue()
    try:
        pos = full.index(path) + 1
    except ValueError:
        pos = 1
    try:
        draft = _ocr_file(path)
        msg, kind = f"Loaded {os.path.basename(path)}.{_vision_note(draft)}", "ok"
    except Exception as e:
        draft = {}
        msg, kind = f"OCR failed for {os.path.basename(path)}: {e}", "err"
    STATE["queue"] = full
    STATE["path"] = path
    STATE["draft"] = draft
    return render_screen(
        rec=draft, source_path=path, draft=draft, mode="import",
        import_pos=pos, import_total=len(full),
        msg=msg, msg_kind=kind,
        pos=f"import {pos} of {len(full)}")


def _step_import(direction):
    """Back/Next through receipts_in/ without saving.

    Guarded so a second Back/Next while one is still reading a receipt does
    not start another read; it waits and returns the same result page.
    """
    with _STEP_GATE:
        if _STEP["active"]:
            gen = _STEP["gen"]
            while _STEP["active"] and _STEP["gen"] == gen:
                _STEP_GATE.wait()
            cached = _STEP["results"].get(gen)
            if cached is not None:
                return cached
            return _step_import_current()
        _STEP["active"] = True
        _STEP["kind"] = "step"
        _STEP["gen"] += 1
        _STEP["started"] = time.time()
        gen = _STEP["gen"]
    result = None
    try:
        result = _step_import_now(direction)
        return result
    finally:
        with _STEP_GATE:
            if result is not None:
                _STEP["results"][gen] = result
                for old in [g for g in _STEP["results"] if g < gen - 2]:
                    del _STEP["results"][old]
            _STEP["active"] = False
            _STEP["kind"] = None
            _STEP_GATE.notify_all()


def _step_import_current():
    """Show the inbox receipt currently loaded, without reading anything."""
    path = STATE.get("path")
    if path and os.path.exists(path) and STATE.get("draft") is not None:
        full = _load_inbox_queue()
        try:
            pos = full.index(path) + 1
        except ValueError:
            pos = 1
        draft = STATE.get("draft")
        return render_screen(
            rec=draft, source_path=path, draft=draft, mode="import",
            import_pos=pos, import_total=len(full),
            pos=f"import {pos} of {len(full)}")
    return render_screen(mode="idle")


def _step_import_now(direction):
    """Back/Next through receipts_in/ without saving."""
    queue = _fresh_import_queue()
    path = STATE.get("path")
    target = import_neighbor(direction, path, queue)
    if not target:
        stay = None
        if path and STATE.get("draft") is not None:
            full = _load_inbox_queue()
            try:
                pos = full.index(path) + 1
            except ValueError:
                pos = 1
            stay = dict(rec=STATE.get("draft"), source_path=path,
                        draft=STATE.get("draft"), mode="import",
                        import_pos=pos, import_total=len(full),
                        pos=f"import {pos} of {len(full)}")
        elif direction == "next":
            STATE["queue"] = []
            STATE["path"] = None
            STATE["draft"] = None
        return _show_import_path(None, stay=stay, end=True)
    return _show_import_path(target)


def _advance_import():
    """Next inbox file without saving. Kept as the name Delete/Save already call."""
    return _step_import("next")


def search_neighbor(direction, ids, cur_id):
    """Next or previous id in a search match list, or None at either end."""
    if not ids:
        return None
    prev_id, next_id = receipt_store.match_nav(ids, cur_id)
    if cur_id not in ids:
        return ids[0] if direction == "next" else None
    return next_id if direction == "next" else prev_id


def _step_search(direction, form):
    """Back/Next through the active Search match set."""
    ids = STATE.get("search_ids") or []
    if not ids:
        return _do_search(form)
    try:
        cur_id = int(form.get("receipt_id") or 0) or None
    except ValueError:
        cur_id = None
    target = search_neighbor(direction, ids, cur_id)
    if not target:
        row = None
        if cur_id:
            with connect() as conn, conn.cursor() as cur:
                row = receipt_store.get_receipt(cur, cur_id)
        pos = ids.index(cur_id) + 1 if cur_id in ids else 0
        return render_screen(
            rec=row, receipt_id=cur_id, mode="search",
            search_pos=pos, search_total=len(ids),
            msg="No More Records", msg_kind="warn",
            pos=f"match {pos} of {len(ids)}" if pos else "")
    with connect() as conn, conn.cursor() as cur:
        row = receipt_store.get_receipt(cur, target)
    if row is None:
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    pos = ids.index(target) + 1
    return render_screen(
        rec=row, receipt_id=row["id"], mode="search",
        search_pos=pos, search_total=len(ids),
        msg=f"Match {pos} of {len(ids)}.",
        msg_kind="ok",
        pos=f"match {pos} of {len(ids)}")


def _search_next(form):
    """Next Search match. Kept as the name action() used to call directly."""
    return _step_search("next", form)


def _step_saved(direction, receipt_id):
    """Back/Next through saved receipts by id. Next on a blank form opens the first."""
    try:
        with connect() as conn, conn.cursor() as cur:
            this, prev_id, next_id, pos, total = receipt_store.nav(cur, receipt_id)
            if direction == "next":
                target = next_id if receipt_id is not None else this
            else:
                target = prev_id
            if not target:
                row = receipt_store.get_receipt(cur, receipt_id) if receipt_id else None
                return render_screen(
                    rec=row, receipt_id=receipt_id, mode="idle",
                    msg="No More Records", msg_kind="warn",
                    pos=f"id {receipt_id}" if receipt_id else "")
            row = receipt_store.get_receipt(cur, target)
            _, _, _, pos, total = receipt_store.nav(cur, target)
    except Exception as e:
        return render_screen(
            receipt_id=receipt_id, mode="idle",
            msg=f"Could not load receipt: {e}", msg_kind="err")
    if row is None:
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    return render_screen(
        rec=row, receipt_id=row["id"], mode="idle",
        msg=f"Receipt {pos} of {total}.",
        msg_kind="ok",
        pos=f"id {row['id']} ({pos} of {total})")


def _move_to_saved(src_path):
    """Move original from receipts_in to receipts_saved; return basename used."""
    if not src_path or not os.path.exists(src_path):
        return os.path.basename(src_path) if src_path else None
    _, saved = _dirs()
    dest = receipt_extract.unique_path(saved, os.path.basename(src_path))
    shutil.move(src_path, dest)
    return os.path.basename(dest)


# ------------------------------------------------------------------ routes
# ------------------------------------------------------------------ manual add
MANUAL_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".pdf", ".tiff", ".tif", ".webp", ".heic"}


def _render_manual(rec=None, msg=None, msg_kind="ok"):
    body = render_template_string(MANUAL, rec=_rec_for_form(rec))
    return page(body, msg=msg, msg_kind=msg_kind)


def _manual_rec_from_form(form):
    rec = _blank_rec()
    for key, _ in FIELDS:
        if key in form:
            rec[key] = form.get(key) or ""
    return rec


def _save_manual_image(upload):
    """Copy an optional uploaded image into receipts_saved/. Returns basename or None."""
    if upload is None or not (upload.filename or "").strip():
        return None
    name = secure_filename(upload.filename) or "receipt"
    ext = os.path.splitext(name)[1].lower()
    if ext not in MANUAL_IMAGE_EXTS:
        raise ValueError(
            "image must be a photo or PDF ("
            + ", ".join(sorted(e.lstrip(".") for e in MANUAL_IMAGE_EXTS)) + ")")
    _, saved = _dirs()
    dest = receipt_extract.unique_path(saved, name)
    upload.save(dest)
    if os.path.getsize(dest) == 0:
        os.remove(dest)
        raise ValueError("the uploaded image is empty")
    return os.path.basename(dest)


@receipts_bp.route("/add", methods=["GET", "POST"])
def add():
    """Manual entry: type a receipt in instead of importing an image."""
    if request.method == "GET":
        rec = _blank_rec()
        # Default to the currency most saved receipts use, else USD.
        try:
            with connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT currency FROM receipts GROUP BY currency "
                    "ORDER BY count(*) DESC, currency LIMIT 1")
                row = cur.fetchone()
                if row and row.get("currency"):
                    rec["currency"] = row["currency"]
        except Exception:
            pass
        return _render_manual(rec)

    act = (request.form.get("action") or "save").strip()
    if act == "cancel":
        return redirect(url_for(".index"))

    typed = _manual_rec_from_form(request.form)
    try:
        fields = receipt_store.fields_from_form(request.form)
    except ValueError as e:
        return _render_manual(typed, msg=f"Not saved \u2014 {e}", msg_kind="err")

    try:
        image_name = _save_manual_image(request.files.get("image"))
    except (ValueError, OSError) as e:
        return _render_manual(typed, msg=f"Not saved \u2014 {e}", msg_kind="err")
    if image_name:
        fields["source_image"] = image_name

    def _drop_image():
        if image_name:
            _, saved = _dirs()
            try:
                os.remove(os.path.join(saved, image_name))
            except OSError:
                pass

    try:
        with connect() as conn, conn.cursor() as cur:
            new_id = receipt_store.insert_receipt(cur, fields)
            conn.commit()
            row = receipt_store.get_receipt(cur, new_id)
            _, _, _, pos, total = receipt_store.nav(cur, new_id)
    except pg_errors.UniqueViolation:
        _drop_image()
        return _render_manual(
            typed,
            msg="Not saved \u2014 a receipt with the same merchant, date, total "
                "and currency already exists.",
            msg_kind="err")
    except Exception as e:
        _drop_image()
        return _render_manual(typed, msg=f"Not saved \u2014 {e}", msg_kind="err")

    STATE["search_ids"] = []
    STATE["search_criteria"] = {}
    extra = f" Image saved as receipts_saved/{image_name}." if image_name else ""
    return render_screen(
        rec=row, receipt_id=new_id, mode="idle",
        msg=f"Added manually.{extra}",
        msg_kind="ok",
        pos=f"id {new_id} ({pos} of {total})")


@receipts_bp.get("/")
def index():
    """Open edit-default: blank form, ready for Import or Search."""
    STATE["search_ids"] = []
    STATE["search_criteria"] = {}
    if _job_is_running() or _step_is_reading():
        snap = _job_snapshot()
        if not snap.get("running"):
            snap = dict(snap, message="Processing\u2026")
            with _STEP_GATE:
                # Reload onto the result once this Back/Next read finishes.
                _STEP["await_reload"] = True
        path = STATE.get("path")
        draft = STATE.get("draft")
        full = _load_inbox_queue() if path else []
        try:
            pos = (full.index(path) + 1) if path and path in full else (snap.get("pos") or 1)
        except ValueError:
            pos = snap.get("pos") or 1
        total = len(full) or snap.get("total") or 0
        return render_screen(
            rec=draft, source_path=path, draft=draft,
            mode="import" if path else "idle",
            import_pos=pos, import_total=total, import_busy=True,
            msg=snap.get("message") or "Import in progress\u2026",
            msg_kind="ok",
            pos=f"import {pos} of {total}" if total else "")
    flash_msg, flash_kind = _pop_flash()
    # Keep an in-progress import path if still on disk.
    path = STATE.get("path")
    draft = STATE.get("draft")
    if path and os.path.exists(path) and draft is not None:
        full = _load_inbox_queue()
        try:
            pos = full.index(path) + 1
        except ValueError:
            pos = 1
        return render_screen(
            rec=draft, source_path=path, draft=draft, mode="import",
            import_pos=pos, import_total=len(full),
            msg=flash_msg, msg_kind=flash_kind,
            pos=f"import {pos} of {len(full)}")
    rid_raw = (request.args.get("id") or "").strip()
    if rid_raw.isdigit():
        with connect() as conn, conn.cursor() as cur:
            row = receipt_store.get_receipt(cur, int(rid_raw))
            if row:
                _, _, _, pos_n, total_n = receipt_store.nav(cur, row["id"])
                return render_screen(
                    rec=row, receipt_id=row["id"], mode="edit",
                    msg=flash_msg, msg_kind=flash_kind,
                    pos=f"{pos_n} of {total_n}" if total_n else "")
        return render_screen(mode="idle", msg=f"Receipt {rid_raw} not found.", msg_kind="warn")
    return render_screen(mode="idle", msg=flash_msg, msg_kind=flash_kind)


def _step_is_reading():
    with _STEP_GATE:
        return bool(_STEP["active"] and _STEP["kind"] == "step")


def _progress_snapshot():
    snap = _job_snapshot()
    with _STEP_GATE:
        reading = bool(_STEP["active"] and _STEP["kind"] == "step")
        blocked = _STEP["await_reload"]
        started = _STEP["started"]
        if blocked and not reading and not _STEP["active"]:
            _STEP["await_reload"] = False
    if reading:
        snap = dict(snap, running=True, done=False, error=None,
                    message="Processing\u2026")
        if started:
            snap["elapsed_s"] = round(time.time() - started, 1)
    elif blocked and not snap.get("running"):
        # The page was waiting on a Back/Next read (a blocked Import, or a
        # reload during it). That read is finished: reload onto its result.
        snap = dict(snap, running=False, done=True, error=None,
                    phase="done", message="Processing\u2026")
    return snap




@receipts_bp.get("/list")
def list_totals():
    """List Receipts and Totals screen: date range, category, and merchant filters."""
    mode = (request.args.get("mode") or "").strip().lower()
    if mode not in ("date", "category", "merchant"):
        mode = ""
    from_raw = (request.args.get("from") or "").strip()
    to_raw = (request.args.get("to") or "").strip()
    category = (request.args.get("category") or "").strip()
    merchant = (request.args.get("merchant") or "").strip()
    return_to = exit_nav.key_from_request()
    keep = exit_nav.keep(return_to)

    if not mode and (from_raw or to_raw or category or merchant):
        mode = "category" if category else ("merchant" if merchant else "date")

    form_vals = {
        "date": {"from": from_raw if mode == "date" else "", "to": to_raw if mode == "date" else ""},
        "category": {
            "category": category if mode == "category" else "",
            "from": from_raw if mode == "category" else "",
            "to": to_raw if mode == "category" else "",
        },
        "merchant": {
            "merchant": merchant if mode == "merchant" else "",
            "from": from_raw if mode == "merchant" else "",
            "to": to_raw if mode == "merchant" else "",
        },
    }

    rows = []
    total_lines = []
    missing_amt = 0
    ran = False
    msg = None
    msg_kind = "ok"
    heading = "Results"

    with connect() as conn, conn.cursor() as cur:
        categories = receipt_store.distinct_categories(cur)
        merchants = receipt_store.distinct_merchants(cur)
        if mode:
            try:
                d_from = receipt_store.parse_date(from_raw)
                d_to = receipt_store.parse_date(to_raw)
                if d_from:
                    form_vals[mode]["from"] = d_from.isoformat()
                if d_to:
                    form_vals[mode]["to"] = d_to.isoformat()
                if mode == "category" and not category:
                    msg, msg_kind = "Enter a category to search.", "warn"
                elif mode == "merchant" and not merchant:
                    msg, msg_kind = "Enter a merchant to search.", "warn"
                else:
                    raw_rows = receipt_store.list_receipts(
                        cur,
                        date_from=d_from,
                        date_to=d_to,
                        category=category if mode == "category" else None,
                        merchant=merchant if mode == "merchant" else None,
                    )
                    totals, missing_amt = receipt_store.totals_by_currency(raw_rows)
                    total_lines = [(c, f"{v:,.2f} {c}") for c, v in totals.items()]
                    orig_mod = __import__("originals")
                    for r in raw_rows:
                        td = r.get("transaction_date")
                        notes = " ".join((r.get("notes") or "").split())
                        if len(notes) > 80:
                            notes = notes[:77] + "…"
                        rid = r["id"]
                        rows.append({
                            "id": rid,
                            "date_str": td.isoformat() if hasattr(td, "isoformat") else (td or "—"),
                            "merchant_name": r.get("merchant_name") or "",
                            "category": r.get("category") or "",
                            "amount_str": receipt_store.format_amount(r.get("total_amount"), r.get("currency")),
                            "notes_short": notes,
                            "edit_url": url_for(".index", id=rid, **keep),
                            "orig_url": f"/original/receipt/{rid}" if orig_mod.available("receipt", rid) else "",
                        })
                    ran = True
                    span = ""
                    if d_from and d_to:
                        span = f" ({d_from.isoformat()} to {d_to.isoformat()})"
                    elif d_from:
                        span = f" (from {d_from.isoformat()})"
                    elif d_to:
                        span = f" (through {d_to.isoformat()})"
                    if mode == "category":
                        heading = f"Category: {category}{span}"
                    elif mode == "merchant":
                        heading = f"Merchant: {merchant}{span}"
                    else:
                        heading = f"All receipts{span}" if span else "All receipts"
            except ValueError as e:
                msg, msg_kind = str(e), "err"

    body = render_template_string(
        LIST_SCREEN,
        form_vals=form_vals,
        categories=categories,
        merchants=merchants,
        rows=rows,
        total_lines=total_lines,
        missing_amt=missing_amt,
        ran=ran,
        heading=heading,
        return_to=return_to,
        back_url=url_for(".index", **keep),
        exit_url=exit_nav.url(default="home", module="receipts"),
    )
    return page(body, pos="list & totals", msg=msg, msg_kind=msg_kind)


@receipts_bp.get("/progress")
def import_progress():
    """JSON status for the in-flight Import Receipts job."""
    return jsonify(_progress_snapshot())


@receipts_bp.post("/action")
def action():
    act = (request.form.get("action") or "").strip()
    mode = (request.form.get("mode") or "idle").strip()
    receipt_id = request.form.get("receipt_id") or ""
    try:
        receipt_id = int(receipt_id) if str(receipt_id).strip() else None
    except ValueError:
        receipt_id = None
    source_path = (request.form.get("source_path") or "").strip() or None
    draft = _decode_draft(request.form.get("draft"))

    if act == "exit":
        STATE["path"] = None
        STATE["draft"] = None
        STATE["queue"] = []
        STATE["search_ids"] = []
        STATE["search_criteria"] = {}
        return exit_nav.leave_redirect("home", module="receipts")

    if act == "add":
        return redirect(url_for(".add"))

    if act == "import":
        status = _start_import_job()
        snap = _job_snapshot()
        if status == "blocked":
            snap = dict(snap, running=True, done=False, error=None,
                        message="Processing\u2026")
        if _wants_json():
            return jsonify(snap)
        if status == "empty":
            return render_screen(
                mode="idle",
                msg="No receipts in receipts_in/.",
                msg_kind="warn")
        return render_screen(
            mode="import",
            import_pos=snap.get("pos") or 1,
            import_total=snap.get("total") or 0,
            import_busy=True,
            msg=snap.get("message") or "Import in progress\u2026",
            msg_kind="ok",
            pos=f"import {snap.get('pos') or 1} of {snap.get('total') or 0}")

    if act in ("next", "back"):
        if mode == "search" or STATE.get("search_ids"):
            return _step_search(act, request.form)
        if mode == "import" or STATE.get("path"):
            return _step_import(act)
        return _step_saved(act, receipt_id)

    if act == "search":
        return _do_search(request.form)

    if act == "delete":
        return _do_delete(receipt_id, source_path, mode, draft)

    if act in ("save", "save_exit"):
        return _do_save(request.form, draft, source_path, receipt_id,
                        exit_after=(act == "save_exit"))

    return render_screen(
        msg=f"Unknown action: {act}", msg_kind="err", mode=mode)


def _do_search(form):
    try:
        criteria = receipt_store.search_criteria_from_form(form)
    except ValueError as e:
        return render_screen(
            rec={k: form.get(k, "") for k, _ in FIELDS},
            receipt_id=form.get("receipt_id") or None,
            source_path=form.get("source_path") or "",
            draft=_decode_draft(form.get("draft")),
            mode=form.get("mode") or "idle",
            msg=str(e), msg_kind="err")
    if not criteria:
        return render_screen(
            rec={k: form.get(k, "") for k, _ in FIELDS},
            mode="idle",
            msg="Enter Merchant and/or Date and/or Total and/or Category to search.",
            msg_kind="warn")
    try:
        with connect() as conn, conn.cursor() as cur:
            ids = receipt_store.find_matching_ids(cur, criteria)
            if not ids:
                STATE["search_ids"] = []
                STATE["search_criteria"] = criteria
                return render_screen(
                    rec={k: form.get(k, "") for k, _ in FIELDS},
                    mode="search",
                    search_pos=0, search_total=0,
                    msg="No matching records.",
                    msg_kind="warn")
            row = receipt_store.get_receipt(cur, ids[0])
    except Exception as e:
        return render_screen(
            rec={k: form.get(k, "") for k, _ in FIELDS},
            mode="idle",
            msg=f"Search failed: {e}", msg_kind="err")
    STATE["search_ids"] = ids
    STATE["search_criteria"] = criteria
    STATE["path"] = None
    STATE["draft"] = None
    STATE["queue"] = []
    return render_screen(
        rec=row, receipt_id=row["id"], mode="search",
        search_pos=1, search_total=len(ids),
        msg=f"Match 1 of {len(ids)}.",
        msg_kind="ok",
        pos=f"match 1 of {len(ids)}")


def _search_next(form):
    ids = STATE.get("search_ids") or []
    if not ids:
        # Re-run from form if state was lost.
        return _do_search(form)
    try:
        cur_id = int(form.get("receipt_id") or 0) or None
    except ValueError:
        cur_id = None
    if cur_id in ids:
        idx = ids.index(cur_id)
        if idx >= len(ids) - 1:
            row = None
            with connect() as conn, conn.cursor() as cur:
                row = receipt_store.get_receipt(cur, cur_id)
            return render_screen(
                rec=row, receipt_id=cur_id, mode="search",
                search_pos=len(ids), search_total=len(ids),
                msg="No More Records",
                msg_kind="warn",
                pos=f"match {len(ids)} of {len(ids)}")
        nxt = ids[idx + 1]
        pos = idx + 2
    else:
        nxt = ids[0]
        pos = 1
    with connect() as conn, conn.cursor() as cur:
        row = receipt_store.get_receipt(cur, nxt)
    if row is None:
        return render_screen(mode="idle", msg="No More Records", msg_kind="warn")
    return render_screen(
        rec=row, receipt_id=row["id"], mode="search",
        search_pos=pos, search_total=len(ids),
        msg=f"Match {pos} of {len(ids)}.",
        msg_kind="ok",
        pos=f"match {pos} of {len(ids)}")


def _do_save(form, draft, source_path, receipt_id, exit_after=False):
    try:
        fields = receipt_store.fields_from_form(form)
    except ValueError as e:
        return render_screen(
            rec={k: form.get(k, "") for k, _ in FIELDS},
            receipt_id=receipt_id,
            source_path=source_path,
            draft=draft,
            mode=form.get("mode") or "idle",
            msg=f"Not saved — {e}",
            msg_kind="err")

    moved_name = None
    if source_path and os.path.exists(source_path):
        try:
            moved_name = _move_to_saved(source_path)
            fields["source_image"] = moved_name
        except OSError as e:
            return render_screen(
                rec=_rec_for_form(fields),
                receipt_id=receipt_id,
                source_path=source_path,
                draft=draft,
                mode=form.get("mode") or "import",
                msg=f"Not saved — could not move file: {e}",
                msg_kind="err")
    elif not fields.get("source_image"):
        fields["source_image"] = form.get("source_image") or None

    try:
        with connect() as conn, conn.cursor() as cur:
            if receipt_id:
                receipt_store.update_receipt(cur, receipt_id, fields)
                new_id = receipt_id
            else:
                new_id = receipt_store.insert_receipt(cur, fields)
            conn.commit()
            row = receipt_store.get_receipt(cur, new_id)
    except Exception as e:
        # If we already moved the file, try to put it back.
        if moved_name:
            _, saved = _dirs()
            in_dir, _ = _dirs()
            try:
                src = os.path.join(saved, moved_name)
                if os.path.exists(src):
                    shutil.move(src, os.path.join(in_dir, moved_name))
            except OSError:
                pass
        return render_screen(
            rec=_rec_for_form(fields),
            receipt_id=receipt_id,
            source_path=source_path,
            draft=draft,
            mode=form.get("mode") or "idle",
            msg=f"Not saved — {e}",
            msg_kind="err")

    final = dict(fields)
    final["id"] = new_id
    corr = record_correction(draft, final)
    nfix = len(corr.get("header_changes") or [])

    # Drop saved path from import queue; refresh against disk so Next can continue.
    if source_path:
        if STATE.get("path") == source_path:
            STATE["path"] = None
            STATE["draft"] = None
    remaining = _load_inbox_queue()
    STATE["queue"] = remaining

    if exit_after:
        STATE["search_ids"] = []
        STATE["search_criteria"] = {}
        return exit_nav.leave_redirect("home", module="receipts")

    mode = form.get("mode") or "idle"
    if mode == "search" and STATE.get("search_ids"):
        ids = STATE["search_ids"]
        pos = ids.index(new_id) + 1 if new_id in ids else 0
        return render_screen(
            rec=row, receipt_id=new_id, mode="search",
            search_pos=pos, search_total=len(ids),
            msg=f"Saved.{' Recorded corrections.' if nfix else ' Clean read logged.'}",
            msg_kind="ok",
            pos=f"match {pos} of {len(ids)}" if pos else "")

    # After an inbox Save, stay in import mode when more files remain so Next works.
    more = len(remaining)
    next_mode = "import" if more else "idle"
    extra = f" Moved to receipts_saved/{moved_name}." if moved_name else ""
    if more:
        extra += f" {more} still in receipts_in/ — Next loads the next one."
    return render_screen(
        rec=row, receipt_id=new_id, mode=next_mode,
        import_pos=0, import_total=more,
        msg=f"Saved.{' Recorded corrections.' if nfix else ' Clean read logged.'}{extra}",
        msg_kind="ok",
        pos=f"id {new_id}")


def _do_delete(receipt_id, source_path, mode, draft):
    if receipt_id:
        try:
            with connect() as conn, conn.cursor() as cur:
                ids = STATE.get("search_ids") or []
                nxt = None
                if receipt_id in ids:
                    i = ids.index(receipt_id)
                    nxt = ids[i + 1] if i + 1 < len(ids) else (
                        ids[i - 1] if i > 0 else None)
                    STATE["search_ids"] = [x for x in ids if x != receipt_id]
                receipt_store.delete_receipt(cur, receipt_id)
                conn.commit()
                if nxt and nxt in (STATE.get("search_ids") or []):
                    row = receipt_store.get_receipt(cur, nxt)
                    remaining = STATE["search_ids"]
                    pos = remaining.index(nxt) + 1
                    return render_screen(
                        rec=row, receipt_id=nxt, mode="search",
                        search_pos=pos, search_total=len(remaining),
                        msg="Record deleted.",
                        msg_kind="ok",
                        pos=f"match {pos} of {len(remaining)}")
        except Exception as e:
            return render_screen(
                receipt_id=receipt_id, mode=mode, draft=draft,
                source_path=source_path,
                msg=f"Not deleted — {e}", msg_kind="err")
        return render_screen(mode="idle", msg="Record deleted.", msg_kind="ok")

    # Draft-only delete: abandon the current import without moving the file.
    if source_path and STATE.get("path") == source_path:
        return _advance_import()
    STATE["path"] = None
    STATE["draft"] = None
    return render_screen(mode="idle", msg="Cleared.", msg_kind="ok")
