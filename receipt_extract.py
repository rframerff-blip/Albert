#!/usr/bin/env python3
"""
receipt_extract.py
Intake organ for expense receipts. One image/PDF in -> structured draft JSON
with the minimum fields (merchant, date, total, currency) plus category/notes
hooks for the verify screen.

PIPELINE
    image/PDF -> OCR (ocr_engine) -> line reconstruction -> LLM structurer
    (Ollama) -> {receipt JSON}

Mirrors lab_extract's flat path (no table/grid path — receipts are free-form).
Use --stub to exercise plumbing without Ollama.

Folder lifecycle (cwd-relative):
    receipts_in/     -- drop originals here
    receipts_saved/  -- originals move here on Save (handled by the UI)

Merchant canon: receipt_canon_overrides.json (written by review of
receipt_corrections.jsonl) merges on top of a small seed map.
"""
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
import vision_fallback

# Optional UI hook: report_progress(phase, detail=None). Phases are
# "prepare" (rotate/resize), "vision" (Qwen), "paddle" (OCR fallback).
_progress_hook = None


def set_progress_hook(fn):
    """Register a callable(phase, detail=None) for live import status, or None."""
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


IN_DIR = "receipts_in"
SAVED_DIR = "receipts_saved"
OVERRIDES_PATH = "receipt_canon_overrides.json"

# Seed fragments -> clean merchant names. Extended by receipt_canon_overrides.json.
_MERCHANT_CANON = {
    "walmart": "Walmart",
    "wholefoods": "Whole Foods Market",
    "whole foods": "Whole Foods Market",
    "costco": "Costco",
    "target": "Target",
    "starbucks": "Starbucks",
    "mcdonalds": "McDonald's",
    "mcdonald's": "McDonald's",
}


SCHEMA_HINT = """You are extracting structured data from the OCR text of a SINGLE retail
or restaurant receipt. Return ONLY a JSON object with these keys:
  merchant_name      (string)         store / restaurant / vendor name
  transaction_date   (string|null)    purchase date as YYYY-MM-DD
  total_amount       (number|null)    final amount paid (grand total), no currency symbol
  currency           (string|null)    ISO 4217 code when clear (USD, PHP, EUR…); else null
  category           (string|null)    best-guess expense category if obvious
                                      (Meals, Groceries, Travel, Fuel, Supplies, Other);
                                      else null — do not invent
  line_items         (array)          purchased items, each either a string or an
                                      object {description, quantity, amount}; empty
                                      array if none are readable. Do not include
                                      subtotal, tax, or the grand-total line.
  notes              (string|null)    short free text only if useful (e.g. order #);
                                      else null

RULES:
- Prefer the FINAL / GRAND TOTAL / AMOUNT DUE over subtotal or tax lines.
- merchant_name is the business printed in the receipt header (top lines / logo),
  NEVER a purchased item, product, address, TIN or cashier line.
- Use null for anything missing or unreadable — never placeholders like "N/A".
- Do not invent merchants, dates, or amounts.
- Output JSON only, no prose."""


def _alnum_lower(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _load_merchant_overrides(path=None):
    """Merge receipt_canon_overrides.json merchant map into the seed (best-effort)."""
    p = path or OVERRIDES_PATH
    try:
        with open(p) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    merchants = data.get("merchant_name") or data.get("merchant") or {}
    if isinstance(merchants, dict):
        for raw, clean in merchants.items():
            if raw and clean:
                _MERCHANT_CANON[_alnum_lower(raw) or raw.lower()] = clean


def canon_merchant(name):
    """Normalize a merchant name via overrides / seed map; else strip whitespace."""
    _load_merchant_overrides()
    s = " ".join((name or "").split())
    if not s:
        return s
    key = _alnum_lower(s)
    if key in _MERCHANT_CANON:
        return _MERCHANT_CANON[key]
    low = s.lower()
    if low in _MERCHANT_CANON:
        return _MERCHANT_CANON[low]
    return s


DEFAULT_PADDLE_PYTHON = albert_runtime.paddle_python()


def paddle_env_text(path, paddle_python, timeout=240, max_side=2500):
    """PaddleOCR text for one image via pp_table.py in the separate paddle-env
    interpreter (paddle never imports into this one). Returns reading-order lines
    joined by newlines; raises RuntimeError on launch failure / crash / timeout /
    non-JSON / reported error. Raises nothing on empty text (caller judges that)."""
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pp_table.py")
    argv = [paddle_python, runner, path, "--max-side", str(max_side), "--no-tables"]
    # Run in a private memory scope when systemd-run is available, so a Paddle
    # OOM kills only this child. Hippocampus itself has OOMPolicy=stop, so a
    # 20+ GB StructureV3 run would otherwise take the whole UI down with it.
    mem = os.environ.get("PA_PADDLE_MEMORY_MAX", "6G")
    sysd = shutil.which("systemd-run") if sys.platform.startswith("linux") else None
    if sysd and mem and mem not in ("0", "none"):
        argv = [sysd, "--user", "--scope", "--quiet", "--collect",
                f"-pMemoryMax={mem}", "--"] + argv
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"PaddleOCR timed out after {timeout}s")
    except OSError as e:
        raise RuntimeError(f"could not launch PaddleOCR: {e}")
    if proc.returncode != 0:
        raise RuntimeError("PaddleOCR " + ("was OOM-killed" if proc.returncode < 0
                                           else f"exited {proc.returncode}"))
    try:
        env = json.loads(proc.stdout[proc.stdout.index("{"):])
    except ValueError:
        raise RuntimeError("PaddleOCR returned non-JSON")
    if env.get("error") and not env.get("ocr_lines"):
        raise RuntimeError(f"PaddleOCR error: {env['error']}")
    return "\n".join(env.get("ocr_lines") or [])


def extract_text(path, engine="auto", lang="en", min_conf=0.0, paddle_python=None,
                 allow_fake=False):
    """OCR plain text from a receipt image/PDF.

    engine "auto" / "paddle": PaddleOCR through the paddle-env interpreter
    (paddle_python, default ~/paddle-env/bin/python) when it exists; otherwise
    ocr_engine's in-process engines. "auto" never silently uses the 'fake' stub
    engine (canned text) unless allow_fake -- that raises instead, so the caller can
    fall back to the vision model."""
    if paddle_python is None:
        paddle_python = DEFAULT_PADDLE_PYTHON
    if engine in ("auto", "paddle") and paddle_python and os.path.exists(paddle_python):
        return paddle_env_text(path, paddle_python)
    if engine == "auto":
        engine = ocr_engine.default_engine()
        if engine == "fake" and not allow_fake:
            raise RuntimeError("no OCR engine is installed (PaddleOCR not found)")
    words = ocr_engine.ocr(path, engine=engine, lang=lang)
    if min_conf > 0:   # plain_text() takes no min_conf (that kwarg raised TypeError)
        words = [w for w in words if w.conf >= min_conf]
    return ocr_engine.plain_text(words)


def _ollama_json(prompt, model, url):
    body = json.dumps({
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0},
    }).encode()
    req = urllib.request.Request(
        f"{url}/api/generate", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = json.loads(resp.read())
    raw = payload.get("response", "")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise SystemExit(
            "receipt structurer returned non-JSON; iterate the prompt.\n"
            f"--- raw ---\n{raw}\n--- error ---\n{e}")


def structure_with_ollama(text, model, url):
    return _ollama_json(f"{SCHEMA_HINT}\n\nRECEIPT TEXT:\n{text}\n", model, url)


def structure_stub(text):
    """Deterministic canned receipt for plumbing tests without Ollama."""
    return {
        "merchant_name": "Whole Foods Market",
        "transaction_date": "2026-05-14",
        "total_amount": 42.17,
        "currency": "USD",
        "category": "Groceries",
        "notes": None,
    }


def _norm_date(value):
    """Pull YYYY-MM-DD out of a model/OCR date string, or None."""
    if value is None:
        return None
    m = re.search(r"(\d{4})\D?(\d{2})\D?(\d{2})", str(value))
    if not m:
        return None
    y, mo, d = map(int, m.groups())
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def _norm_amount(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    s = str(value).strip().replace(",", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return round(float(m.group(0)), 2)
    except ValueError:
        return None


def _norm_currency(value):
    s = (value or "").strip().upper()
    if not s:
        return None
    if len(s) == 3 and s.isalpha():
        return s
    symbols = {"$": "USD", "₱": "PHP", "€": "EUR", "£": "GBP"}
    return symbols.get(s[0]) if s[0] in symbols else None


def _norm_line_items(raw):
    """Turn a model's line_items/items list into short 'desc xqty amount' strings."""
    items = (raw or {}).get("line_items")
    if items is None:
        items = (raw or {}).get("items") or []
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if isinstance(it, str) and it.strip():
            out.append(" ".join(it.split()))
            continue
        if not isinstance(it, dict):
            continue
        desc = " ".join(str(
            it.get("description") or it.get("name") or it.get("item") or "").split())
        qty = it.get("quantity", it.get("qty"))
        amt = it.get("amount", it.get("price", it.get("total")))
        if amt in ("", None):
            amt_s = ""
        else:
            try:
                amt_s = f"{float(amt):.2f}"
            except (TypeError, ValueError):
                amt_s = str(amt).strip()
        parts = []
        if desc:
            parts.append(desc)
        if qty not in (None, "", 1, "1", 1.0, "1.0"):
            parts.append(f"x{qty}")
        if amt_s:
            parts.append(amt_s)
        if parts:
            out.append(" ".join(parts))
    return out


def _notes_with_items(notes, line_items):
    """Keep any free-text notes and append a readable item list for the verify form."""
    notes = (notes or "").strip() or None
    if not line_items:
        return notes
    block = "Items:\n" + "\n".join(f"- {x}" for x in line_items)
    return f"{notes}\n\n{block}" if notes else block


def normalize_draft(raw):
    """Coerce structurer / vision output into the verify-screen field set.

    line_items is kept on the draft and also folded into notes so Save writes
    them through the existing notes column (no schema change).
    """
    raw = raw or {}
    currency = _norm_currency(raw.get("currency")) or "USD"
    line_items = _norm_line_items(raw)
    notes = raw.get("notes")
    if notes is not None:
        notes = str(notes).strip() or None
    return {
        "merchant_name": canon_merchant(raw.get("merchant_name") or ""),
        "transaction_date": _norm_date(raw.get("transaction_date")),
        "total_amount": _norm_amount(raw.get("total_amount")),
        "currency": currency,
        "category": (" ".join(str(raw.get("category") or "").split()) or None),
        "notes": _notes_with_items(notes, line_items),
        "line_items": line_items,
    }


VISION_HINT = """You are reading a photo of a SINGLE retail or restaurant receipt.
The photo may be rotated; mentally upright it if needed. Return ONLY a JSON
object with these keys:
  merchant_name      (string)         store / restaurant / vendor name
  transaction_date   (string|null)    purchase date as YYYY-MM-DD
  total_amount       (number|null)    final amount paid (grand total), no currency symbol
  currency           (string|null)    ISO 4217 code when clear (USD, PHP, EUR…); else null
  category           (string|null)    best-guess expense category if obvious
                                      (Meals, Groceries, Travel, Fuel, Supplies, Other);
                                      else null — do not invent
  line_items         (array)          purchased items, each either a string or an object
                                      {description, quantity, amount}; empty array if none
                                      are readable. Do not include subtotal, tax, or
                                      the grand-total line.
  notes              (string|null)    short free text only if useful (e.g. order #);
                                      else null

RULES:
- Prefer the FINAL / GRAND TOTAL / AMOUNT DUE over subtotal or tax lines.
- merchant_name is the business printed in the receipt header (top lines / logo),
  NEVER a purchased item, product, address, TIN or cashier line.
- transaction_date must use the year printed on the receipt (e.g. 12/04/2026 is
  2026-12-04). Do not substitute a different year.
- currency: ₱ or a Philippine receipt is PHP, not USD.
- line_items are the purchased products (name, quantity, line amount). Never
  treat column headers (UOM, QTY, SRV, VAT, TIN) or tax / change / tender /
  cash lines as items.
- Use null for anything missing or unreadable — never placeholders like "N/A".
- Do not invent merchants, dates, amounts, or line items.
- Output JSON only, no prose."""

_MIN_OCR_ALNUM = 12      # fewer letters/digits than this = OCR found no usable text


def _ocr_text_usable(text):
    """True when OCR text has enough real characters to be worth structuring."""
    return len(re.findall(r"[A-Za-z0-9]", text or "")) >= _MIN_OCR_ALNUM


def _core_missing(draft):
    """A receipt with neither a merchant nor a total is not usable."""
    return not (draft.get("merchant_name") or "").strip() and draft.get("total_amount") is None


def _prepare_receipt_image(path):
    """EXIF-transpose and, if the photo is landscape, rotate to portrait.

    Till receipts are taller than they are wide; a phone photo that landed
    sideways (EXIF orientation 1, width > height) is rotated 90° CCW before
    the vision model sees it. Returns (path_to_use, temp_to_shred_or_None).
    vision_fallback also downscales and EXIF-transposes; a pre-rotated JPEG
    has no remaining orientation tag, so that second pass is a no-op."""
    try:
        from PIL import Image, ImageOps
    except Exception:
        return path, None
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            w, h = im.size
            if w <= h:
                return path, None
            im = im.rotate(90, expand=True)
            fd, tmp = tempfile.mkstemp(prefix="receipt-vis-", suffix=".jpg")
            os.close(fd)
            im.save(tmp, format="JPEG", quality=92)
            return tmp, tmp
    except Exception:
        return path, None


def extract_receipt_vision(path, vision_model=None, url="http://localhost:11434"):
    """Read the receipt image directly with the vision model -> normalized draft."""
    report_progress("prepare")
    use_path, tmp = _prepare_receipt_image(path)
    try:
        report_progress("vision")
        raw = vision_fallback.read_image_json(use_path, VISION_HINT, vision_model, url)
        return normalize_draft(raw)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def extract_receipt(path, engine="auto", lang="en", model="qwen2.5",
                    url="http://localhost:11434", use_stub=False, min_conf=0.0,
                    vision_model=None, use_vision=True, paddle_python=None):
    """Read one receipt file -> normalized draft dict.

    The primary path is the local Qwen vision model (VISION_MODEL, default
    qwen3.6:35b via Ollama): it reads the photo directly (after EXIF / 90°
    uprighting and downscale in vision_fallback). PaddleOCR + the text
    structurer is a fallback only, when any of these happen:
      * use_vision is false
      * the vision model raises or is unreachable
      * the vision draft has neither a merchant name nor a total
    The draft carries extraction_method ("vision" or "ocr"); an OCR fallback
    draft also carries ocr_reason. Stub mode never uses vision."""
    text, draft, reason, first_exc = "", None, None, None

    if use_vision and not use_stub:
        try:
            vdraft = extract_receipt_vision(path, vision_model, url)
            # Accept vision only when it found both a merchant and a total;
            # a header-only or total-less read should give Paddle a chance.
            if (vdraft.get("merchant_name") or "").strip() and vdraft.get("total_amount") is not None:
                vdraft["extraction_method"] = "vision"
                vdraft["source_image"] = os.path.basename(path)
                return vdraft
            reason = "vision result was missing a merchant or a total"
            draft = vdraft
        except vision_fallback.VisionError as ve:
            reason, first_exc = f"vision failed: {ve}", ve
            print(f"note: receipt vision failed ({str(ve)[:200]}); "
                  f"trying PaddleOCR fallback.", file=sys.stderr)
        except (Exception, SystemExit) as e:
            reason, first_exc = f"vision failed: {e}", e
            print(f"note: receipt vision failed ({str(e)[:200]}); "
                  f"trying PaddleOCR fallback.", file=sys.stderr)

    if not use_stub:
        report_progress("paddle")
    try:
        text = extract_text(path, engine=engine, lang=lang, min_conf=min_conf,
                            paddle_python=paddle_python, allow_fake=use_stub)
        if not use_stub and not _ocr_text_usable(text):
            ocr_reason = "OCR found no usable text"
            if draft is not None:
                pass  # keep the weak vision draft
            elif reason:
                raise RuntimeError(f"{reason}; OCR fallback also failed: {ocr_reason}")
            else:
                reason = ocr_reason
        else:
            raw = structure_stub(text) if use_stub else structure_with_ollama(text, model, url)
            odraft = normalize_draft(raw)
            if not use_stub and _core_missing(odraft) and draft is not None:
                # prefer the (also weak) vision draft already in `draft`
                pass
            elif not use_stub and _core_missing(odraft):
                reason = "OCR result had no merchant and no total"
                draft = odraft
            else:
                odraft["extraction_method"] = "ocr"
                odraft["source_image"] = os.path.basename(path)
                odraft["_ocr_text"] = text
                if reason:
                    odraft["ocr_reason"] = str(reason)[:200]
                return odraft
    except (Exception, SystemExit) as e:
        if draft is not None:
            pass  # keep the weak vision draft
        else:
            msg = str(e)
            if "OCR fallback also failed" in msg:
                raise
            print(f"note: receipt OCR fallback failed: {e}", file=sys.stderr)
            raise RuntimeError(
                f"{reason}; OCR fallback also failed: {e}" if reason else f"OCR failed: {e}"
            ) from (first_exc or e)

    if draft is None:
        raise RuntimeError(str(reason)) from first_exc
    draft["extraction_method"] = draft.get("extraction_method") or "vision"
    draft["source_image"] = os.path.basename(path)
    if reason:
        draft["vision_reason"] = str(reason)[:200]
    draft["_ocr_text"] = text
    return draft


def list_inbox(in_dir=None):
    """Sorted image/PDF paths waiting in receipts_in/."""
    d = os.path.abspath(in_dir or IN_DIR)
    if not os.path.isdir(d):
        return []
    exts = {".jpg", ".jpeg", ".png", ".pdf", ".tiff", ".tif", ".webp", ".heic"}
    out = []
    for name in sorted(os.listdir(d)):
        if name.startswith("."):
            continue
        path = os.path.join(d, name)
        if os.path.isfile(path) and os.path.splitext(name)[1].lower() in exts:
            out.append(path)
    return out


def unique_path(out_dir, name):
    base, ext = os.path.splitext(name)
    cand = os.path.join(out_dir, name)
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(out_dir, f"{base}-{n}{ext}")
        n += 1
    return cand


def main():
    ap = argparse.ArgumentParser(description="Receipt intake: OCR -> structure -> draft JSON.")
    ap.add_argument("path", nargs="?", default=None, help="a single receipt image/PDF")
    ap.add_argument("--in-dir", default=IN_DIR)
    ap.add_argument("--engine", default="auto")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--model", default="qwen2.5")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--vision-model", default=None,
                    help="vision fallback model (default $VISION_MODEL or qwen3.6:35b)")
    ap.add_argument("--no-vision", action="store_true",
                    help="never fall back to the vision model")
    ap.add_argument("--paddle-python", default=None,
                    help="paddle-env interpreter (defaults to ALBERT_PADDLE_PYTHON or ~/paddle-env)")
    ap.add_argument("--stub", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    targets = [args.path] if args.path else list_inbox(args.in_dir)
    if not targets:
        raise SystemExit(f"no receipts found (tried {args.in_dir})")
    for path in targets:
        draft = extract_receipt(
            path, engine=args.engine, lang=args.lang, model=args.model,
            url=args.ollama_url, use_stub=args.stub,
            vision_model=args.vision_model, use_vision=not args.no_vision,
            paddle_python=args.paddle_python)
        print(json.dumps(draft, indent=2))


if __name__ == "__main__":
    main()
