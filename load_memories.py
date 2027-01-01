#!/usr/bin/env python3
# rkf/claude 06/11/26 - Embedding loader
#
# PURPOSE
#   Read normalized.json, turn each ANSWER into a 384-dim vector with a local
#   model, and insert one row per answer into the Postgres 'memories' table.
#   Answer-indexed by design: we embed answers (what queries seek), and keep
#   the question as plain-text metadata for disambiguation.
#
# SETUP (already done)
#   python3 -m pip install sentence-transformers psycopg --break-system-packages
#
# USAGE
#   python3 load_memories.py                       # uses ./normalized.json
#   python3 load_memories.py --file other.json
#   python3 load_memories.py --reset               # wipe table first, then load
#
# NOTES
#   - Safe to re-run: the UNIQUE(source, conversation_id, answer) constraint
#     means duplicates are skipped, not double-inserted.
#   - Model 'all-MiniLM-L6-v2' outputs 384 numbers -> matches vector(384).

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import psycopg
from sentence_transformers import SentenceTransformer

import ai_load_log
import albert_settings

DB_NAME = albert_settings.hippo_db()
MODEL_NAME = "all-MiniLM-L6-v2"  # 384-dim, small, fast, runs locally
BATCH_SIZE = 64                  # embed this many answers per batch
STATS_PREFIX = "AI_LOAD_STATS:"  # machine line for Hippocampus Commit AIs


def iter_answer_rows(records):
    """
    Yield one (source, conversation_id, title, created_at, question, answer)
    per assistant turn. Pairs each assistant answer with the user question
    that immediately preceded it (for metadata only).
    """
    for rec in records:
        source = rec.get("source", "")
        cid = rec.get("conversation_id", "")
        title = rec.get("title", "")
        created = rec.get("created_at", "")
        last_user = ""
        for turn in rec.get("turns", []):
            role = turn.get("role")
            text = (turn.get("text") or "").strip()
            if role == "user":
                last_user = text
            elif role == "assistant" and text:
                yield (source, cid, title, created, last_user, text)


def _note_insert(stats, source, created, answer):
    """Record a newly inserted Q&A for AI-load.log (count + latest pair)."""
    key = (source or "").strip().lower() or "unknown"
    st = stats.setdefault(key, {
        "inserted": 0,
        "last_created": "",
        "last_words": "(empty)",
        "_sort": "",
    })
    st["inserted"] += 1
    sk = ai_load_log._sort_key(created)
    # Prefer the chronologically latest pair; on ties keep the later insert.
    if sk >= st["_sort"]:
        st["last_created"] = created or ""
        st["last_words"] = ai_load_log.last_five_words(answer)
        st["_sort"] = sk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="normalized.json")
    ap.add_argument("--reset", action="store_true",
                    help="empty the memories table before loading")
    ap.add_argument("--log", default=None,
                    help="append load summary to this file (default: ./AI-load.log)")
    ap.add_argument("--no-log", action="store_true",
                    help="skip writing AI-load.log (Hippocampus may write it itself)")
    args = ap.parse_args()

    path = Path(args.file)
    if not path.exists():
        print(f"File not found: {path}")
        sys.exit(1)

    records = json.loads(path.read_text(encoding="utf-8"))
    rows = list(iter_answer_rows(records))
    print(f"Found {len(rows)} answer rows to embed "
          f"(from {len(records)} conversations).")

    if not rows:
        print("Nothing to embed.")
        print(STATS_PREFIX + json.dumps({}))
        return

    print(f"Loading model '{MODEL_NAME}' (first run downloads ~90MB)...")
    model = SentenceTransformer(MODEL_NAME)

    inserted, skipped = 0, 0
    per_source = {}
    with psycopg.connect(dbname=DB_NAME) as conn:
        with conn.cursor() as cur:
            if args.reset:
                cur.execute("TRUNCATE memories RESTART IDENTITY;")
                conn.commit()
                print("Table emptied (--reset).")

            # Process in batches so embedding is efficient and progress shows.
            for start in range(0, len(rows), BATCH_SIZE):
                batch = rows[start:start + BATCH_SIZE]
                answers = [r[5] for r in batch]
                # encode -> list of 384-float vectors
                vectors = model.encode(answers, show_progress_bar=False)

                for r, vec in zip(batch, vectors):
                    source, cid, title, created, question, answer = r
                    # pgvector accepts a string like '[0.1,0.2,...]'
                    vec_str = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
                    # MD5 fingerprint of the answer: fixed length, safe to index
                    answer_md5 = hashlib.md5(answer.encode("utf-8")).hexdigest()
                    try:
                        cur.execute(
                            """
                            INSERT INTO memories
                                (source, conversation_id, title, created_at,
                                 question, answer, answer_md5, answer_embedding)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (source, conversation_id, answer_md5)
                            DO NOTHING
                            """,
                            (source, cid, title, created, question,
                             answer, answer_md5, vec_str),
                        )
                        if cur.rowcount == 1:
                            inserted += 1
                            _note_insert(per_source, source, created, answer)
                        else:
                            skipped += 1
                        conn.commit()
                    except Exception as e:
                        print(f"  insert error: {e}")
                        conn.rollback()
                        skipped += 1

                done = min(start + BATCH_SIZE, len(rows))
                print(f"  embedded {done}/{len(rows)} "
                      f"(inserted {inserted}, skipped {skipped})")

    print(f"\nDone. Inserted {inserted}, skipped {skipped} "
          f"(skipped = duplicates already present).")

    # Strip internal sort keys before emitting / logging
    public = {
        k: {
            "inserted": v["inserted"],
            "last_created": v.get("last_created") or "",
            "last_words": v.get("last_words") or "(empty)",
        }
        for k, v in per_source.items()
        if v.get("inserted")
    }
    print(STATS_PREFIX + json.dumps(public, ensure_ascii=False))

    if not args.no_log and public:
        log_path = args.log or ai_load_log.default_log_path(path.parent.resolve())
        # Prefer project root when loading from AI_Json/normalized.json
        if path.parent.name.lower() in ("ai_json", "ai-json") and args.log is None:
            log_path = ai_load_log.default_log_path(path.parent.parent.resolve())
        block = ai_load_log.append_ai_load_log(log_path, public)
        if block:
            print(f"Appended load summary → {log_path}")


if __name__ == "__main__":
    main()
