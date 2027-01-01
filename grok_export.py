#!/usr/bin/env python3
"""
grok_export.py -- find the official xAI Grok data-export chat file and move it
into AI_In for Process AIs.

xAI drops account exports under Downloads in a nested tree that looks like:

    ~/Downloads/ttl/30d/export_data/<uuid>/prod-grok-backend.json
    ~/Downloads/ttl 2/30d/export_data/<uuid>/prod-grok-backend.json

`prod-grok-backend.json` is the conversations file (the one normalizer.parse_grok
reads). The sibling prod-mc-* files are auth/billing/assets — ignore them.

Hippocampus calls find_grok_exports() to list matches, then move_to_ai_in() after
the user confirms.
"""

import os
import shutil
from datetime import datetime

GROK_EXPORT_NAME = "prod-grok-backend.json"


def find_grok_exports(downloads_dir=None, limit=10):
    """Every prod-grok-backend.json under Downloads, newest first.

    Returns a list of dicts: path, name, parent (export folder), mtime, mtime_ts, size.
    """
    root = os.path.abspath(os.path.expanduser(downloads_dir or "~/Downloads"))
    if not os.path.isdir(root):
        return []
    found = []
    for dirpath, _dirnames, filenames in os.walk(root):
        if GROK_EXPORT_NAME not in filenames:
            continue
        path = os.path.join(dirpath, GROK_EXPORT_NAME)
        try:
            st = os.stat(path)
        except OSError:
            continue
        found.append({
            "path": path,
            "name": GROK_EXPORT_NAME,
            "parent": dirpath,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            "mtime_ts": st.st_mtime,
            "size": f"{st.st_size:,} bytes",
            "size_bytes": st.st_size,
        })
    found.sort(key=lambda r: r["mtime_ts"], reverse=True)
    return found[:limit]


def newest_grok_export(downloads_dir=None):
    """The newest prod-grok-backend.json under Downloads, or None."""
    rows = find_grok_exports(downloads_dir, limit=1)
    return rows[0] if rows else None


def move_to_ai_in(src_path, ai_in_dir, unique_path_fn=None):
    """Move prod-grok-backend.json into AI_In.

    Destination name gets a grok_ prefix (and optional unique suffix) so
    Process AIs auto-detects the source. Returns the destination path.
    Raises FileNotFoundError / OSError on failure.
    """
    if not src_path or not os.path.isfile(src_path):
        raise FileNotFoundError(f"Grok export not found: {src_path}")
    os.makedirs(ai_in_dir, exist_ok=True)
    # Timestamp keeps successive imports from colliding when unique_path isn't passed.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_name = f"grok_prod-grok-backend_{stamp}.json"
    if unique_path_fn:
        dest = unique_path_fn(ai_in_dir, dest_name)
    else:
        dest = os.path.join(ai_in_dir, dest_name)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(ai_in_dir, f"grok_prod-grok-backend_{stamp}-{n}.json")
            n += 1
    shutil.move(src_path, dest)
    return dest
