#!/usr/bin/env python3
"""
ocr_engine.py
A pluggable OCR layer for the Hippocampus intake organ. One uniform interface,
several swappable backends chosen at runtime by a flag:

    apple    -> Apple Vision via ocrmac    (macOS only; best on phone photos)
    paddle   -> PaddleOCR                   (cross-platform; strong on tables)
    doctr    -> docTR (Mindee)              (cross-platform; deep-learning)
    easyocr  -> EasyOCR                     (cross-platform; multilingual)
    fake     -> built-in stub               (no deps; for testing the plumbing)

WHY
    OCR is the one piece that can't share an API across platforms: Apple Vision
    is macOS-only, while the always-on Linux box needs a cross-platform engine.
    Putting every engine behind ONE normalized interface means the rest of the
    intake pipeline (row reconstruction -> LLM structuring -> JSON) consumes a
    single shape no matter which engine ran. So Mac->Linux is a flag change, and
    you can benchmark engines on your own receipts/labs with --compare.

NORMALIZED OUTPUT
    Every backend returns list[Word]; each Word has text, confidence (0..1), and
    an axis-aligned box in PIXELS, top-left origin: (x0, y0, x1, y1). Each adapter
    converts its engine's native format (normalized vs pixel, bottom-left vs
    top-left, 4-point polygon vs rect) into that one frame.

INSTALL (only what you'll use)
    pip install ocrmac          # apple   (macOS)
    pip install paddleocr       # paddle  (also pulls paddlepaddle)
    pip install python-doctr    # doctr
    pip install easyocr         # easyocr
    pip install pillow          # used by the apple + doctr coordinate conversion

USAGE
    python3 ocr_engine.py --list-engines
    python3 ocr_engine.py --engine apple   receipt.jpg
    python3 ocr_engine.py --engine paddle  --detail receipt.jpg
    python3 ocr_engine.py --compare        receipt.jpg      # every installed engine
    # as a library:
    from ocr_engine import ocr, plain_text, group_lines
    words = ocr("receipt.jpg", engine="paddle")
"""

import argparse
import importlib.util
import sys
from dataclasses import dataclass


@dataclass
class Word:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2.0

    @property
    def h(self):
        return self.y1 - self.y0


def _img_size(path):
    """(width, height) in pixels -- needed to de-normalize apple/doctr coords."""
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def _aabb(points):
    """4 corner points -> axis-aligned (x0, y0, x1, y1)."""
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


# --------------------------------------------------------------------------- apple
def _engine_apple(path, lang):
    # Apple Vision via ocrmac. bbox is normalized 0..1 with a BOTTOM-LEFT origin,
    # given as [x, y, w, h]. Flip to top-left pixels.
    from ocrmac import ocrmac
    W, H = _img_size(path)
    raw = ocrmac.OCR(path, recognition_level="accurate",
                     language_preference=[_apple_lang(lang)]).recognize()
    words = []
    for text, conf, (x, y, w, h) in raw:
        words.append(Word(text, float(conf),
                          x * W, (1.0 - (y + h)) * H, (x + w) * W, (1.0 - y) * H))
    return words


def _apple_lang(lang):
    return {"en": "en-US"}.get(lang, lang)


# --------------------------------------------------------------------------- paddle
def _engine_paddle(path, lang):
    # PaddleOCR returns [[box4pts(px, top-left), (text, conf)], ...].
    # NOTE: PaddleOCR's API drifts between versions; this targets the 2.6/2.7 line.
    from paddleocr import PaddleOCR
    engine = PaddleOCR(lang=lang, show_log=False)
    result = engine.ocr(path, cls=False)
    rows = result[0] if (result and isinstance(result[0], list)) else result
    words = []
    for box, (text, conf) in rows or []:
        x0, y0, x1, y1 = _aabb(box)
        words.append(Word(text, float(conf), x0, y0, x1, y1))
    return words


# --------------------------------------------------------------------------- easyocr
def _engine_easyocr(path, lang):
    # EasyOCR returns [(box4pts(px, top-left), text, conf), ...].
    import easyocr
    reader = easyocr.Reader([lang], verbose=False)
    words = []
    for box, text, conf in reader.readtext(path):
        x0, y0, x1, y1 = _aabb(box)
        words.append(Word(text, float(conf), x0, y0, x1, y1))
    return words


# --------------------------------------------------------------------------- doctr
def _engine_doctr(path, lang):
    # docTR (Mindee). word.geometry is RELATIVE 0..1, top-left -> de-normalize.
    from doctr.io import DocumentFile
    from doctr.models import ocr_predictor
    W, H = _img_size(path)
    model = ocr_predictor(pretrained=True)
    res = model(DocumentFile.from_images(path))
    words = []
    for page in res.pages:
        for block in page.blocks:
            for line in block.lines:
                for w in line.words:
                    (xmin, ymin), (xmax, ymax) = w.geometry
                    words.append(Word(w.value, float(w.confidence),
                                      xmin * W, ymin * H, xmax * W, ymax * H))
    return words


# --------------------------------------------------------------------------- fake
def _engine_fake(path, lang):
    # No dependencies. Deterministic output for testing the plumbing end-to-end.
    return [
        Word("Sample",   0.99,  40, 50, 140, 70),
        Word("Clinic",   0.98, 150, 50, 250, 70),
        Word("LDL",      0.97,  40, 100,  90, 120),
        Word("105.0",    0.93, 200, 100, 280, 120),
        Word("HDL",      0.96,  40, 140,  90, 160),
        Word("52.0",     0.91, 200, 140, 270, 160),
    ]


ENGINES = {
    "apple":   _engine_apple,
    "paddle":  _engine_paddle,
    "doctr":   _engine_doctr,
    "easyocr": _engine_easyocr,
    "fake":    _engine_fake,
}

# import-name per engine, for the availability probe (find_spec avoids a heavy import)
_MODULE = {"apple": "ocrmac", "paddle": "paddleocr", "doctr": "doctr", "easyocr": "easyocr"}


def available_engines():
    """Which engines are installed on THIS machine (apple also requires macOS)."""
    out = {}
    for name in ENGINES:
        if name == "fake":
            out[name] = True
            continue
        present = importlib.util.find_spec(_MODULE[name]) is not None
        if name == "apple":
            present = present and sys.platform == "darwin"
        out[name] = present
    return out


def default_engine():
    avail = available_engines()
    for name in ("apple", "paddle", "doctr", "easyocr"):
        if avail.get(name):
            return name
    return "fake"


# --------------------------------------------------------------------------- public API
def ocr(path, engine=None, lang="en"):
    """Run OCR with the chosen engine; return list[Word] in the normalized frame."""
    engine = engine or default_engine()
    if engine not in ENGINES:
        raise ValueError(f"unknown engine '{engine}'. choose from {list(ENGINES)}")
    try:
        return ENGINES[engine](path, lang)
    except ImportError as e:
        hint = _MODULE.get(engine, engine)
        raise SystemExit(f"engine '{engine}' is not installed (pip install {hint}). "
                         f"underlying error: {e}")


def group_lines(words, tol_frac=0.6):
    """Cluster words into reading-order lines from the normalized boxes (engine-
    agnostic): group by vertical center, then sort each line left-to-right."""
    if not words:
        return []
    heights = sorted(w.h for w in words if w.h > 0)
    tol = (heights[len(heights) // 2] if heights else 10) * tol_frac
    lines = []
    for w in sorted(words, key=lambda w: w.cy):
        if lines and abs(w.cy - lines[-1][0]) <= tol:
            lines[-1][1].append(w)
        else:
            lines.append([w.cy, [w]])
    return [sorted(ws, key=lambda w: w.x0) for _, ws in lines]


def plain_text(words):
    """Reading-order plain-text rendering of the words."""
    return "\n".join(" ".join(w.text for w in line) for line in group_lines(words))


def main():
    ap = argparse.ArgumentParser(description="Pluggable multi-engine OCR.")
    ap.add_argument("image", nargs="?", help="path to an image")
    ap.add_argument("--engine", choices=list(ENGINES), help="OCR backend (default: auto)")
    ap.add_argument("--lang", default="en", help="recognition language (default: en)")
    ap.add_argument("--detail", action="store_true", help="print per-word text + conf + box")
    ap.add_argument("--compare", action="store_true", help="run every installed engine")
    ap.add_argument("--list-engines", action="store_true", help="show which engines are installed here")
    args = ap.parse_args()

    if args.list_engines:
        for name, ok in available_engines().items():
            print(f"  {'available' if ok else 'missing  '}  {name}")
        return

    if not args.image:
        ap.error("an image path is required (or use --list-engines)")

    if args.compare:
        engines = [n for n, ok in available_engines().items() if ok and n != "fake"] or ["fake"]
    else:
        engines = [args.engine or default_engine()]

    for name in engines:
        words = ocr(args.image, engine=name, lang=args.lang)
        confs = [w.conf for w in words]
        avg = sum(confs) / len(confs) if confs else 0.0
        print(f"\n=== engine: {name}  ({len(words)} words, mean conf {avg:.2f}) ===")
        if args.detail:
            for w in words:
                print(f"  {w.conf:.2f}  ({w.x0:.0f},{w.y0:.0f})-({w.x1:.0f},{w.y1:.0f})  {w.text}")
        else:
            print(plain_text(words))


if __name__ == "__main__":
    main()
