#!/usr/bin/env python3
"""
pp_table.py  --  RUNS IN paddle-env (Python 3.12), NOT your main pipeline.

The ONLY piece that imports paddle. Runs PP-StructureV3 on one image and emits a
JSON envelope to stdout:

    {"tables": ["<html>..."], "text_blocks": [...], "ocr_lines": [...]}

lab_extract.py (3.14) shells out to this and consumes the JSON, so the two Python
versions never share an interpreter.

Lean by design, because a full-stack run on a big phone scan will OOM-kill itself
on an 8-16GB Mac:
  - large images are downscaled (--max-side) BEFORE paddle: the dominant memory
    and speed lever (a ~4000px scan on CPU is what gets killed).
  - formula / seal / chart recognition are turned OFF: dead weight for lab tables,
    and the formula model can run wild on number-dense reports.
  - doc orientation + unwarping stay ON (they fixed the rotated panel).

WRITTEN AGAINST THE PP-StructureV3 API; the paddle calls are not sandbox-testable.

USAGE
    ~/paddle-env/bin/python pp_table.py report.jpg [--max-side 2500]
"""
import argparse
import json
import os
import sys
import tempfile


def _load_bgr(img_path):
    """Load an image as BGR, honoring EXIF orientation (cv2.imread does not)."""
    try:
        from PIL import Image, ImageOps
        import numpy as np
        with Image.open(img_path) as im:
            im = ImageOps.exif_transpose(im)
            rgb = np.array(im.convert("RGB"))
        # RGB -> BGR for the cv2 path below
        import cv2
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    except Exception:
        try:
            import cv2
        except Exception:
            return None
        return cv2.imread(img_path)


def _downscale(img_path, max_side):
    """Honor EXIF orientation and shrink a large image before paddle.

    Returns (path_to_use, temp_or_None). A temp file is written when the image
    was rotated or downscaled, so paddle never sees the original pixels.
    """
    if not max_side:
        # Still apply EXIF rotation when we are not downscaling.
        img = _load_bgr(img_path)
        if img is None:
            return img_path, None
        # If we had to go through PIL, we cannot know cheaply whether rotation
        # happened; write a temp only when cv2.imread would have disagreed? Skip
        # -- callers usually pass a max_side. Fall through to the same path.
        max_side = max(img.shape[:2])
    try:
        import cv2
    except Exception:
        return img_path, None
    img = _load_bgr(img_path)
    if img is None:
        return img_path, None
    h, w = img.shape[:2]
    longest = max(h, w)
    small = img
    if longest > max_side:
        scale = max_side / float(longest)
        small = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
    elif _raw_bgr_matches(img_path, img):
        return img_path, None
    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="pp_resized_")
    os.close(fd)
    cv2.imwrite(tmp, small)
    return tmp, tmp


def _raw_bgr_matches(img_path, img):
    """True when cv2.imread already matches (no EXIF transpose needed)."""
    try:
        import cv2
        import numpy as np
        raw = cv2.imread(img_path)
        return raw is not None and raw.shape == img.shape and np.array_equal(raw, img)
    except Exception:
        return False


def _pipeline(no_tables=False):
    from paddleocr import PPStructureV3
    # Off: formula/seal/chart (dead weight + RAM for lab tables). Version-safe --
    # if a kwarg isn't recognized by the installed paddle, fall back to defaults.
    # Receipts also turn table recognition off: the wired/wireless table models
    # (SLANeXt, RT-DETR cell det, ...) push a phone photo past tens of GB and
    # OOM-kill Hippocampus. Labs keep tables on (default).
    off = dict(use_formula_recognition=False,
               use_seal_recognition=False,
               use_chart_recognition=False)
    if no_tables:
        off["use_table_recognition"] = False
    # enable_mkldnn=False picks paddle's portable CPU kernels. oneDNN's PIR
    # executor cannot convert the layout detector's float-array attributes on
    # x86 and aborts mid-inference; ARM never reaches that path.
    last = {"use_formula_recognition": False}
    if no_tables:
        last["use_table_recognition"] = False
    for kw in ({**off, "enable_mkldnn": False}, off, last):
        try:
            return PPStructureV3(**kw)
        except (TypeError, ValueError):
            continue
    return PPStructureV3(**off) if off else PPStructureV3()


def _ocr_only_pipeline():
    """Text det+rec (+ doc orientation/unwarping). No layout or table models.

    PP-StructureV3 even with tables off still loads DocLayout-L and PP-OCRv5
    server weights and can blow past 6 GB; PaddleOCR stays around 1 GB and is
    enough for a receipt's reading-order lines.
    """
    from paddleocr import PaddleOCR
    tries = [
        dict(use_doc_orientation_classify=True, use_doc_unwarping=True,
             enable_mkldnn=False),
        dict(use_doc_orientation_classify=True, use_doc_unwarping=True),
        dict(use_doc_orientation_classify=True, use_doc_unwarping=False,
             enable_mkldnn=False),
        dict(use_doc_orientation_classify=True),
        {},
    ]
    for kw in tries:
        try:
            return PaddleOCR(**kw)
        except (TypeError, ValueError):
            continue
    return PaddleOCR()


def _ocr_lines_from_result(res):
    data = getattr(res, "json", None)
    if data is None:
        data = res
    if isinstance(data, dict) and "res" in data:
        data = data["res"]
    if not isinstance(data, dict):
        return []
    lines = []
    for line in (data.get("rec_texts") or data.get("ocr_lines") or []):
        if line and str(line).strip():
            lines.append(str(line).strip())
    return lines


def extract(img_path, max_side=2500, no_tables=False):
    use_path, tmp = _downscale(img_path, max_side)
    try:
        if no_tables:
            pipeline = _ocr_only_pipeline()
            ocr_lines = []
            for res in pipeline.predict(use_path):
                ocr_lines.extend(_ocr_lines_from_result(res))
            return {"tables": [], "text_blocks": [], "ocr_lines": ocr_lines}
        pipeline = _pipeline(no_tables=False)
        tables, text_blocks, ocr_lines = [], [], []
        for res in pipeline.predict(use_path):
            data = getattr(res, "json", None)
            if data is None:
                data = res
            if isinstance(data, dict) and "res" in data:
                data = data["res"]
            if not isinstance(data, dict):
                continue

            for t in (data.get("table_res_list") or []):
                html = t.get("pred_html")
                if not html and isinstance(t.get("table_ocr_pred"), dict):
                    html = t["table_ocr_pred"].get("pred_html")
                if html:
                    tables.append(html)

            for blk in (data.get("parsing_res_list") or []):
                if (blk.get("block_label") or "").lower() == "table":
                    continue
                content = (blk.get("block_content") or "").strip()
                if content:
                    text_blocks.append(content)

            ocr = data.get("overall_ocr_res")
            if isinstance(ocr, dict):
                for line in (ocr.get("rec_texts") or []):
                    if line and line.strip():
                        ocr_lines.append(line.strip())

        return {"tables": tables, "text_blocks": text_blocks, "ocr_lines": ocr_lines}
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--max-side", type=int, default=2500,
                    help="downscale so the longest side <= this before paddle "
                         "(memory/speed; 0 disables)")
    ap.add_argument("--no-tables", action="store_true",
                    help="receipts: use the light PaddleOCR text pipeline (no StructureV3/table models)")
    args = ap.parse_args()
    try:
        env = extract(args.image, args.max_side, no_tables=args.no_tables)
    except Exception as e:
        # Never crash the caller. Emit an empty envelope carrying the error so
        # lab_extract can fall back to its flat-text path and still tell you why.
        import traceback
        env = {"tables": [], "text_blocks": [], "ocr_lines": [],
               "error": f"{type(e).__name__}: {e}",
               "trace": traceback.format_exc()[-1200:]}
    print(json.dumps(env))


if __name__ == "__main__":
    main()
