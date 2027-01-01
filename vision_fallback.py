#!/usr/bin/env python3
"""
vision_fallback.py
Shared "read the picture directly" fallback for the lab and receipt intake organs.

PaddleOCR (and the text structurer) stay the PRIMARY path -- they are digit-exact
on small print. Only when that path fails does lab_extract / receipt_extract call
here, hand the page image(s) to a vision-capable Ollama model (qwen3.6:35b), and
ask for the exact same JSON the text structurer would have produced.

    VISION_MODEL   env var, default "qwen3.6:35b"  (lab_extract / receipt_extract
                   also take --vision-model)
    VISION_TIMEOUT env var, seconds per request, default 300
    VISION_KEEP_ALIVE env var, default "0": the vision model unloads right after
                   each read. Each document then gets a FRESH runner -- in testing a
                   warm qwen3.6:35b runner (Ollama 0.32.5, hybrid model + images)
                   once leaked rows from the PREVIOUS image (receipt items) into a
                   lab read. Costs a ~10-15 s model load per read (vision is a rare
                   fallback) and hands the GPU straight back to Albert's chat model.
    VISION_MIN_PIXELS env var, default 1310720 (~1280 image tokens): smaller
                   images are UPSCALED to at least this many pixels first.

Why the upscale: Qwen-VL needs >= ~1024 image tokens (llama.cpp warns "require at
minimum 1024 image tokens"). A small image (e.g. 800x500, a cropped photo or
screenshot) gets only ~400 tokens and qwen3.6:35b answers with a run of "////".
Under format=json that trips llama-server's grammar ("Unexpected empty grammar
stack after accepting piece: /") and Ollama returns HTTP 200 with an EMPTY
message (done=false) -- and the runner stays poisoned: every later NEW image also
comes back "////" until the model is reloaded. So: upscale small images, treat an
empty / unfinished / garbage reply as a failure, and unload the vision model after
such a failure so the next request starts on a clean runner.

Everything here raises VisionError on failure; callers decide what to do next.
"""
import base64
import io
import json
import os
import urllib.error
import urllib.request

DEFAULT_VISION_MODEL = "qwen3.6:35b"
VISION_MODEL = os.environ.get("VISION_MODEL") or DEFAULT_VISION_MODEL
VISION_TIMEOUT = int(os.environ.get("VISION_TIMEOUT", "300"))
VISION_KEEP_ALIVE = os.environ.get("VISION_KEEP_ALIVE", "0")
VISION_MIN_PIXELS = int(os.environ.get("VISION_MIN_PIXELS", str(1280 * 1024)))
VISION_NUM_PREDICT = int(os.environ.get("VISION_NUM_PREDICT", "8192"))
MAX_SIDE = 2048          # longest image side sent to the model, pixels
MAX_PDF_PAGES = 4        # more pages than this are ignored (memory / time)


class VisionError(RuntimeError):
    """The vision fallback could not produce a usable result."""


def image_to_b64(img, max_side=MAX_SIDE, min_pixels=None):
    """PIL image -> base64 JPEG. Longest side downscaled to max_side; an image with
    fewer than min_pixels (default VISION_MIN_PIXELS) is upscaled to about that many
    pixels, aspect kept, never past max_side (see module doc: too few image tokens
    makes the model emit garbage)."""
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(img)
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                         Image.LANCZOS)
    min_px = VISION_MIN_PIXELS if min_pixels is None else min_pixels
    w, h = img.size
    if min_px and w * h < min_px:
        scale = min((min_px / float(w * h)) ** 0.5, max_side / float(max(w, h)))
        if scale > 1:
            img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                             Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def load_images_b64(path, max_side=MAX_SIDE, max_pages=MAX_PDF_PAGES):
    """Image file or PDF -> list of base64 JPEG strings (one per page)."""
    try:
        from PIL import Image
        if path.lower().endswith(".pdf"):
            import fitz  # pymupdf
            doc = fitz.open(path)
            n = min(len(doc), max_pages)
            side = max_side if n <= 2 else min(max_side, 1536)
            out = []
            for i in range(n):
                pix = doc[i].get_pixmap(dpi=150)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                out.append(image_to_b64(img, side))
            doc.close()
        else:
            with Image.open(path) as im:
                im.load()
                out = [image_to_b64(im, max_side)]
    except VisionError:
        raise
    except Exception as e:
        raise VisionError(f"could not load image for vision: {e}")
    if not out:
        raise VisionError("no pages to read")
    return out


def _albert_model():
    return os.environ.get("ALBERT_MODEL", "qwen3.6:35b")


def unload_model(model, url="http://localhost:11434"):
    """Best-effort: unload `model` from Ollama (keep_alive 0) so the next request
    gets a fresh runner. NEVER touches Albert's pinned chat model."""
    if not model or model == _albert_model():
        return False
    body = json.dumps({"model": model, "keep_alive": 0}).encode()
    req = urllib.request.Request(f"{url}/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return True
    except Exception:
        return False


def _parse_json_object(raw):
    """Model text -> dict. Tolerates a ```json fence or prose around one object."""
    t = raw.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t[:4].lower() == "json":
            t = t[4:]
        t = t.strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        a, b = t.find("{"), t.rfind("}")
        if a != -1 and b > a:
            return json.loads(t[a:b + 1])
        raise


def vision_json(prompt, images_b64, model=None, url="http://localhost:11434",
                timeout=None):
    """Send prompt + images to Ollama /api/chat (thinking off, JSON-constrained)
    and return the parsed JSON object. Raises VisionError on any failure; after a
    broken reply (empty / unfinished / garbage) the vision model is unloaded."""
    model = model or VISION_MODEL
    req_body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt, "images": images_b64}],
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": VISION_NUM_PREDICT},
    }
    # Let the vision model unload after use -- but never change the keep-alive of a
    # model Albert itself runs on (it is pinned "Forever" by the Ollama service).
    if model != _albert_model():
        req_body["keep_alive"] = VISION_KEEP_ALIVE
    body = json.dumps(req_body).encode()
    req = urllib.request.Request(f"{url}/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout or VISION_TIMEOUT) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        raise VisionError(f"vision model '{model}' request failed: HTTP {e.code} {detail}")
    except Exception as e:
        raise VisionError(f"vision model '{model}' request failed: {e}")
    if payload.get("error"):
        unload_model(model, url)
        raise VisionError(f"vision model '{model}' error: {str(payload['error'])[:200]}")
    raw = ((payload.get("message") or {}).get("content") or "").strip()
    if not raw or payload.get("done") is False:
        # Ollama swallowed a runner error (e.g. llama-server grammar exception)
        unload_model(model, url)
        raise VisionError(f"vision model '{model}' returned nothing "
                          f"(runner error; model unloaded for a clean retry)")
    try:
        obj = _parse_json_object(raw)
    except json.JSONDecodeError as e:
        if not any(c.isalnum() for c in raw):      # e.g. "//////": poisoned runner
            unload_model(model, url)
            raise VisionError(f"vision model '{model}' returned garbage {raw[:40]!r} "
                              f"(model unloaded for a clean retry)")
        raise VisionError(f"vision model '{model}' returned non-JSON: {e}: {raw[:200]!r}")
    if not isinstance(obj, dict):
        raise VisionError(f"vision model '{model}' returned JSON that is not an object")
    return obj


def read_image_json(path, prompt, model=None, url="http://localhost:11434",
                    max_side=MAX_SIDE, timeout=None):
    """Convenience: load + downscale `path`, ask the vision model, return the dict."""
    return vision_json(prompt, load_images_b64(path, max_side), model, url, timeout)
