#!/usr/bin/env python3
# rkf/claude 06/11/26 - Conversation normalizer
#
# PURPOSE
#   Collapse different AI export formats into ONE unified shape so everything
#   downstream (embeddings, retrieval, curation) only ever sees one structure.
#
# UNIFIED SHAPE (one record per conversation)
#   {
#     "source": "claude" | "gemini" | "grok",
#     "conversation_id": str,
#     "title": str,
#     "created_at": str (ISO8601 when available, else ""),
#     "turns": [ {"role": "user"|"assistant", "text": str}, ... ]
#   }
#
# SETUP
#   python3 -m pip install beautifulsoup4 --break-system-packages
#
# USAGE
#   python3 normalizer.py --claude conversations.json --out normalized.json
#   python3 normalizer.py --gemini MyActivity.html   --out normalized.json
#   python3 normalizer.py --claude conversations.json --gemini MyActivity.html --out normalized.json
#
#   (Pass either or both. Output is one combined JSON array. Re-running with
#    --out APPENDS new sources into the same file, de-duped by (source, id).)

import argparse
import json
import re
import hashlib
from pathlib import Path


# ----------------------------------------------------------- claude parser

def parse_claude(path):
    """Claude export: list of conversations, each with chat_messages.

    Some Anthropic export rows have empty text AND empty content[] (shell
    conversations). Those are skipped and counted in the return via
    parse_claude.stats when callers care; we also print a warning.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    empty = 0
    for conv in data:
        turns = []
        for m in conv.get("chat_messages", []):
            sender = m.get("sender", "")
            role = "user" if sender == "human" else "assistant"
            text = (m.get("text") or "").strip()
            if not text:
                # fall back to the structured content blocks if text is empty
                text = _claude_content_text(m.get("content", []))
            if text:
                turns.append({"role": role, "text": text})
        if not turns:
            empty += 1
            continue
        out.append({
            "source": "claude",
            "conversation_id": conv.get("uuid", ""),
            "title": conv.get("name", "").strip(),
            "created_at": conv.get("created_at", ""),
            "turns": turns,
        })
    if empty:
        print(f"WARNING: skipped {empty} Claude conversation(s) with empty "
              f"message text/content (Anthropic export had no body). "
              f"Kept {len(out)} of {len(data)}.")
    return out


def _claude_content_text(content):
    """Pull text from Claude's structured content blocks when 'text' is empty."""
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
    return " ".join(p for p in parts if p).strip()


# ----------------------------------------------------------- gemini parser

def parse_gemini(path):
    """
    Gemini Takeout: 969 'outer-cell' activity blocks. Each block is ONE
    prompt+response event (Takeout does not preserve threaded conversations),
    so each block becomes a one-exchange record: user turn + assistant turn.
    """
    from bs4 import BeautifulSoup
    html = Path(path).read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(html, "html.parser")

    out = []
    cells = soup.find_all(class_="outer-cell")
    for i, cell in enumerate(cells):
        # Each outer-cell has multiple content-cells:
        #   [0] body-1  -> the prompt + response text we want
        #   [1] body-1  -> (sometimes) product label, e.g. "Gemini Apps"
        #   [2] caption -> metadata/footer we must NOT absorb
        # Grab ONLY the first body-1 cell and read just its own text, so
        # neighbouring cells/blocks can't bleed in.
        body_cells = cell.find_all(class_=re.compile(r"content-cell.*body-1"))
        if not body_cells:
            continue
        body = body_cells[0]
        raw = body.get_text("\n", strip=True)
        if not raw:
            continue
        raw = _strip_gemini_tail(raw)

        user_text, assistant_text, ts = _split_gemini_block(raw, body)
        if not (user_text or assistant_text):
            continue

        turns = []
        if user_text:
            turns.append({"role": "user", "text": user_text})
        if assistant_text:
            turns.append({"role": "assistant", "text": assistant_text})

        # Stable id from content hash (Takeout gives no per-item id)
        cid = "gemini-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
        title = (user_text[:80] or f"Gemini activity {i}").strip()

        out.append({
            "source": "gemini",
            "conversation_id": cid,
            "title": title,
            "created_at": ts,
            "turns": turns,
        })
    return out


# Artifacts that leak in at block boundaries: a trailing product label like
# "Gemini Apps", or fragments such as "...gemini:" / "blank". Strip them.
_TAIL_JUNK_RE = re.compile(
    r"\s*(?:blank)?gemini:?\s*$|\s*Gemini(?:\sApps)?\s*$",
    re.IGNORECASE,
)

def _strip_gemini_tail(raw):
    """Remove trailing label/boundary junk that bleeds from the next cell."""
    prev = None
    # Apply repeatedly in case more than one artifact is stacked at the end.
    while prev != raw:
        prev = raw
        raw = _TAIL_JUNK_RE.sub("", raw).rstrip()
    return raw


# Gemini timestamps look like: "Jun 3, 2026, 4:32:55 PM PST"
_TS_RE = re.compile(
    r"[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4},\s+\d{1,2}:\d{2}:\d{2}\s+[AP]M(?:\s+[A-Z]{2,4})?"
)

def _split_gemini_block(raw, body):
    """
    Separate a Gemini activity block into (user_text, assistant_text, timestamp).
    Format in practice:  'Prompted <Q> <timestamp> <A...>'
    The links in the block also carry the prompt; we use the timestamp as the
    pivot between question and answer.
    """
    # Timestamp marks the boundary between prompt and response
    ts = ""
    m = _TS_RE.search(raw)
    text = raw

    # Strip a leading "Prompted" / "Asked" verb if present
    text = re.sub(r"^(Prompted|Asked|Searched for)\s+", "", text).strip()

    if m:
        ts = m.group(0)
        before = text[:m.start() - (len(raw) - len(text))] if False else ""
        # Simpler: split the (verb-stripped) text on the timestamp string
        idx = text.find(ts)
        if idx != -1:
            user_text = text[:idx].strip()
            assistant_text = text[idx + len(ts):].strip()
        else:
            user_text, assistant_text = text.strip(), ""
    else:
        # No timestamp found - treat whole thing as the prompt
        user_text, assistant_text = text.strip(), ""

    # Clean stray newlines collapsed to spaces
    user_text = re.sub(r"\s+", " ", user_text).strip()
    assistant_text = re.sub(r"\s+", " ", assistant_text).strip()
    return user_text, assistant_text, ts


# ----------------------------------------------------------- grok parser

# Strip Grok's inline citation markup, e.g.:
#   <grok:render card_id="a9" card_type="citation_card" ...>...</grok:render>
_GROK_RENDER_RE = re.compile(r"<grok:render\b.*?</grok:render>", re.DOTALL)
_GROK_ARG_RE = re.compile(r"<argument\b.*?</argument>", re.DOTALL)
_GROK_TAG_RE = re.compile(r"<[^>]+>")  # any stray leftover tags


def _clean_grok(text):
    """Remove Grok citation render blocks and stray tags from a message."""
    if not text:
        return ""
    text = _GROK_RENDER_RE.sub("", text)
    text = _GROK_ARG_RE.sub("", text)
    text = _GROK_TAG_RE.sub("", text)
    return text.strip()


def parse_grok(path):
    """
    Grok export: {"conversations": [ {conversation:{...}, responses:[...]}, ...]}
    Each responses[] item has 'message', 'sender' ('human' | 'ASSISTANT'),
    'create_time', and 'parent_response_id' chaining the turns in order.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    conversations = data.get("conversations", [])
    out = []
    for item in conversations:
        conv = item.get("conversation", {}) or {}
        responses = item.get("responses", []) or []

        # Order turns by the parent chain when possible; fall back to create_time.
        ordered = _order_grok_responses(responses)

        turns = []
        for resp in ordered:
            r = resp.get("response", resp)  # responses wrap under 'response'
            sender = (r.get("sender") or "").lower()
            role = "user" if sender == "human" else "assistant"
            text = _clean_grok(r.get("message", ""))
            if text:
                turns.append({"role": role, "text": text})
        if not turns:
            continue

        out.append({
            "source": "grok",
            "conversation_id": conv.get("id", ""),
            "title": (conv.get("title") or "").strip(),
            "created_at": conv.get("create_time", ""),
            "turns": turns,
        })
    return out


def _order_grok_responses(responses):
    """
    Put responses in conversation order. Grok chains via parent_response_id;
    we walk that chain from the root. If the chain is broken, fall back to
    sorting by create_time.
    """
    # Unwrap to the inner response dicts but keep originals for output
    def inner(resp):
        return resp.get("response", resp)

    by_id = {}
    child_of = {}
    for resp in responses:
        r = inner(resp)
        rid = r.get("_id")
        by_id[rid] = resp
        child_of[r.get("parent_response_id")] = resp

    # Find the root (parent_response_id is None/missing)
    root = child_of.get(None)
    if root is None:
        # no clear root - sort by create_time numeric if present
        def ctime(resp):
            r = inner(resp)
            ct = r.get("create_time", {})
            if isinstance(ct, dict):
                # {"$date": {"$numberLong": "1781183297240"}}
                try:
                    return int(ct["$date"]["$numberLong"])
                except (KeyError, TypeError, ValueError):
                    return 0
            return 0
        return sorted(responses, key=ctime)

    # Walk the chain root -> child -> child ...
    ordered = []
    seen = set()
    cur = root
    while cur is not None:
        rid = inner(cur).get("_id")
        if rid in seen:
            break  # cycle guard
        seen.add(rid)
        ordered.append(cur)
        cur = child_of.get(rid)
    # Append any orphans not reached by the chain, in original order
    for resp in responses:
        if inner(resp).get("_id") not in seen:
            ordered.append(resp)
    return ordered


# ----------------------------------------------------------- merge + write

def load_existing(out_path):
    if out_path.exists():
        try:
            return json.loads(out_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []
    return []


def main():
    ap = argparse.ArgumentParser(description="Normalize AI conversation exports")
    ap.add_argument("--claude", help="path to Claude conversations.json")
    ap.add_argument("--gemini", help="path to Gemini MyActivity.html")
    ap.add_argument("--grok", help="path to Grok conversations JSON")
    ap.add_argument("--out", default="normalized.json", help="output JSON file")
    args = ap.parse_args()

    if not args.claude and not args.gemini and not args.grok:
        ap.error("give --claude, --gemini, and/or --grok <file>")

    out_path = Path(args.out)
    existing = load_existing(out_path)
    seen = {(r["source"], r["conversation_id"]) for r in existing}
    records = list(existing)

    added = {"claude": 0, "gemini": 0, "grok": 0}
    if args.claude:
        for r in parse_claude(args.claude):
            key = (r["source"], r["conversation_id"])
            if key not in seen:
                seen.add(key); records.append(r); added["claude"] += 1
    if args.gemini:
        for r in parse_gemini(args.gemini):
            key = (r["source"], r["conversation_id"])
            if key not in seen:
                seen.add(key); records.append(r); added["gemini"] += 1
    if args.grok:
        for r in parse_grok(args.grok):
            key = (r["source"], r["conversation_id"])
            if key not in seen:
                seen.add(key); records.append(r); added["grok"] += 1

    out_path.write_text(json.dumps(records, indent=2, ensure_ascii=False),
                        encoding="utf-8")

    total_turns = sum(len(r["turns"]) for r in records)
    print(f"Added: claude={added['claude']}, gemini={added['gemini']}, "
          f"grok={added['grok']}")
    print(f"Total records: {len(records)} ({total_turns} turns) -> {out_path}")
    # quick source breakdown
    from collections import Counter
    by_src = Counter(r["source"] for r in records)
    for src, n in by_src.items():
        print(f"  {src}: {n}")


if __name__ == "__main__":
    main()
