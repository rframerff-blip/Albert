#!/usr/bin/env python3
"""
gemini_export.py -- find Google Takeout Gemini activity HTML and land it in
AI_In for Process AIs.

A Gemini-only Takeout usually looks like:

    ~/Downloads/takeout-YYYYMMDD....zip
        Takeout/My Activity/Gemini Apps/MyActivity.html

Or unzipped:

    ~/Downloads/Takeout/My Activity/Gemini Apps/MyActivity.html
    ~/Downloads/.../MyActivity.html   (if it sniffs as Gemini)

normalizer.parse_gemini reads that HTML (outer-cell activity blocks). Sibling
media (jpg/wav) are ignored — only MyActivity.html is imported.

Loose files are moved; ZIP sources have the HTML extracted (ZIP stays put).
"""

import os
import shutil
import zipfile
from datetime import datetime

GEMINI_EXPORT_NAME = "MyActivity.html"
# Preferred Takeout member path (Google's spacing: "My Activity")
GEMINI_ZIP_SUFFIXES = (
    "Takeout/My Activity/Gemini Apps/MyActivity.html",
    "Takeout/My Activity/GeminiApps/MyActivity.html",
)


# Takeout MyActivity.html ships a large Material CSS blob; outer-cell often
# starts past ~140KB. Title is always near the top. Read enough for either.
_SNIFF_BYTES = 262144


def _looks_like_gemini_html_bytes(raw):
    """Heuristic: Takeout Gemini activity page (title and/or outer-cell)."""
    if not raw:
        return False
    if isinstance(raw, bytes):
        head = raw[:_SNIFF_BYTES].decode("utf-8", errors="ignore")
    else:
        head = str(raw)[:_SNIFF_BYTES]
    # Title is in the first few hundred bytes; outer-cell can be after CSS.
    if "My Activity History" in head:
        return True
    if "outer-cell" in head:
        return True
    return False


def _looks_like_gemini_file(path):
    try:
        with open(path, "rb") as fh:
            return _looks_like_gemini_html_bytes(fh.read(_SNIFF_BYTES))
    except OSError:
        return False


def _zip_gemini_member(zpath):
    """Return the Gemini MyActivity.html member inside a Takeout zip, or None."""
    try:
        with zipfile.ZipFile(zpath) as z:
            names = z.namelist()
    except (OSError, zipfile.BadZipFile):
        return None

    # Prefer the canonical Gemini Apps path — trust Google's layout (content
    # sniff can miss outer-cell when only a short head is read).
    for suffix in GEMINI_ZIP_SUFFIXES:
        for n in names:
            norm = n.replace("\\", "/")
            if norm.endswith(suffix) or norm == suffix:
                return n

    # Fallback: any MyActivity.html under a Gemini path, sniff content
    candidates = []
    for n in names:
        norm = n.replace("\\", "/")
        if not norm.rstrip("/").endswith(GEMINI_EXPORT_NAME):
            continue
        if "Gemini" not in norm:
            continue
        candidates.append(n)
    candidates.sort(key=lambda n: (n.count("/"), len(n)))
    for name in candidates:
        try:
            with zipfile.ZipFile(zpath) as z, z.open(name) as fh:
                if _looks_like_gemini_html_bytes(fh.read(_SNIFF_BYTES)):
                    return name
        except (OSError, zipfile.BadZipFile, KeyError):
            continue
    return None


def find_gemini_exports(downloads_dir=None, limit=10):
    """Gemini MyActivity.html exports under Downloads, newest first.

    Each row: path, kind ('file'|'zip'), member (zip only), name, parent,
    mtime, mtime_ts, size.
    """
    root = os.path.abspath(os.path.expanduser(downloads_dir or "~/Downloads"))
    if not os.path.isdir(root):
        return []
    found = []

    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.stat(path)
            except OSError:
                continue

            # Loose MyActivity.html — prefer paths that mention Gemini
            if name == GEMINI_EXPORT_NAME or name.lower() == "myactivity.html":
                path_has_gemini = "gemini" in dirpath.lower()
                if path_has_gemini or _looks_like_gemini_file(path):
                    if not _looks_like_gemini_file(path):
                        continue
                    found.append({
                        "path": path,
                        "kind": "file",
                        "member": None,
                        "name": name,
                        "parent": dirpath,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime_ts": st.st_mtime,
                        "size": f"{st.st_size:,} bytes",
                        "size_bytes": st.st_size,
                    })
                continue

            if name.lower().endswith(".zip") and (
                    name.lower().startswith("takeout") or "takeout" in name.lower()):
                member = _zip_gemini_member(path)
                if member:
                    found.append({
                        "path": path,
                        "kind": "zip",
                        "member": member,
                        "name": f"{name} → {os.path.basename(member)}",
                        "parent": dirpath,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime_ts": st.st_mtime,
                        "size": f"{st.st_size:,} bytes",
                        "size_bytes": st.st_size,
                    })

    # Also catch non-takeout-named zips that still hold Gemini MyActivity
    # (only scan top-level Downloads zips to keep this cheap).
    try:
        for name in os.listdir(root):
            if not name.lower().endswith(".zip"):
                continue
            if name.lower().startswith("takeout") or "takeout" in name.lower():
                continue  # already handled in walk
            path = os.path.join(root, name)
            if not os.path.isfile(path):
                continue
            if any(r["path"] == path for r in found):
                continue
            member = _zip_gemini_member(path)
            if not member:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            found.append({
                "path": path,
                "kind": "zip",
                "member": member,
                "name": f"{name} → {os.path.basename(member)}",
                "parent": root,
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "mtime_ts": st.st_mtime,
                "size": f"{st.st_size:,} bytes",
                "size_bytes": st.st_size,
            })
    except OSError:
        pass

    found.sort(key=lambda r: r["mtime_ts"], reverse=True)
    return found[:limit]


def newest_gemini_export(downloads_dir=None):
    rows = find_gemini_exports(downloads_dir, limit=1)
    return rows[0] if rows else None


def move_to_ai_in(src_path, ai_in_dir, kind="file", member=None, unique_path_fn=None):
    """Land Gemini MyActivity.html in AI_In. Returns destination path.

    kind='file' — shutil.move the loose HTML
    kind='zip'  — extract member into AI_In; zip stays in Downloads
    """
    if not src_path or not os.path.exists(src_path):
        raise FileNotFoundError(f"Gemini export not found: {src_path}")
    os.makedirs(ai_in_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_name = f"gemini_MyActivity_{stamp}.html"
    if unique_path_fn:
        dest = unique_path_fn(ai_in_dir, dest_name)
    else:
        dest = os.path.join(ai_in_dir, dest_name)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(ai_in_dir, f"gemini_MyActivity_{stamp}-{n}.html")
            n += 1

    if kind == "zip":
        if not member:
            raise ValueError("zip import needs the MyActivity.html member name")
        with zipfile.ZipFile(src_path) as z:
            with z.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        if not _looks_like_gemini_file(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
            raise ValueError(f"{member} inside {src_path} is not a Gemini Takeout activity file")
        return dest

    if not _looks_like_gemini_file(src_path):
        raise ValueError(f"not a Gemini MyActivity.html export: {src_path}")
    shutil.move(src_path, dest)
    return dest
