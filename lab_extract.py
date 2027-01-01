#!/usr/bin/env python3
"""
lab_extract.py
Intake organ for lab reports. One image/PDF in -> a structured draft
lab_reports JSON object out, with the source file renamed to a canonical
date-facility-panel name and linked back via source_image.

PIPELINE
    Flat-text path (default; single tests, simple layouts):
        PDF/image -> OCR (ocr_engine) -> line reconstruction -> LLM structurer
        (Ollama) -> {report JSON} -> rename -> draft JSON -> load_labs --dry-run

    Table path (--table; multi-analyte panels, grids, dual-unit columns):
        image -> PP-StructureV3 in paddle-env (pp_table.py) -> table HTML
        -> table_parse.py (deterministic, correctly-paired result rows; handles
           dual units, the dump-cell glitch, name canonicalization)
        + isolated header text blocks -> LLM (header fields only)
        -> fused {report JSON} -> rename -> draft JSON -> load_labs --dry-run

    Why split the work on the table path: PP-Structure solves the SPATIAL problem
    (reconstruct the grid) that flat text cannot; table_parse then reads the grid
    deterministically so the model never gets to mis-pair a value with the wrong
    range. The model is left only the sparse header fields, on text PP-Structure
    already separated from the table.

WHAT RUNS TODAY vs WHAT NEEDS OLLAMA
    OCR, line reconstruction, the file rename, the source_image linkage,
    JSON output, and the whole pipeline wiring run now. The STRUCTURER calls
    a local Ollama model -- written against its HTTP API but NOT run-tested
    here. Use --stub to exercise everything except the real model (it returns
    a deterministic canned report); that's how the rename + plumbing were
    validated. The structurer is also the brittle part: small models drift on
    strict JSON, so iterate the prompt, and the load_labs --dry-run gate is
    your net.

CANONICAL NAME
    <test_date>-<facility>-<panel><ext>   e.g. 2026-03-14-sample-clinic-lipids.pdf
    ISO date so files self-sort; slugified so spaces/slashes don't bite;
    -2, -3 suffix on collision. The new basename is written into the report's
    source_image, so load_labs links the row to the file.

DEPS
    pip install pymupdf      # PDF -> image rendering (real OCR engines only)
    ocr_engine.py in the same folder
    Ollama running for the real structurer (not needed with --stub)

USAGE
    python3 lab_extract.py report.jpg                         # auto: table path, falls to flat text
    python3 lab_extract.py report.jpg --dry-run               # show the plan, touch nothing
    python3 lab_extract.py report.jpg --stub --dry-run        # no paddle/Ollama: exercise plumbing
    python3 lab_extract.py panel.jpg --model qwen2.5 --paddle-python ~/paddle-env/bin/python

AUTO-ROUTING
    Every report tries the PP-Structure table path first. If the image has no grid,
    or paddle errors / OOM-kills / times out, it self-cancels to the flat-text path.
    No flag to choose -- single-test reports and multi-analyte panels both just work.
    Tune the table attempt with --paddle-max-side (downscale, default 2500) and
    --paddle-timeout (default 240s).

TWO ENVIRONMENTS
    The table path shells out to pp_table.py using --paddle-python (the 3.12
    paddle-env interpreter). paddle never imports into your 3.14 pipeline; they talk
    over a subprocess + JSON boundary."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

import albert_runtime
import ocr_engine
import table_parse
import vision_fallback

# Folder lifecycle, all relative to the current working directory (project-name agnostic):
#   Lab_Reports_In        -- drop originals here for the CLI / batch path (not web)
#   Lab_Reports_Out       -- the renamed report (image + JSON) lands here
#   Lab_Reports_Processed -- originals from Lab_Reports_In are moved here once processed
IN_DIR = "Lab_Reports_In"
OUT_DIR = "Lab_Reports_Out"
PROCESSED_DIR = "Lab_Reports_Processed"

# Retrieval photo store: a stable home for the renamed report images, kept relative to
# the current working directory. Retrieval programs resolve source_image from here.
# The CLI can point elsewhere with --photo-dir; the web workflow keeps this default.
PHOTO_DIR = "Medical_Reports_Photos"


def copy_to_photo_store(src_path, source_image, photo_dir=None):
    """Also place the renamed photo in the retrieval photo store, under its source_image
    name so the Postgres link resolves. Best-effort: never blocks the main write."""
    try:
        dest_dir = os.path.abspath(photo_dir or PHOTO_DIR)
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src_path, os.path.join(dest_dir, source_image))
        return os.path.join(dest_dir, source_image)
    except OSError:
        return None


# --------------------------------------------------------------------------- text
def _render_pdf_to_images(path):
    """Render each PDF page to a temp PNG; return paths. Needs pymupdf."""
    try:
        import fitz  # pymupdf
    except ImportError as e:
        raise SystemExit("PDF input needs pymupdf (pip install pymupdf). "
                         f"underlying: {e}")
    out = []
    doc = fitz.open(path)
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=200)
        tmp = os.path.join(tempfile.gettempdir(), f"_labpg_{os.getpid()}_{i}.png")
        pix.save(tmp)
        out.append(tmp)
    doc.close()
    return out


def _ocr_text(path, engine, lang, min_conf):
    """OCR one image -> reading-order text, dropping low-confidence words.
    The confidence filter removes OCR garbage (stray smudges, stamp blobs)
    before it can reach the structurer and get hallucinated into a result row."""
    words = ocr_engine.ocr(path, engine=engine, lang=lang)
    if min_conf > 0:
        words = [w for w in words if w.conf >= min_conf]
    return ocr_engine.plain_text(words)


def extract_pdf_text_layer(path):
    """Native PDF text, if any, in roughly visual order. Empty on image-only
    PDFs, missing files, or if pymupdf is not installed. Never rasterizes."""
    try:
        import fitz  # pymupdf
    except ImportError:
        return ""
    try:
        doc = fitz.open(path)
    except Exception:
        return ""
    try:
        parts = []
        for page in doc:
            parts.append(page.get_text(sort=True) or "")
        return "\n".join(parts).strip()
    finally:
        doc.close()


_MIN_PDF_WORDS = 20        # 3+ letter words; filters empty / junk OCR layers


def pdf_text_layer_usable(text):
    """True when a PDF text layer looks like real report text, not a blank
    or scanned page with a couple of leftover letters."""
    words = re.findall(r"[A-Za-z]{3,}", text or "")
    return len(words) >= _MIN_PDF_WORDS and _ocr_text_usable(text)


def extract_text(path, engine, lang, min_conf):
    """OCR an image or PDF into reading-order text via ocr_engine.

    Born-digital PDFs with a usable text layer skip rasterization: the native
    text is digit-exact and keeps dual-column lab grids intact."""
    # fake engine ignores the file, so skip rendering entirely (keeps --stub light)
    if engine == "fake":
        return _ocr_text(path, "fake", lang, min_conf)
    if path.lower().endswith(".pdf"):
        layer = extract_pdf_text_layer(path)
        if pdf_text_layer_usable(layer):
            return layer
        chunks = []
        for img in _render_pdf_to_images(path):
            chunks.append(_ocr_text(img, engine, lang, min_conf))
            try:
                os.remove(img)
            except OSError:
                pass
        return "\n".join(chunks)
    return _ocr_text(path, engine, lang, min_conf)


# --------------------------------------------------------------------------- structurer
SCHEMA_HINT = """You are extracting structured data from the OCR text of a SINGLE lab report.
Return ONLY a JSON object with these keys:
  facility            (string)  the lab/hospital name
  panel_category      (string)  e.g. "Clinical Immunology", "Lipids", "CBC"
  test_date           (string)  the sample collection / draw date, format YYYY-MM-DD
  report_date         (string or null)  the "Date Reported" field, YYYY-MM-DD
  sample_id           (string or null)  the sample/specimen/accession number, often labeled
                                        "Sample No.", "Specimen No.", "Accession No.", or "Lab No."
  ordering_physician  (string or null)
  narrative           (string or null)
  results             (array) of {test_name, value_text, unit, ref_range, flag}

RULES:
- Include a result ONLY if it has a real test name AND a numeric result value. Discard everything else.
- IGNORE page headers, footers, signatures, patient demographics, "ANALYZED BY", "VALIDATED BY",
  license numbers, "Electronically Signed", and any OCR fragment that is not an actual test result.
- ref_range is the reference / normal range for that test (e.g. "0.025 - 15.00"). It is NEVER a result value.
- If a result is printed in two unit systems (SI and conventional), emit BOTH as separate rows —
  one per unit — each with its OWN matching reference range. NEVER combine a value from one column
  with a range or unit from the other.
- flag is the report's OWN printed flag (e.g. "H", "L") or null. Never compute or judge it yourself.
- Use null for anything not present, unreadable, or only partially captured — never a placeholder
  such as "[Not Provided]", "N/A", or "Unknown". Do not invent, guess, or auto-correct values.
- Output JSON only, no prose."""


def _ollama_json(prompt, model, url):
    """POST a prompt to a local Ollama model, constrained to JSON, parse the reply.
    WRITTEN AGAINST THE OLLAMA API, NOT RUN-TESTED HERE."""
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",                 # ask Ollama to constrain output to JSON
        "options": {"temperature": 0},
    }).encode()
    req = urllib.request.Request(f"{url}/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.loads(resp.read())
    raw = payload.get("response", "")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise SystemExit("structurer returned non-JSON; iterate the prompt.\n"
                         f"--- raw ---\n{raw}\n--- error ---\n{e}")


def structure_with_ollama(text, model, url):
    """Structure OCR text into the full report schema via a local Ollama model
    (the flat-text path: model does both header AND results)."""
    return _ollama_json(f"{SCHEMA_HINT}\n\nLAB REPORT TEXT:\n{text}\n", model, url)


def structure_stub(text):
    """Deterministic canned report for testing rename + plumbing without Ollama."""
    return {
        "facility": "Sample Medical Clinic",
        "panel_category": "Lipids",
        "test_date": "2026-01-15",
        "report_date": "2026-01-16",
        "sample_id": "SAMPLE-001",
        "ordering_physician": "Dr. Jordan Sample",
        "narrative": None,
        "summary": "Sample lipid panel; LDL mildly elevated, HDL normal.",
        "results": [
            {"test_name": "LDL", "value_text": "105.0", "unit": "mg/dL", "ref_range": "<100", "flag": "H"},
            {"test_name": "HDL", "value_text": "52.0", "unit": "mg/dL", "ref_range": ">40", "flag": None},
        ],
    }


# --------------------------------------------------------------------------- vision fallback
# PaddleOCR (table path, then flat text) is ALWAYS tried first -- it stays digit-exact
# on small print. The vision model reads the image directly only when that path FAILS:
#   * paddle crashed / OOM-killed / timed out AND the in-process OCR fallback failed
#   * OCR text is empty or has fewer than 12 letters/digits
#   * the text structurer raised, returned non-JSON, or found no usable result row
# The report then carries extraction_method="vision" and a "note:" line on stderr
# (the lab screen shows it), because vision can misread a digit -- review before saving.
VISION_HINT = """You are extracting structured data from the IMAGE(S) of a SINGLE lab report.
Read the printed text carefully, digit by digit.
Return ONLY a JSON object with these keys:
  facility            (string)  the lab/hospital name
  panel_category      (string)  e.g. "Clinical Immunology", "Lipids", "CBC"
  test_date           (string)  the sample collection / draw date EXACTLY as printed
                                (e.g. "04/10/26"). Do NOT reformat it or swap day and month.
                                Only if the month is spelled out, write YYYY-MM-DD.
  report_date         (string or null)  the "Date Reported" field, same rule
  sample_id           (string or null)  the sample/specimen/accession number, often labeled
                                        "Sample No.", "Specimen No.", "Accession No.", or "Lab No."
  ordering_physician  (string or null)
  narrative           (string or null)
  results             (array) of {test_name, value_text, unit, ref_range, flag}

RULES:
- Include a result ONLY if it has a real test name AND a numeric result value. Discard everything else.
- IGNORE page headers, footers, signatures, patient demographics, "ANALYZED BY", "VALIDATED BY",
  license numbers, "Electronically Signed", and anything that is not an actual test result.
- ref_range is the reference / normal range for that test (e.g. "0.025 - 15.00"). It is NEVER a result value.
- If a result is printed in two unit systems (SI and conventional), emit BOTH as separate rows —
  one per unit — each with its OWN matching reference range. NEVER combine a value from one column
  with a range or unit from the other.
- flag is the report's OWN printed flag (e.g. "H", "L") or null. Never compute or judge it yourself.
- Use null for anything not present, unreadable, or only partially captured — never a placeholder
  such as "[Not Provided]", "N/A", or "Unknown". Do not invent, guess, or auto-correct values.
- Output JSON only, no prose."""

_PLACEHOLDERS = {"", "n/a", "na", "none", "null", "unknown", "[not provided]", "not provided"}
_MIN_OCR_ALNUM = 12        # fewer letters/digits than this = OCR found no usable text


def _ocr_text_usable(text):
    return len(re.findall(r"[A-Za-z0-9]", text or "")) >= _MIN_OCR_ALNUM


def _has_usable_results(report):
    """At least one result row with a test name and a value containing a digit."""
    for r in (report or {}).get("results") or []:
        if isinstance(r, dict) and (r.get("test_name") or "").strip() \
                and re.search(r"\d", str(r.get("value_text") or "")):
            return True
    return False


def _results_look_garbled(results):
    """True when many rows look like OCR/table-parse fragments, not real tests.

    Typical dual-column OCR wreckage: test names like "H", "Pl:", "g/"; values
    like "]|2" or "-6."; units that end in a dangling slash ("g/").
    """
    rows = [r for r in (results or []) if isinstance(r, dict)]
    if not rows:
        return False
    bad = 0
    for r in rows:
        name = " ".join(str(r.get("test_name") or "").split())
        val = " ".join(str(r.get("value_text") or "").split())
        unit = " ".join(str(r.get("unit") or "").split())
        letters = re.sub(r"[^A-Za-z]", "", name)
        name_bad = len(letters) < 3
        val_bad = bool(re.search(r"[\[\]\|]", val))
        unit_bad = bool(unit) and bool(re.search(r"/$", unit))
        if name_bad or val_bad or unit_bad:
            bad += 1
    return bad >= max(2, (len(rows) + 2) // 3)



# --------------------------------------------------------------------------- dual-column text
# Dual-column CBC/chem PDFs print S.I. Units | Conventional Units
# on one line, with wide gaps inside the [low - high] ranges. The LLM structurer
# and raster table path both chop those lines into fragments. This parser reads
# the native text (or similarly-shaped OCR text) deterministically.
_SECTION_HEADERS = {
    "test", "result", "results", "reference range", "reference",
    "s.i. units", "s.i.", "si units", "conventional units", "conventional",
    "complete blood count", "differential count", "hematology",
    "chemistry", "clinical chemistry", "immunoassay", "urinalysis",
    "department of laboratory",
}
_QUALITATIVE = re.compile(
    r"^(ADEQUATE|INADEQUATE|NORMAL|ABNORMAL|POSITIVE|NEGATIVE|TRACE)$", re.I)
_MEASURED = re.compile(
    r"^(?P<flag>[HL])?\s*(?P<value>-?\d+(?:\.\d+)?)\s+"
    r"(?P<unit>[A-Za-z%x][A-Za-z0-9^/%μµ]*)\s*"
    r"\[\s*(?P<low>-?\d+(?:\.\d+)?)\s*-\s*(?P<high>-?\d+(?:\.\d+)?)\s*\]\s*$",
    re.I)
_LABEL_PHYSICIAN = re.compile(r"Ordering Physician", re.I)
_LABEL_SAMPLE = re.compile(
    r"(?:Request No\.|Sample No\.|Specimen No\.|Accession No\.|Lab No\.)", re.I)


def looks_like_dual_column_text(text):
    """True when the text has an S.I. | Conventional two-column results grid."""
    low = (text or "").lower()
    has_si = "s.i." in low or "si units" in low
    return has_si and "conventional" in low and "|" in (text or "")


def _norm_space(s):
    return " ".join((s or "").split())


def _split_analyte_name(body):
    """'Hemoglobin H 175.0 g/L [135.0 - 170.0]' -> ('Hemoglobin', 'H 175.0 ...')."""
    tokens = _norm_space(body).split()
    name, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if re.fullmatch(r"[HL]", t) and re.match(r"-?\d", nxt or ""):
            break
        if re.match(r"^-?\d", t):
            break
        if _QUALITATIVE.match(t) and name:
            break
        if t.startswith("["):
            break
        name.append(t)
        i += 1
    if not name:
        return None, _norm_space(body)
    return " ".join(name), " ".join(tokens[i:])


def _parse_result_body(body):
    body = _norm_space(body)
    if not body:
        return None
    if _QUALITATIVE.match(body):
        return {"value_text": body.upper(), "unit": None, "ref_range": None, "flag": None}
    m = _MEASURED.match(body)
    if not m:
        return None
    return {
        "value_text": m.group("value"),
        "unit": m.group("unit"),
        "ref_range": f"{m.group('low')} - {m.group('high')}",
        "flag": m.group("flag") or None,
    }


def parse_dual_column_results(text):
    """S.I. | Conventional lines -> result dicts (SI row first, then conventional)."""
    if not looks_like_dual_column_text(text):
        return []
    rows = []
    for raw in (text or "").splitlines():
        line = _norm_space(raw)
        if not line:
            continue
        low = line.lower().rstrip(" |")
        if low in _SECTION_HEADERS or "reference range" in low or low.startswith("page "):
            continue
        if "|" in line:
            left, right = line.split("|", 1)
        else:
            left, right = line, ""
        left, right = left.strip(), right.strip()
        name, left_body = _split_analyte_name(left)
        if not name or name.strip().lower() in _SECTION_HEADERS:
            continue
        si = _parse_result_body(left_body)
        if si is None:
            continue
        rows.append({"test_name": name, **si})
        conv = _parse_result_body(right)
        if conv:
            rows.append({"test_name": name, **conv})
    return rows


def _value_after_label(text, label_re):
    m = label_re.search(text or "")
    if not m:
        return None
    rest = re.sub(r"^[\s:]+", "", (text or "")[m.end():])
    if not rest:
        return None
    line = rest.splitlines()[0]
    part = re.split(r"\s{2,}|\s+(?=[A-Z][A-Za-z./ ]{1,40}:)", line, maxsplit=1)[0]
    part = part.strip(" :")
    return part or None


def parse_header_from_text(text, date_fmt="mdy"):
    """Deterministic header fields from lab-report text (no model)."""
    dates = extract_dates(text, date_fmt)
    physician = _value_after_label(text, _LABEL_PHYSICIAN)
    sample = _value_after_label(text, _LABEL_SAMPLE)
    panel = None
    if re.search(r"COMPLETE BLOOD COUNT", text or "", re.I):
        panel = "CBC"
    elif re.search(r"HEMATOLOGY", text or "", re.I):
        panel = "Hematology"
    elif re.search(r"CLINICAL CHEMISTRY|\bCHEMISTRY\b", text or "", re.I):
        panel = "Clinical Chemistry"
    facility = None
    for line in (text or "").splitlines():
        s = _norm_space(line)
        low = s.lower()
        if any(frag in low for frag in _FACILITY_CANON):
            facility = canon_facility(s)
            break
        if (re.search(r"\b(?:medical\s+center|clinic|hospital|laboratory|diagnostics)\b", s, re.I)
                and not re.search(r"^department\s+of\s+laboratory", s, re.I)):
            facility = canon_facility(s)
            break
    return {
        "facility": facility,
        "panel_category": panel,
        "test_date": dates.get("test_date"),
        "report_date": dates.get("report_date"),
        "sample_id": sample,
        "ordering_physician": physician,
        "narrative": None,
        "results": [],
    }


def report_from_dual_column_text(text, date_fmt="mdy"):
    """Full report from dual-column lab text, or None if the layout doesn't match."""
    if not looks_like_dual_column_text(text):
        return None
    results = parse_dual_column_results(text)
    if not results or _results_look_garbled(results):
        return None
    report = parse_header_from_text(text, date_fmt)
    report["results"] = results
    _normalize_flat_report(report)
    report["extraction_method"] = "dual_column_text"
    return report


def _clean_str(v):
    if v is None:
        return None
    t = " ".join(str(v).split())
    return None if t.lower() in _PLACEHOLDERS else t


def _vision_date(v, fmt):
    """Date as the model printed it ('04/10/26') -> YYYY-MM-DD, parsed by OUR code
    (same MM/DD rules as the OCR path), or an already-ISO date; else None."""
    t = _clean_str(v)
    if not t:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t
    return _parse_lab_date(t, fmt)


def clean_vision_report(raw, date_fmt="mdy"):
    """Coerce the vision model's JSON into the exact structurer schema."""
    raw = raw or {}
    results = []
    for r in raw.get("results") or []:
        if not isinstance(r, dict):
            continue
        name, val = _clean_str(r.get("test_name")), _clean_str(r.get("value_text"))
        if not name or not val or not re.search(r"\d", val):
            continue
        results.append({"test_name": name, "value_text": val,
                        "unit": _clean_str(r.get("unit")),
                        "ref_range": _clean_str(r.get("ref_range")),
                        "flag": _clean_str(r.get("flag"))})
    return {
        "facility": _clean_str(raw.get("facility")),
        "panel_category": _clean_str(raw.get("panel_category")),
        "test_date": _vision_date(raw.get("test_date"), date_fmt),
        "report_date": _vision_date(raw.get("report_date"), date_fmt),
        "sample_id": _clean_str(raw.get("sample_id")),
        "ordering_physician": _clean_str(raw.get("ordering_physician")),
        "narrative": _clean_str(raw.get("narrative")),
        "results": results,
    }


def extract_report_vision(path, vision_model, url, date_fmt):
    """Read the lab report image(s) directly with the vision model -> report dict."""
    raw = vision_fallback.read_image_json(path, VISION_HINT, vision_model, url)
    return clean_vision_report(raw, date_fmt)


def _normalize_flat_report(report):
    """Facility / test-name / unit canon shared by the flat-text and vision paths."""
    report["facility"] = canon_facility(report.get("facility"))
    for r in report.get("results") or []:
        r["test_name"] = table_parse.canon_name(r.get("test_name") or "")
        r["unit"] = table_parse.norm_unit(r.get("unit"))


# --------------------------------------------------------------------------- table path
# PP-StructureV3 reconstructs the results GRID (the part flat text could never get
# right), so on this path the model never touches results -- table_parse does, from
# the HTML, deterministically. The model is left with only the sparse HEADER fields,
# read from the text blocks PP-Structure already separated from the table.
HEADER_HINT = """You are reading the HEADER text blocks of a SINGLE lab report
(facility / patient / signature area -- NOT the results table, and NOT the dates;
those are handled separately). Return ONLY a JSON object with these keys:
  facility            (string)        the lab/hospital name
  panel_category      (string)        e.g. "Clinical Chemistry", "Lipids", "CBC"
  sample_id           (string|null)   the SAMPLE / SPECIMEN / ACCESSION / LAB number.
                                       This is NOT the patient number (MRN). If you
                                       see both "Sample ID" and "Patient No",
                                       choose the sample/specimen one.
  ordering_physician  (string|null)   the attending/ordering physician (often by the
                                       patient name) -- NOT the pathologist or medtech
                                       who signed/validated the report.
  narrative           (string|null)

RULES:
- Use null for anything not present or unreadable -- never a placeholder like
  "N/A", "[Not Provided]", or "Unknown".
- Do not invent or guess. Do NOT output any results, test values, or dates here.
- Output JSON only, no prose."""


def structure_header_stub(text):
    """Canned header for testing the table path without Ollama."""
    return {
        "facility": "Sample Medical Clinic",
        "panel_category": "Chemistry",
        "test_date": "2026-01-15",
        "report_date": "2026-01-15",
        "sample_id": "SAMPLE-0001",
        "ordering_physician": "Dr. Jordan Sample, MD",
        "narrative": None,
    }


def structure_header(text, model, url):
    """Extract only the (non-date) header fields from the isolated text blocks via
    Ollama. WRITTEN AGAINST THE OLLAMA API, NOT RUN-TESTED HERE."""
    return _ollama_json(f"{HEADER_HINT}\n\nHEADER TEXT BLOCKS:\n{text}\n", model, url)


# --------------------------------------------------------------------------- dates (deterministic)
# A small model silently transposes MM/DD (it read 04/10/26 as 2026-10-04), which
# corrupts a trend DB quietly. Dates are deterministic given a known format, so the
# model never owns them on EITHER path -- we parse them straight off the OCR text.
_DATE_TOKEN = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")
# Specific label patterns, so 'Date Requested' is never mistaken for the draw/report
# date (it isn't the draw). Matching is position-based: take the first date AFTER the
# matched label. That works whether fields sit on their own lines (table OCR) or get
# mashed onto one line (flat OCR groups a whole row together, e.g.
# "...Date Requested :01/14/2026 Draw Date :01/15/2026 Date Reported :01/15/2026...").
_DRAW_LABEL = re.compile(r"draw\s*da[a-z]?e|date\s*drawn|drawn|collect(?:ed|ion)?", re.I)
_REPORT_LABEL = re.compile(r"report\s*date|date\s*report(?:ed)?|reported|released", re.I)


def _parse_lab_date(token, fmt="mdy"):
    """Parse one date out of a token, tolerating a time mashed onto it
    ('04/10/269:30AM' -> 2026-04-10, '04/10/20266:00AM' -> 2026-04-10).
    fmt is 'mdy' (default) or 'dmy'."""
    m = _DATE_TOKEN.search(token)
    if not m:
        return None
    a, b, y = m.group(1), m.group(2), m.group(3)
    # 4 digits is a real year only if plausible; otherwise it's yy + a mashed time
    if len(y) == 4 and 1900 <= int(y) <= 2099:
        year = int(y)
    else:
        year = 2000 + int(y[:2])
    p, q = int(a), int(b)
    month, day = (q, p) if fmt == "dmy" else (p, q)
    if month > 12 and day <= 12:          # obvious swap -> auto-correct
        month, day = day, month
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}"


def _first_date_after(text, label_re, fmt, window=40):
    """First date token within `window` chars after a label match (skips a label
    whose following text has no date, e.g. a 'Released By:' signature)."""
    for m in label_re.finditer(text):
        d = _parse_lab_date(text[m.end():m.end() + window], fmt)
        if d:
            return d
    return None


def extract_dates(lines, fmt="mdy"):
    """Draw date (-> test_date) and report date, each taken as the first date
    following its label. Accepts a list of OCR lines OR a single text blob, so the
    same function serves the table path (ocr_lines) and the flat path (OCR text)."""
    text = " ".join(lines) if isinstance(lines, (list, tuple)) else str(lines or "")
    return {"test_date": _first_date_after(text, _DRAW_LABEL, fmt),
            "report_date": _first_date_after(text, _REPORT_LABEL, fmt)}


# --------------------------------------------------------------------------- facility canon
# OCR mangles facility names ('SamplMedClinc'); distinctive fragments in
# canon_overrides.json map them back to a clean canonical name, which also fixes
# the canonical filename slug. Ships empty; users add their own facilities via
# review corrections or canon_overrides.json.
_FACILITY_CANON = {}


def _load_facility_overrides():
    """Merge learned facility fragments (canon_overrides.json, from
    review_corrections.py) on top of the seed map. Seed wins on conflict."""
    path = albert_runtime.data_root() / "canon_overrides.json"
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    for frag, clean in (data.get("facility") or {}).items():
        _FACILITY_CANON.setdefault(frag.lower(), clean)


_load_facility_overrides()


def canon_facility(name):
    low = (name or "").lower()
    for frag, canonical in _FACILITY_CANON.items():
        if frag in low:
            return canonical
    return name


# canned PP-Structure envelope so `--stub --table` exercises the whole assembly
_STUB_ENVELOPE = {
    "tables": ["""<html><body><table><tbody>
<tr><td>CONVENTIONALUNITS</td><td>REFERENCERANGE</td><td></td><td>S.I.UNITS</td><td>REPERENCE RANGE</td><td></td></tr>
<tr><td>FASTINGBLOOD SUGAR</td><td>90.0mg/dL 0.90mg/dL 4.50mg/dl 28.0U/L 52.0mg/dL 110.0mg/dL 170.0mg/dL 105.0mg/dL 5.40</td><td>90.0mg/dL</td><td>60-99</td><td>FASTINGBLOOD SUGAR</td><td>5.00mmol/L</td></tr>
<tr><td>CREATININE SERUM</td><td>0.90mg/dL</td><td>0.7-1.4</td><td>CREATININE SERUM</td><td>79.6umol/L</td><td>61.88-123.80</td></tr>
<tr><td>LDL</td><td>105.0mg/dL</td><td>&lt;130</td><td>LDL</td><td>2.72mmol/L</td><td>&lt;3.36</td></tr>
</tbody></table></body></html>"""],
    "text_blocks": ["SAMPLE MEDICAL CLINIC", "PERSON, SAMPLE",
                    "Sample No. 100000001", "Draw Date 01/15/26"],
    "ocr_lines": ["SAMPLE MEDICAL CLINIC", "CLINICAL CHEMISTRY",
                  "Date Requested 01/14/26", "Draw Date 01/15/26",
                  "Date Reported 01/15/26", "Patient No 100001"],
}


def extract_table_via_paddle(path, paddle_python, use_stub, timeout, max_side):
    """Shell out to pp_table.py in paddle-env -> {tables, text_blocks, ocr_lines}.
    On ANY failure (launch error, crash, OOM-kill, timeout, non-JSON) returns an
    EMPTY envelope carrying the reason rather than raising, so the caller falls back
    to flat text. SUBPROCESS BRANCH NOT RUN-TESTED HERE (no paddle)."""
    if use_stub:
        return dict(_STUB_ENVELOPE)
    empty = {"tables": [], "text_blocks": [], "ocr_lines": []}
    here = os.path.dirname(os.path.abspath(__file__))
    runner = os.path.join(here, "pp_table.py")
    cmd = [paddle_python, runner, path, "--max-side", str(max_side)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {**empty, "error": f"pp_table timed out after {timeout}s"}
    except Exception as e:
        return {**empty, "error": f"could not launch pp_table: {e}"}
    if proc.returncode != 0:
        # negative return code = killed by signal (e.g. -9 = OOM kill)
        why = "OOM-killed" if proc.returncode < 0 else f"exited {proc.returncode}"
        return {**empty, "error": f"pp_table {why}", "stderr": proc.stderr[-1200:]}
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {**empty, "error": "pp_table returned non-JSON",
                "stderr": (proc.stderr or proc.stdout)[-1200:]}


def build_report_via_table(path, paddle_python, model, url, use_stub, date_fmt,
                           timeout, max_side):
    """Try the PP-Structure table path. Returns (report, paddle_text):
      (report, None)        -- table parsed into result rows; use the report.
      (None,   paddle_text) -- no usable table, but PaddleOCR already produced the
                               full text; the caller runs the flat path on THIS text
                               (one OCR engine, cross-platform, no second pass).
      (None,   None)        -- paddle produced nothing at all (crash/empty); caller
                               falls to its last-resort OCR engine."""
    env = extract_table_via_paddle(path, paddle_python, use_stub, timeout, max_side)
    results = []
    for html in env.get("tables", []):
        results.extend(table_parse.parse_table_html(html))
    if not results:
        if env.get("error"):
            why = env["error"]
        elif env.get("tables"):
            why = "table found but no rows parsed (likely a single-test layout)"
        else:
            why = "no table detected in the image"
        print(f"note: table path unavailable ({why}); using flat-text path.",
              file=sys.stderr)
        if env.get("stderr"):
            tail = env["stderr"].rstrip().splitlines()
            if tail:
                print("  " + tail[-1], file=sys.stderr)
        # reuse the OCR text PaddleOCR already produced (portable; no Apple Vision)
        paddle_text = "\n".join(env.get("ocr_lines") or []) or None
        return None, paddle_text
    lines = env.get("ocr_lines", [])
    header_text = "\n".join(env.get("text_blocks", []) + lines)
    header = structure_header_stub(header_text) if use_stub \
        else structure_header(header_text, model, url)
    header["results"] = results
    # dates: deterministic only -- the model silently transposes MM/DD
    dates = extract_dates(lines, date_fmt)
    header["test_date"] = dates["test_date"]
    header["report_date"] = dates["report_date"]
    # facility: fold OCR-garble to canonical (also cleans the filename slug)
    header["facility"] = canon_facility(header.get("facility"))
    return header, None


# --------------------------------------------------------------------------- summary
def build_summary(report):
    """Deterministic, non-interpretive summary built from the extracted fields.
    It only restates what was pulled -- it cannot claim in/out of range -- so the
    structurer never gets to judge a health value. Used for embedding + search."""
    head = " — ".join(p for p in (report.get("panel_category"), report.get("facility")) if p)
    if report.get("test_date"):
        head = f"{head}, {report['test_date']}" if head else report["test_date"]
    parts = []
    for r in report.get("results") or []:
        seg = f"{r.get('test_name') or '?'} {r.get('value_text') or '?'} {r.get('unit') or ''}".strip()
        if r.get("ref_range"):
            seg += f" (ref {r['ref_range']})"
        if r.get("flag"):
            seg += f" [{r['flag']}]"
        parts.append(seg)
    body = "; ".join(parts)
    return f"{head}. {body}".strip() if head else body


# --------------------------------------------------------------------------- naming
def _slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower())
    return re.sub(r"-+", "-", s).strip("-")


def _norm_date(d):
    m = re.search(r"(\d{4})\D?(\d{2})\D?(\d{2})", str(d or ""))
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else "undated"


def canonical_name(report, ext):
    date = _norm_date(report.get("test_date"))
    fac = _slug(report.get("facility")) or "lab"
    panel = _slug(report.get("panel_category")) or "panel"
    return f"{date}-{fac}-{panel}{ext}"


def unique_path(out_dir, name):
    base, ext = os.path.splitext(name)
    cand = os.path.join(out_dir, name)
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(out_dir, f"{base}-{n}{ext}")
        n += 1
    return cand


# --------------------------------------------------------------------------- pipeline
def build_report(path, engine, lang, model, url, use_stub, min_conf, paddle_python,
                 date_fmt, paddle_timeout, paddle_max_side, vision_model=None,
                 use_vision=True):
    """PaddleOCR-first extraction -> report dict (vision model only if that fails).

    Born-digital PDFs with a usable text layer skip raster OCR: the native text
    is digit-exact and avoids PP-Structure chopping dual-column lab grids.
    """
    if str(path).lower().endswith(".pdf"):
        layer = extract_pdf_text_layer(path)
        if pdf_text_layer_usable(layer):
            dual = report_from_dual_column_text(layer, date_fmt)
            if dual is not None:
                print("note: using the PDF text layer (dual-column parser).", file=sys.stderr)
                return dual
            print("note: using the PDF text layer (skipping raster OCR).", file=sys.stderr)
            fail = None
            report = None
            try:
                if use_stub:
                    report = structure_stub(layer)
                else:
                    report = structure_with_ollama(layer, model, url)
                    d = extract_dates(layer.splitlines(), date_fmt)
                    report["test_date"], report["report_date"] = d["test_date"], d["report_date"]
            except (Exception, SystemExit) as e:
                fail = f"PDF text-layer structuring failed: {e}"
            else:
                if not use_stub and (
                    not _has_usable_results(report)
                    or _results_look_garbled(report.get("results") or [])
                ):
                    fail = "PDF text-layer structurer produced no usable result rows"
            if fail is None and report is not None:
                _normalize_flat_report(report)
                report["extraction_method"] = "pdf_text"
                return report
            print(f"note: {fail}; falling back to OCR.", file=sys.stderr)
    # Always try the table path first; it self-cancels to flat text when the image
    # has no grid or paddle can't handle it. One road in, auto-routed.
    try:
        report, paddle_text = build_report_via_table(path, paddle_python, model, url, use_stub,
                                                     date_fmt, paddle_timeout, paddle_max_side)
    except (Exception, SystemExit) as e:     # e.g. header structurer failed -> flat path
        print(f"note: table path failed ({str(e)[:200]}); using flat-text path.",
              file=sys.stderr)
        report, paddle_text = None, None
    if report is None:                       # no usable table -> flat-text path
        fail = None                          # why the PaddleOCR path failed, if it did
        text = ""
        try:
            if paddle_text is not None:
                text = paddle_text           # reuse PaddleOCR's text (portable, no 2nd OCR)
            else:
                # paddle produced nothing at all -> last-resort OCR engine. On macOS this
                # is Apple Vision; on Linux it's whichever cross-platform engine is set
                # (or a clean failure if none) -- the auto path never NEEDS Apple Vision.
                text = extract_text(path, engine, lang, min_conf)
        except (Exception, SystemExit) as e:
            fail = f"OCR failed: {e}"
        if fail is None and not use_stub and not _ocr_text_usable(text):
            fail = "OCR found no usable text"
        if fail is None:
            dual = report_from_dual_column_text(text, date_fmt)
            if dual is not None:
                print("note: parsed dual-column lab text (skipping structurer).", file=sys.stderr)
                return dual
            try:
                if use_stub:
                    report = structure_stub(text)
                else:
                    report = structure_with_ollama(text, model, url)
                    # dates: deterministic, never the model -- it transposes MM/DD
                    d = extract_dates(text.splitlines(), date_fmt)
                    report["test_date"], report["report_date"] = d["test_date"], d["report_date"]
            except (Exception, SystemExit) as e:
                report, fail = None, f"structuring failed: {e}"
            else:
                if not use_stub and not _has_usable_results(report):
                    fail = "text structurer found no result rows"
        if fail is not None and use_vision and not use_stub:
            vname = vision_model or vision_fallback.VISION_MODEL
            print(f"note: PaddleOCR path failed ({fail[:160]}); reading the image with "
                  f"the vision model {vname} instead - check every value.", file=sys.stderr)
            try:
                vrep = extract_report_vision(path, vision_model, url, date_fmt)
            except vision_fallback.VisionError as ve:
                print(f"note: vision fallback failed: {ve}", file=sys.stderr)
            else:
                if _has_usable_results(vrep) or report is None:
                    report = vrep
                    report["extraction_method"] = "vision"
                    report["vision_reason"] = fail[:200]
        if report is None:
            raise RuntimeError(f"could not read the report: {fail}")
        # bring the flat path up to the table path's consistency: clean facility for
        # the filename, canonical test names + units so trends don't fragment.
        _normalize_flat_report(report)
    return report


def run(path, engine, lang, model, url, use_stub, out_dir, dry_run, min_conf,
        paddle_python, date_fmt, paddle_timeout, paddle_max_side,
        processed_dir=None, photo_dir=None, vision_model=None, use_vision=True):
    report = build_report(path, engine, lang, model, url, use_stub, min_conf,
                          paddle_python, date_fmt, paddle_timeout, paddle_max_side,
                          vision_model=vision_model, use_vision=use_vision)
    # if no report/release date was found, fall back to the draw date (same place
    # for both paths). test_date is the one we trust; report_date trails it closely.
    if not report.get("report_date") and report.get("test_date"):
        report["report_date"] = report["test_date"]
    report["summary"] = build_summary(report)   # code-generated, non-interpretive; replaces any model summary

    ext = os.path.splitext(path)[1].lower() or ".pdf"
    os.makedirs(out_dir, exist_ok=True)
    dest = unique_path(out_dir, canonical_name(report, ext))
    report["source_image"] = os.path.basename(dest)     # the linkage load_labs stores

    if dry_run:
        print("DRY RUN -- nothing written")
        print(f"  would copy   : {path}")
        print(f"  renamed ->   : {dest}")
        print(f"  photo store  : {os.path.join(os.path.abspath(photo_dir or PHOTO_DIR), report['source_image'])}")
        if processed_dir:
            print(f"  archive ->   : {os.path.join(os.path.abspath(processed_dir), os.path.basename(path))}")
        print(f"  source_image : {report['source_image']}")
        print(json.dumps(report, indent=2))
        return

    shutil.copyfile(path, dest)                          # renamed COPY in out_dir
    photo = copy_to_photo_store(dest, report["source_image"], photo_dir)   # also -> photo store
    json_path = os.path.splitext(dest)[0] + ".json"
    with open(json_path, "w") as f:
        json.dump([report], f, indent=2)   # one-element array: matches load_labs' contract

    # archive the untouched original (keeps its own name) in Lab_Reports_Processed
    archived = None
    if processed_dir:
        os.makedirs(processed_dir, exist_ok=True)
        archived = unique_path(processed_dir, os.path.basename(path))
        os.replace(path, archived)                       # move original out of the In folder

    print(f"renamed  -> {dest}")
    if photo:
        print(f"photo    -> {photo}")
    print(f"draft    -> {json_path}")
    if archived:
        print(f"original -> {archived}")
    print(f"source_image set to: {report['source_image']}")
    print(f"review it, then: python3 load_labs.py --file {json_path} --dry-run")


def main():
    ap = argparse.ArgumentParser(description="Lab intake: OCR -> structure -> rename -> draft JSON.")
    ap.add_argument("path", nargs="?", default=None,
                    help=f"a single report; omit to process every file in --in-dir ({IN_DIR})")
    ap.add_argument("--engine", default=None, help="OCR engine (default: auto)")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--model", default="llama3.2", help="Ollama model for structuring")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--stub", action="store_true", help="canned structurer; no Ollama")
    ap.add_argument("--in-dir", default=IN_DIR, help="drop folder for batch input (cwd-relative)")
    ap.add_argument("--out-dir", default=OUT_DIR, help="renamed report + JSON land here (cwd-relative)")
    ap.add_argument("--processed-dir", default=PROCESSED_DIR,
                    help="originals are moved here after processing (cwd-relative)")
    ap.add_argument("--photo-dir", default=PHOTO_DIR,
                    help="retrieval photo store for the renamed images (any dir; cwd-relative)")
    ap.add_argument("--min-conf", type=float, default=0.6,
                    help="drop OCR words below this confidence before structuring (default 0.6)")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, touch nothing")
    ap.add_argument("--paddle-python", default=albert_runtime.paddle_python(),
                    help="python in the paddle-env that can import paddleocr")
    ap.add_argument("--paddle-timeout", type=int, default=70,
                    help="seconds to wait on the table path before falling back to flat text")
    ap.add_argument("--paddle-max-side", type=int, default=2500,
                    help="downscale longest image side to this before paddle (memory/speed)")
    ap.add_argument("--vision-model", default=None,
                    help="vision fallback model (default $VISION_MODEL or qwen3.6:35b)")
    ap.add_argument("--no-vision", action="store_true",
                    help="never fall back to the vision model")
    ap.add_argument("--date-format", choices=["mdy", "dmy"], default="mdy",
                    help="how to read NN/NN/NN dates on the report (default mdy)")
    args = ap.parse_args()

    engine = args.engine or ("fake" if args.stub else ocr_engine.default_engine())
    out_dir = os.path.abspath(args.out_dir)               # abspath = resolved against cwd
    processed_dir = os.path.abspath(args.processed_dir)

    # Build the work list: an explicit path, else every report in the In folder.
    if args.path:
        targets = [args.path]
    else:
        in_dir = os.path.abspath(args.in_dir)
        if not os.path.isdir(in_dir):
            print(f"No input given and {in_dir} does not exist.\n"
                  f"Create it and drop reports in, or pass a file path.", file=sys.stderr)
            return
        exts = {".jpg", ".jpeg", ".png", ".pdf", ".tiff", ".tif", ".webp", ".heic"}
        targets = sorted(os.path.join(in_dir, f) for f in os.listdir(in_dir)
                         if os.path.splitext(f)[1].lower() in exts)
        if not targets:
            print(f"Nothing to process in {in_dir}.", file=sys.stderr)
            return
        print(f"Batch: {len(targets)} report(s) from {in_dir}\n")

    for i, target in enumerate(targets, 1):
        if len(targets) > 1:
            print(f"--- [{i}/{len(targets)}] {os.path.basename(target)} ---")
        run(target, engine, args.lang, args.model, args.ollama_url,
            args.stub, out_dir, args.dry_run, args.min_conf,
            args.paddle_python, args.date_format, args.paddle_timeout, args.paddle_max_side,
            processed_dir=processed_dir, photo_dir=args.photo_dir,
            vision_model=args.vision_model, use_vision=not args.no_vision)


if __name__ == "__main__":
    main()
