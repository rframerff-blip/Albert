#!/usr/bin/env python3
"""
embed_lab_summaries.py
Populate lab_reports.summary_embedding so System B (the relational lab store) can
participate in semantic search alongside System A (conversation chunks).

WHY
    System B is queryable today only by exact SQL. To let a single semantic query
    surface BOTH "that chat about my cholesterol" and "the actual lipid panel",
    each lab report's text impression needs a vector in the SAME space as the
    conversation chunks -- same model, same un-normalized settings.

WHAT IT EMBEDS
    A composed string per report: a context line (panel category | facility |
    date) + the report's `summary`, falling back to `narrative` if summary is
    empty. The context line gives the vector handles like the panel name and date
    that the free-text summary may not itself contain. Edit compose_text() to
    change what gets embedded.

RUN ORDER (verify-then-commit)
    python3 embed_lab_summaries.py --dry-run   # show composed text + stats, NO writes
    python3 embed_lab_summaries.py             # embed reports missing an embedding
    python3 embed_lab_summaries.py --rebuild   # re-embed ALL reports

NOTE: no vector index is created -- at ~19 reports an exact scan is instant. Add
an HNSW index on summary_embedding only if the lab corpus grows large.
"""

import argparse
import os
import statistics
import albert_settings

DB_NAME = albert_settings.hippo_db()
MODEL_NAME = "all-MiniLM-L6-v2"
EMBED_DIM  = 384


def vec_literal(vec):
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def compose_text(r):
    """Build the string to embed for one report row (dict). Prefers the concise
    `summary`; falls back to `narrative`. Prepends a context line so the panel
    name / facility / date become part of the vector. Returns None if no text."""
    body = (r.get("summary") or "").strip() or (r.get("narrative") or "").strip()
    if not body:
        return None
    bits = [r.get("panel_category") or ""]
    if r.get("facility"):
        bits.append(r["facility"])
    if r.get("test_date"):
        bits.append(str(r["test_date"]))
    context = " | ".join(b for b in bits if b)
    return f"{context}\n{body}" if context else body


def load_model():
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)
    d = (getattr(model, "get_embedding_dimension", None)
         or model.get_sentence_embedding_dimension)()
    if d != EMBED_DIM:
        raise SystemExit(
            f"\nDIMENSION MISMATCH: model '{MODEL_NAME}' is {d}-dim but "
            f"summary_embedding is vector({EMBED_DIM}).\n"
        )

    def count_tokens(s):
        return len(model.tokenizer.encode(s, add_special_tokens=True))

    return model, count_tokens


def fetch_reports(conn, only_missing):
    sql = ("SELECT id, facility, panel_category, test_date, narrative, summary "
           "FROM lab_reports")
    if only_missing:
        sql += " WHERE summary_embedding IS NULL"
    sql += " ORDER BY id"
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def do_dry_run():
    import psycopg
    from psycopg.rows import dict_row
    model, count_tokens = load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        rows = fetch_reports(conn, only_missing=False)

    have_summary = have_narr_only = have_neither = 0
    toks, samples = [], []
    for r in rows:
        s = (r["summary"] or "").strip()
        n = (r["narrative"] or "").strip()
        if s:
            have_summary += 1
        elif n:
            have_narr_only += 1
        else:
            have_neither += 1
        txt = compose_text(r)
        if txt:
            toks.append(count_tokens(txt))
            if len(samples) < 3:
                samples.append((r["id"], r["panel_category"], txt))

    print("\n=== DRY RUN (no writes) ===")
    print(f"reports total                 : {len(rows)}")
    print(f"  with summary text           : {have_summary}")
    print(f"  narrative only (fallback)   : {have_narr_only}")
    print(f"  no text -> SKIPPED          : {have_neither}")
    if toks:
        over = sum(1 for t in toks if t > 256)
        print(f"composed tokens min/med/mean/max : "
              f"{min(toks)} / {int(statistics.median(toks))} / "
              f"{round(statistics.mean(toks), 1)} / {max(toks)}")
        print(f"composed texts over 256 tokens (will truncate) : {over}")
    print("\n--- sample composed texts ---")
    for rid, cat, txt in samples:
        preview = txt if len(txt) <= 240 else txt[:237] + "..."
        print(f"\nlab_reports.id={rid}  [{cat}]\n{preview}")
    print()


def do_embed(rebuild):
    import psycopg
    from psycopg.rows import dict_row
    model, _ = load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        rows = fetch_reports(conn, only_missing=not rebuild)
        targets = [(r["id"], compose_text(r)) for r in rows]
        targets = [(rid, txt) for rid, txt in targets if txt]
        skipped = len(rows) - len(targets)
        if not targets:
            print(f"Nothing to embed ({skipped} reports have no text).")
            return
        embs = model.encode([t for _, t in targets], show_progress_bar=False)  # un-normalized
        with conn.cursor() as cur:
            for (rid, _), emb in zip(targets, embs):
                cur.execute(
                    "UPDATE lab_reports SET summary_embedding = %s::vector WHERE id = %s",
                    (vec_literal(emb), rid),
                )
        conn.commit()
    tail = f", skipped {skipped} with no text" if skipped else ""
    print(f"Embedded {len(targets)} report summaries{tail}.")


def main():
    ap = argparse.ArgumentParser(description="Embed lab_reports summaries into summary_embedding.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="show composed text + stats, no writes")
    g.add_argument("--rebuild", action="store_true", help="re-embed ALL reports, not just missing")
    args = ap.parse_args()
    if args.dry_run:
        do_dry_run()
    else:
        do_embed(rebuild=args.rebuild)


if __name__ == "__main__":
    main()
