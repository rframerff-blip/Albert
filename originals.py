"""Original documents behind saved records (added 2026-12-15).

Receipts, lab reports and general documents are read from photos and PDFs. This
module finds the original file of a saved record and serves it, so the screens
can show a "View original" link.

Where originals live (nothing here moves, renames or deletes a file):
  receipts   receipts.source_image is the file name in receipts_saved/
  labs       lab_reports.source_image is the renamed file name; the renamed copy
             is in Medical_Reports_Photos/, else Lab_Reports_Out/, else Medical_Archive/
  documents  general_documents.stored_path (documents_out/), else the same name in documents_out/

A record is linked only when its stored name leads to exactly one existing file.
Anything else is "original not available". Only files inside those folders are
ever served.
"""
import mimetypes
import os

from flask import Blueprint, abort, send_file

originals_bp = Blueprint("originals", __name__, url_prefix="/original")

AREAS = ("receipt", "lab", "document")
INLINE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".pdf", ".tif", ".tiff", ".heic", ".heif"}


def _base():
    """The folder the data folders sit in (the app's working folder)."""
    return os.getcwd()


def _cfg_dir(key, default):
    try:
        import hippocampus_ui
        v = hippocampus_ui.CFG.get(key)
        if v:
            return v
    except Exception:                                   # noqa: BLE001
        pass
    return os.path.join(_base(), default)


def receipt_dirs():
    return [_cfg_dir("receipts_saved_dir", "receipts_saved")]


def lab_dirs():
    return [os.path.join(_base(), "Medical_Reports_Photos"),
            _cfg_dir("out_dir", "Lab_Reports_Out"),
            os.path.join(_base(), "Medical_Archive")]


def document_dirs():
    return [_cfg_dir("documents_out_dir", "documents_out")]


def _inside(path, roots):
    rp = os.path.realpath(path)
    for r in roots:
        rr = os.path.realpath(r)
        if rp == rr or rp.startswith(rr + os.sep):
            return True
    return False


def _plain_name(name):
    """A stored file name with no folder part, or None."""
    name = (name or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return None
    return name


def _looks_like_document(path):
    """False for an empty or broken copy (e.g. a 9-byte stub), so the next folder is tried."""
    try:
        if os.path.getsize(path) < 100:
            return False
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8")
    if ext == ".png":
        return head.startswith(b"\x89PNG")
    if ext == ".pdf":
        return head.startswith(b"%PDF")
    return True


def _find_named(name, dirs):
    name = _plain_name(os.path.basename(name or ""))
    if not name:
        return None
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p) and _inside(p, dirs) and _looks_like_document(p):
            return os.path.realpath(p)
    return None


def _connect():
    from blueprints import receipts
    return receipts.connect()


def _row(sql, rid):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(sql, (rid,))
        r = cur.fetchone()
        if r is None:
            return None
        if isinstance(r, dict):
            return r
        cols = [c.name for c in cur.description]
        return dict(zip(cols, r))


def find(area, rid):
    """Absolute path of the original for this record, or None."""
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return None
    try:
        if area == "receipt":
            row = _row("SELECT source_image FROM receipts WHERE id = %s", rid)
            if not row or not row.get("source_image"):
                return None
            return _find_named(row["source_image"], receipt_dirs())
        if area == "lab":
            row = _row("SELECT source_image FROM lab_reports WHERE id = %s", rid)
            if not row or not row.get("source_image"):
                return None
            return _find_named(row["source_image"], lab_dirs())
        if area == "document":
            row = _row("SELECT id, stored_path, original_filename FROM general_documents WHERE id = %s", rid)
            if not row:
                return None
            dirs = document_dirs()
            stored = (row.get("stored_path") or "").strip()
            if stored and os.path.isabs(stored) and os.path.isfile(stored) and _inside(stored, dirs):
                return os.path.realpath(stored)
            if stored:
                hit = _find_named(stored, dirs)
                if hit:
                    return hit
            try:
                import document_store
                if row.get("original_filename"):
                    return _find_named(document_store.stored_name(rid, row["original_filename"]), dirs)
            except Exception:                           # noqa: BLE001
                pass
            return None
    except Exception:                                   # noqa: BLE001 -- a missing link must never break a page
        return None
    return None


def available(area, rid):
    return bool(rid) and find(area, rid) is not None


def link_html(area, rid):
    """Small HTML for templates: the link, or 'original not available'."""
    from markupsafe import Markup, escape
    if not rid:
        return Markup("")
    if available(area, rid):
        return Markup('<a class="orig-link" href="/original/%s/%d" target="_blank" rel="noopener">View original</a>'
                      % (escape(area), int(rid)))
    return Markup('<span class="orig-missing" style="color:var(--mut,#777)">original not available</span>')


def _mimetype(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".pdf":
        return "application/pdf"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


@originals_bp.get("/<area>/<int:rid>")
def serve(area, rid):
    if area not in AREAS:
        abort(404)
    path = find(area, rid)
    if not path:
        abort(404, description="original not available")
    ext = os.path.splitext(path)[1].lower()
    if ext in (".tif", ".tiff"):                        # browsers do not show TIFF
        import io
        from PIL import Image
        with Image.open(path) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="PNG")
        buf.seek(0)
        resp = send_file(buf, mimetype="image/png")
    else:
        inline = ext in INLINE_EXT
        resp = send_file(path, mimetype=_mimetype(path) if inline else "application/octet-stream",
                         as_attachment=not inline, download_name=os.path.basename(path), conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
