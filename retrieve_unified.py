#!/usr/bin/env python3
"""
retrieve_unified.py
Unified semantic retrieval across BOTH stores of the Hippocampus:
  System A -- conversation chunks (chunks.chunk_embedding -> parent answer)
  System B -- lab reports        (lab_reports.summary_embedding -> discrete values)

HOW IT MERGES
    Both stores were embedded with the same model and the same un-normalized
    settings, so their cosine similarities live in ONE comparable space. The
    query is embedded once, each store is searched for its best matches, the two
    result sets are merged by similarity, and the top k overall are returned.
    Memory hits resolve to their parent answer; lab hits resolve to the report
    PLUS its discrete lab_results rows -- the impression AND the numbers.

    Note: cross-store score calibration is approximate -- short lab summaries and
    long conversation paragraphs can sit at slightly different similarity bands
    for the same query. Good enough for v1; a reranker is the later refinement.

USAGE
    python3 retrieve_unified.py "my cholesterol trend"
    python3 retrieve_unified.py -k 8 "garden soil"
    python3 retrieve_unified.py --only labs "lipid panel"
    python3 retrieve_unified.py --only memories --max-per-convo 2 "python async"
    python3 retrieve_unified.py --min-sim 0.42 "home network"
    python3 retrieve_unified.py --full "cholesterol"
    python3 retrieve_unified.py                       # interactive REPL
"""

import os
import argparse
import albert_settings

DB_NAME = albert_settings.hippo_db()
MODEL_NAME = "all-MiniLM-L6-v2"
EMBED_DIM  = 384


def vec_literal(vec):
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def load_model():
    """Load the embedder; abort if its width != the vector(N) columns. Uses the
    new get_embedding_dimension when present, else the deprecated old name."""
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)
    getdim = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
    d = getdim()
    if d != EMBED_DIM:
        raise SystemExit(
            f"\nDIMENSION MISMATCH: model '{MODEL_NAME}' is {d}-dim but the "
            f"embedding columns are vector({EMBED_DIM}). Re-embed/re-type first.\n"
        )
    return model


# ----------------------------------------------------------------------------
# System A -- conversation chunks
# ----------------------------------------------------------------------------
def search_memories(conn, qlit, k, source, min_sim, max_per_convo):
    pool = max(50, k * 10)
    if max_per_convo is not None:
        pool = max(pool, k * 20)
    ef = min(1000, max(64, pool * 2))

    where  = "WHERE m.source = %s" if source else ""
    params = [qlit]
    if source:
        params.append(source)
    params += [qlit, pool]

    sql = f"""
        SELECT c.parent_id, c.position, c.chunk_text,
               (c.chunk_embedding <=> %s::vector) AS distance,
               m.source, m.conversation_id, m.title, m.created_at, m.question, m.answer
        FROM   chunks c
        JOIN   memories m ON m.id = c.parent_id
        {where}
        ORDER  BY c.chunk_embedding <=> %s::vector
        LIMIT  %s
    """
    with conn.cursor() as cur:
        cur.execute(f"SET hnsw.ef_search = {ef};")
        cur.execute(sql, params)
        rows = cur.fetchall()

    out, seen, cc = [], set(), {}
    for r in rows:
        sim = 1.0 - float(r["distance"])
        if min_sim is not None and sim < min_sim:
            break
        if r["parent_id"] in seen:
            continue
        cid = r["conversation_id"]
        if max_per_convo is not None and cc.get(cid, 0) >= max_per_convo:
            continue
        seen.add(r["parent_id"])
        cc[cid] = cc.get(cid, 0) + 1
        out.append({"kind": "memory", "sim": sim, **r})
        if len(out) >= k:
            break
    return out


# ----------------------------------------------------------------------------
# System B -- lab reports
# ----------------------------------------------------------------------------
def search_labs(conn, qlit, k, min_sim):
    sql = """
        SELECT id, facility, panel_category, test_date, report_date, summary,
               (summary_embedding <=> %s::vector) AS distance
        FROM   lab_reports
        WHERE  summary_embedding IS NOT NULL
        ORDER  BY summary_embedding <=> %s::vector
        LIMIT  %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, [qlit, qlit, k])
        rows = cur.fetchall()

    out = []
    for r in rows:
        sim = 1.0 - float(r["distance"])
        if min_sim is not None and sim < min_sim:
            continue
        out.append({"kind": "lab", "sim": sim, **r})
    return out


def hydrate_lab_values(conn, hits):
    """Attach lab_results rows to each lab hit (one query for all surviving reports)."""
    ids = [h["id"] for h in hits if h["kind"] == "lab"]
    if not ids:
        return
    with conn.cursor() as cur:
        cur.execute(
            """SELECT report_id, test_name, value_text, value_num, unit, ref_range, flag
               FROM   lab_results
               WHERE  report_id = ANY(%s)
               ORDER  BY report_id, id""",
            [ids],
        )
        rows = cur.fetchall()
    by_report = {}
    for r in rows:
        by_report.setdefault(r["report_id"], []).append(r)
    for h in hits:
        if h["kind"] == "lab":
            h["values"] = by_report.get(h["id"], [])


# ----------------------------------------------------------------------------
# Merge
# ----------------------------------------------------------------------------
def unified_search(conn, model, query, k=5, source=None, min_sim=None,
                   max_per_convo=None, only="both"):
    qlit = vec_literal(model.encode([query])[0])
    hits = []
    if only in ("both", "memories"):
        hits += search_memories(conn, qlit, k, source, min_sim, max_per_convo)
    if only in ("both", "labs"):
        hits += search_labs(conn, qlit, k, min_sim)
    hits.sort(key=lambda h: h["sim"], reverse=True)
    hits = hits[:k]
    hydrate_lab_values(conn, hits)
    return hits


# ----------------------------------------------------------------------------
# Display
# ----------------------------------------------------------------------------
def _indent(text, pad="      "):
    return "\n".join(pad + line for line in text.splitlines()) or (pad + text)


def _short(text, n=160):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "..."


def show(hits, query, show_full):
    print(f'\nQuery: "{query}"')
    print("=" * 70)
    if not hits:
        print("No matches.")
        return
    for i, h in enumerate(hits, 1):
        if h["kind"] == "memory":
            title = h["title"] or "(untitled)"
            print(f"\n[{i}] sim={h['sim']:.3f}  MEMORY  {h['source']} | {title} | {h['created_at'] or ''}")
            print(f"    matched chunk (paragraph #{h['position']}):")
            print(_indent(h["chunk_text"]))
            if h["question"]:
                print(f"    \u21b3 preceding question: {_short(h['question'])}")
            if show_full:
                print("    full parent answer:")
                print(_indent(h["answer"]))
        else:  # lab
            print(f"\n[{i}] sim={h['sim']:.3f}  LAB  {h['panel_category']} | {h['facility']} | {h['test_date'] or ''}")
            if h.get("summary"):
                print(_indent(h["summary"]))
            vals = h.get("values", [])
            if vals:
                print(f"    values ({len(vals)}):")
                for v in vals:
                    unit = f" {v['unit']}" if v.get("unit") else ""
                    rng  = f"  (ref {v['ref_range']})" if v.get("ref_range") else ""
                    flag = f"  [{v['flag']}]" if v.get("flag") else ""
                    print(f"      {v['test_name']}: {v['value_text']}{unit}{rng}{flag}")
    print()


def run(conn, model, q, args):
    hits = unified_search(conn, model, q, args.top, args.source,
                          args.min_sim, args.max_per_convo, args.only)
    active = [f"only={args.only}"] if args.only != "both" else []
    if args.min_sim is not None:
        active.append(f"min_sim={args.min_sim}")
    if args.max_per_convo is not None:
        active.append(f"max_per_convo={args.max_per_convo}")
    if args.source:
        active.append(f"source={args.source}")
    if active:
        print(f"(filters: {', '.join(active)})")
    show(hits, q, args.full)


def main():
    ap = argparse.ArgumentParser(description="Unified retrieval over System A + System B.")
    ap.add_argument("query", nargs="*", help="search text; omit for interactive mode")
    ap.add_argument("-k", "--top", type=int, default=5, help="total results to return")
    ap.add_argument("--only", choices=["both", "memories", "labs"], default="both",
                    help="restrict to one store (default: both)")
    ap.add_argument("--source", help="memory store: restrict to one source (claude/gemini/grok)")
    ap.add_argument("--min-sim", type=float, default=None,
                    help="drop results below this cosine similarity")
    ap.add_argument("--max-per-convo", type=int, default=None,
                    help="memory store: cap results from one conversation")
    ap.add_argument("--full", action="store_true", help="memory hits: print the full parent answer")
    args = ap.parse_args()

    import psycopg
    from psycopg.rows import dict_row

    model = load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        if args.query:
            run(conn, model, " ".join(args.query), args)
        else:
            print("Unified retrieval. Blank line or Ctrl-D to quit.")
            while True:
                try:
                    q = input("\nquery> ").strip()
                except EOFError:
                    print()
                    break
                if not q:
                    break
                run(conn, model, q, args)


if __name__ == "__main__":
    main()
