#!/usr/bin/env python3
"""
ai_load_log.py -- append Commit-AIs load summaries to AI-load.log.

Each successful load that inserts new Q&A pairs appends:
  - one line per AI (upload date, name, pair count, last-pair date, last 5 words)
  - a final rollup: "MM-DD-YYYY Grok, Claude, and Gemini updated."
"""

from __future__ import annotations

import datetime
import os
import re
from pathlib import Path

# Prefer this order in the rollup line when several AIs updated.
DISPLAY_ORDER = ("Grok", "Claude", "Gemini")
SOURCE_LABEL = {
    "grok": "Grok",
    "claude": "Claude",
    "gemini": "Gemini",
}

DEFAULT_LOG_NAME = "AI-load.log"


def source_label(source: str) -> str:
    s = (source or "").strip().lower()
    return SOURCE_LABEL.get(s, (source or "Unknown").strip().title() or "Unknown")


def upload_date_str(when=None) -> str:
    """Upload / commit day as MM-DD-YYYY."""
    d = when or datetime.date.today()
    if isinstance(d, datetime.datetime):
        d = d.date()
    return d.strftime("%m-%d-%Y")


def last_five_words(text: str) -> str:
    words = re.findall(r"\S+", text or "")
    if not words:
        return "(empty)"
    return " ".join(words[-5:])


def parse_pair_date(value) -> datetime.date | None:
    """Best-effort parse of a conversation created_at into a date."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    s = str(value).strip()
    if not s:
        return None
    # ISO date or datetime (with optional Z / offset)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", s)
    if m:
        mo, d, y = map(int, m.groups())
        try:
            return datetime.date(y, mo, d)
        except ValueError:
            return None
    # Gemini Takeout: "Jul 1, 2026, 9:26:50 AM GMT" (narrow no-break space ok)
    s_norm = s.replace("\u202f", " ").replace("\xa0", " ")
    m = re.match(
        r"^([A-Za-z]{3})\s+(\d{1,2}),\s+(\d{4})",
        s_norm,
    )
    if m:
        months = {m: i for i, m in enumerate(
            "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
        mon = months.get(m.group(1).title()[:3])
        if mon:
            try:
                return datetime.date(int(m.group(3)), mon, int(m.group(2)))
            except ValueError:
                return None
    return None

def format_pair_date(value) -> str:
    d = parse_pair_date(value)
    return d.strftime("%m-%d-%Y") if d else "unknown"


def join_ai_names(labels: list[str]) -> str:
    labels = [x for x in labels if x]
    if not labels:
        return ""
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} and {labels[1]}"
    return f"{', '.join(labels[:-1])}, and {labels[-1]}"


def ordered_source_keys(sources: list[str]) -> list[str]:
    """Source keys in rollup-friendly order (Grok, Claude, Gemini, then others)."""
    rank = {name.lower(): i for i, name in enumerate(DISPLAY_ORDER)}
    seen = set()
    out = []
    for s in sorted(sources, key=lambda k: (rank.get((k or "").lower(), 99),
                                            source_label(k))):
        key = (s or "").strip().lower() or "unknown"
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def ordered_labels(sources: list[str]) -> list[str]:
    return [source_label(s) for s in ordered_source_keys(sources)]


def format_source_line(upload_mdy: str, source: str, inserted: int,
                       last_created, last_words: str) -> str:
    name = source_label(source)
    pair_word = "pair" if inserted == 1 else "pairs"
    return (
        f"{upload_mdy}  {name}  {inserted} Q&A {pair_word} updated  "
        f"last pair {format_pair_date(last_created)}  "
        f"…{last_words}"
    )


def format_rollup_line(upload_mdy: str, sources: list[str]) -> str:
    names = join_ai_names(ordered_labels(sources))
    return f"{upload_mdy} {names} updated."


def merge_stats(into: dict, incoming: dict) -> None:
    """Merge per-source load stats (from one or more load_memories runs).

    Each source entry: {inserted: int, last_created: str, last_words: str}
    """
    for source, st in (incoming or {}).items():
        if not st:
            continue
        n = int(st.get("inserted") or 0)
        if n <= 0:
            continue
        key = (source or "").strip().lower() or "unknown"
        cur = into.get(key)
        if cur is None:
            into[key] = {
                "inserted": n,
                "last_created": st.get("last_created") or "",
                "last_words": st.get("last_words") or "(empty)",
                "_sort": _sort_key(st.get("last_created")),
            }
            continue
        cur["inserted"] = int(cur["inserted"]) + n
        sk = _sort_key(st.get("last_created"))
        if sk >= cur.get("_sort", ""):
            cur["last_created"] = st.get("last_created") or cur["last_created"]
            cur["last_words"] = st.get("last_words") or cur["last_words"]
            cur["_sort"] = sk


def _sort_key(created) -> str:
    d = parse_pair_date(created)
    if d:
        return d.isoformat()
    return str(created or "").strip()


def append_ai_load_log(log_path, per_source_stats, upload_when=None) -> str | None:
    """Append per-AI lines + rollup to AI-load.log. Returns text written, or None."""
    cleaned = {}
    merge_stats(cleaned, per_source_stats)
    if not cleaned:
        return None

    upload_mdy = upload_date_str(upload_when)
    lines = []
    for source in ordered_source_keys(list(cleaned.keys())):
        st = cleaned[source]
        lines.append(format_source_line(
            upload_mdy, source, st["inserted"],
            st.get("last_created"), st.get("last_words") or "(empty)"))
    lines.append(format_rollup_line(upload_mdy, list(cleaned.keys())))
    block = "\n".join(lines) + "\n"

    path = Path(log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    prior_size = path.stat().st_size if path.exists() else 0
    with open(path, "a", encoding="utf-8") as fh:
        if prior_size > 0:
            fh.write("\n")
        fh.write(block)
    return block


def default_log_path(project_dir=None) -> str:
    root = project_dir or os.getcwd()
    return os.path.join(os.path.abspath(root), DEFAULT_LOG_NAME)
