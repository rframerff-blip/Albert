#!/usr/bin/env python3
"""
document_extract.py -- the General Documents converter: an image or PDF in,
the full text of the document out.

Same stack as receipt_extract:
  1. Qwen vision (VISION_MODEL, default qwen3.6:35b via Ollama) transcribes each
     page image directly (vision_fallback does EXIF, downscale/upscale, JSON).
  2. If vision fails or returns nothing for a page, the light PaddleOCR
     fallback reads that page: receipt_extract.paddle_env_text, which runs
     pp_table.py --no-tables inside `systemd-run --user --scope -pMemoryMax=6G`.
     PP-StructureV3 tables are never used (they OOM).

PDFs are rendered to page images with poppler's pdftoppm (PyMuPDF if pdftoppm
is missing), at most MAX_PAGES pages. Accepted files: see EXTS.

Folder lifecycle (project-relative): documents_in/ -> (Save) -> documents_out/;
Delete moves the original to documents_deleted/ (saved files keep the doc-000N- name).
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

import receipt_extract
import vision_fallback

IN_DIR = "documents_in"
OUT_DIR = "documents_out"
DELETED_DIR = "documents_deleted"
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".pdf"}
MAX_PAGES = 12
PDF_DPI = 150

# report_progress(phase, detail): "prepare", "vision", "paddle", "done".
_progress_hook = None


def set_progress_hook(fn):
    global _progress_hook
    _progress_hook = fn


def report_progress(phase, detail=None):
    hook = _progress_hook
    if hook is None:
        return
    try:
        hook(phase, detail)
    except Exception:
        pass


VISION_PROMPT = """Transcribe ALL the text in this document image exactly as written, top to
bottom, left to right. Return ONLY a JSON object: {"text": "<the full transcription>"}.
RULES:
- Keep the original line breaks (use \\n inside the string) and paragraph breaks.
- Keep tables as rows of text, with cells separated by " | ".
- Copy numbers, dates, names and punctuation exactly. Do not correct or summarize.
- Do not describe the picture; if there is no readable text return {"text": ""}.
- Output JSON only, no prose."""


def list_inbox(in_dir=None):
    """Sorted paths of accepted files waiting in documents_in/."""
    d = os.path.abspath(in_dir or IN_DIR)
    if not os.path.isdir(d):
        return []
    out = []
    for name in sorted(os.listdir(d)):
        if name.startswith("."):
            continue
        path = os.path.join(d, name)
        if os.path.isfile(path) and os.path.splitext(name)[1].lower() in EXTS:
            out.append(path)
    return out


def unique_path(out_dir, name):
    return receipt_extract.unique_path(out_dir, name)


def render_pdf_pages(path, out_dir, max_pages=MAX_PAGES, dpi=PDF_DPI):
    """PDF -> list of PNG page paths in out_dir (pdftoppm; PyMuPDF as a fallback)."""
    exe = shutil.which("pdftoppm")
    if exe:
        prefix = os.path.join(out_dir, "page")
        proc = subprocess.run(
            [exe, "-png", "-r", str(dpi), "-f", "1", "-l", str(max_pages), path, prefix],
            capture_output=True, text=True, timeout=180)
        if proc.returncode != 0:
            raise RuntimeError(f"pdftoppm failed: {(proc.stderr or '').strip()[:200]}")
        pages = sorted(
            (os.path.join(out_dir, n) for n in os.listdir(out_dir) if n.startswith("page") and n.endswith(".png")),
            key=lambda p: int(re.findall(r"(\d+)\.png$", p)[0]))
    else:
        import fitz
        pages = []
        doc = fitz.open(path)
        for i in range(min(len(doc), max_pages)):
            dest = os.path.join(out_dir, f"page-{i + 1}.png")
            doc[i].get_pixmap(dpi=dpi).save(dest)
            pages.append(dest)
        doc.close()
    if not pages:
        raise RuntimeError("the PDF has no pages to read")
    return pages


def _vision_text(page_path, vision_model, url):
    raw = vision_fallback.read_image_json(page_path, VISION_PROMPT, vision_model, url)
    text = raw.get("text")
    if isinstance(text, list):
        text = "\n".join(str(t) for t in text)
    return (text or "").replace("\r\n", "\n").strip() if isinstance(text, str) else ""


def read_page(page_path, vision_model=None, url="http://localhost:11434",
              engine="auto", paddle_python=None, use_vision=True, label=""):
    """One page image -> (text, method). Vision first; capped PaddleOCR if that
    fails or comes back empty. Raises RuntimeError if neither produced text."""
    reason = None
    if use_vision:
        report_progress("vision", label)
        try:
            text = _vision_text(page_path, vision_model, url)
            if re.search(r"[A-Za-z0-9]", text):
                return text, "vision"
            reason = "vision returned no text"
        except (Exception, SystemExit) as e:           # noqa: BLE001 -- fall back to OCR
            reason = f"vision failed: {e}"
            print(f"note: document vision failed ({str(e)[:200]}); trying PaddleOCR fallback.",
                  file=sys.stderr)
    report_progress("paddle", label)
    try:
        text = receipt_extract.extract_text(page_path, engine=engine, paddle_python=paddle_python)
    except (Exception, SystemExit) as e:               # noqa: BLE001
        raise RuntimeError(f"{reason + '; ' if reason else ''}OCR fallback failed: {e}")
    text = (text or "").strip()
    if not re.search(r"[A-Za-z0-9]", text):
        raise RuntimeError(f"{reason + '; ' if reason else ''}OCR found no usable text")
    return text, "ocr"


def extract_document(path, vision_model=None, url="http://localhost:11434", engine="auto",
                     paddle_python=None, use_vision=True, use_stub=False):
    """One image/PDF -> {"extracted_text", "original_filename", "extraction_method", "pages"}.

    A multi-page PDF is read page by page and joined with a '--- Page N ---'
    line between pages. Raises RuntimeError when nothing at all could be read."""
    name = os.path.basename(path)
    if use_stub:
        return {"extracted_text": f"[stub text for {name}]", "original_filename": name,
                "extraction_method": "stub", "pages": 1}
    tmp = None
    try:
        report_progress("prepare")
        if path.lower().endswith(".pdf"):
            tmp = tempfile.mkdtemp(prefix="doc-pages-")
            pages = render_pdf_pages(path, tmp)
        else:
            pages = [path]
        parts, methods, errors = [], set(), []
        for i, page in enumerate(pages, 1):
            label = f"page {i} of {len(pages)}" if len(pages) > 1 else ""
            try:
                text, method = read_page(page, vision_model, url, engine, paddle_python,
                                         use_vision, label)
                parts.append(text)
                methods.add(method)
            except RuntimeError as e:
                errors.append(f"page {i}: {e}")
                parts.append("")
        if not any(parts):
            raise RuntimeError("; ".join(errors) or "no text found")
        if len(pages) > 1:
            text = "\n\n".join(f"--- Page {i} ---\n{t}" if t else f"--- Page {i} ---\n[unreadable]"
                               for i, t in enumerate(parts, 1))
        else:
            text = parts[0]
        out = {"extracted_text": text, "original_filename": name,
               "extraction_method": "+".join(sorted(methods)), "pages": len(pages)}
        if errors:
            out["warnings"] = errors
        return out
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def main():
    import argparse
    import json
    ap = argparse.ArgumentParser(description="Document converter: image/PDF -> text.")
    ap.add_argument("path")
    ap.add_argument("--vision-model", default=None)
    ap.add_argument("--no-vision", action="store_true")
    args = ap.parse_args()
    print(json.dumps(extract_document(args.path, args.vision_model,
                                      use_vision=not args.no_vision), indent=2))


if __name__ == "__main__":
    main()
