#!/usr/bin/env python3
"""
claude_export.py -- find Anthropic Claude data-export chat files and land them
in AI_In for Process AIs.

Anthropic's privacy/data export is a ZIP whose interesting member is:

    conversations.json

It usually lands in Downloads as that zip (e.g. data-....zip / claude*.zip), or
as an unzipped conversations.json somewhere under Downloads. Sibling members
users.json / memories.json are ignored — normalizer.parse_claude only wants
the conversations list (each row has chat_messages).

Hippocampus lists matches via find_claude_exports(), then move_to_ai_in() after
confirm. Loose files are moved; ZIP sources have conversations.json extracted
into AI_In (the ZIP itself stays put).
"""

import os
import shutil
import zipfile
from datetime import datetime

CLAUDE_EXPORT_NAME = "conversations.json"


def _looks_like_claude_json_bytes(raw):
    """Heuristic: Claude export is a JSON array of objects with chat_messages."""
    if not raw:
        return False
    if isinstance(raw, bytes):
        head = raw.lstrip()[:8000].decode("utf-8", errors="ignore")
    else:
        head = str(raw).lstrip()[:8000]
    if not head.startswith("["):
        return False
    return '"chat_messages"' in head and ('"uuid"' in head or '"name"' in head)


def _looks_like_claude_file(path):
    try:
        with open(path, "rb") as fh:
            return _looks_like_claude_json_bytes(fh.read(12000))
    except OSError:
        return False


def _zip_claude_member(zpath):
    """Return the conversations.json member name inside a zip, or None."""
    try:
        with zipfile.ZipFile(zpath) as z:
            members = [n for n in z.namelist()
                       if n.rstrip("/").endswith(CLAUDE_EXPORT_NAME)
                       and not n.endswith("/")]
            if not members:
                return None
            # Prefer a top-level conversations.json
            members.sort(key=lambda n: (n.count("/"), len(n)))
            for name in members:
                with z.open(name) as fh:
                    if _looks_like_claude_json_bytes(fh.read(12000)):
                        return name
    except (OSError, zipfile.BadZipFile):
        return None
    return None


def find_claude_exports(downloads_dir=None, limit=10):
    """Claude conversation exports under Downloads, newest first.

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

            if name == CLAUDE_EXPORT_NAME and _looks_like_claude_file(path):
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

            if name.lower().endswith(".zip"):
                member = _zip_claude_member(path)
                if member:
                    found.append({
                        "path": path,
                        "kind": "zip",
                        "member": member,
                        "name": f"{name} → {member}",
                        "parent": dirpath,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime_ts": st.st_mtime,
                        "size": f"{st.st_size:,} bytes",
                        "size_bytes": st.st_size,
                    })

    found.sort(key=lambda r: r["mtime_ts"], reverse=True)
    return found[:limit]


def newest_claude_export(downloads_dir=None):
    rows = find_claude_exports(downloads_dir, limit=1)
    return rows[0] if rows else None


def move_to_ai_in(src_path, ai_in_dir, kind="file", member=None, unique_path_fn=None):
    """Land Claude conversations.json in AI_In. Returns destination path.

    kind='file'  — shutil.move the loose conversations.json
    kind='zip'   — extract member into AI_In; zip stays in Downloads
    """
    if not src_path or not os.path.exists(src_path):
        raise FileNotFoundError(f"Claude export not found: {src_path}")
    os.makedirs(ai_in_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_name = f"claude_conversations_{stamp}.json"
    if unique_path_fn:
        dest = unique_path_fn(ai_in_dir, dest_name)
    else:
        dest = os.path.join(ai_in_dir, dest_name)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(ai_in_dir, f"claude_conversations_{stamp}-{n}.json")
            n += 1

    if kind == "zip":
        if not member:
            raise ValueError("zip import needs the conversations.json member name")
        with zipfile.ZipFile(src_path) as z:
            with z.open(member) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        # Sanity: must still look like Claude once written
        if not _looks_like_claude_file(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
            raise ValueError(f"{member} inside {src_path} is not a Claude conversations export")
        return dest

    if not _looks_like_claude_file(src_path):
        raise ValueError(f"not a Claude conversations export: {src_path}")
    shutil.move(src_path, dest)
    return dest
