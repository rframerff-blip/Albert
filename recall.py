#!/usr/bin/env python3
"""
retrieve.py
Chunk-level semantic retrieval over System A (the Hippocampus semantic store).

WHAT IT DOES
    1. Embeds your query with all-MiniLM-L6-v2 (same model, same un-normalized
       settings the corpus was embedded with -- so query and chunks share a space).
    2. Cosine KNN against chunks.chunk_embedding, accelerated by the HNSW index
       (vector_cosine_ops -> the `<=>` operator).
    3. De-dups: when several chunks of ONE answer rank highly, keeps only that
       answer's closest chunk, so one long answer can't flood the results.
    4. Resolves each surviving chunk back to its parent answer (memories) and
       shows the matched span plus parent metadata for context.

WHY CHUNK-LEVEL
    The old answer-level retrieval embedded a whole answer into one vector, so a
    point buried in a long answer got diluted and ranked too low. Searching
    paragraph chunks lets the matching span score at full
    strength; the parent is recovered only after the match, for display.

USAGE
    python3 retrieve.py "what did we discuss about garden soil"
    python3 retrieve.py -k 10 "python async patterns"
    python3 retrieve.py --source grok "sourdough hydration tips"
    python3 retrieve.py --full "home network backup plan"  # also dump full answers
    python3 retrieve.py                                     # interactive REPL
"""

import os
import argparse
import albert_settings

DB_NAME = albert_settings.hippo_db()
MODEL_NAME = "all-MiniLM-L6-v2"
EMBED_DIM  = 384


def vec_literal(vec):
    """pgvector text form '[0.1,0.2,...]' -- same format the loaders use."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def load_model():
    """Load the embedder; abort loudly if its width != the column's vector(N)."""
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)
    d = (getattr(model, "get_embedding_dimension", None)
         or model.get_sentence_embedding_dimension)()
    if d != EMBED_DIM:
        raise SystemExit(
            f"\nDIMENSION MISMATCH: model '{MODEL_NAME}' is {d}-dim but "
            f"chunk_embedding is vector({EMBED_DIM}). Re-embed/re-type before querying.\n"
        )
    return model


def search(conn, model, query, k=5, source=None, min_sim=None, max_per_convo=None):
    """Return up to k results, one per distinct parent answer, closest first.
    Optional filters:
      min_sim        drop anything below this cosine similarity (1 - distance)
      max_per_convo  allow at most this many results from one conversation_id
    Each result is a dict row with the matched chunk + parent metadata."""
    # Embed the query un-normalized (matches the corpus). Cosine ignores
    # magnitude, so the comparison is consistent either way.
    qlit = vec_literal(model.encode([query])[0])

    # Over-fetch a candidate pool of chunks, then collapse in Python. Pool > k
    # because top chunks share parents; diversifying by conversation needs even
    # more candidates. At ~36k chunks an exact scan would also be fine -- this
    # uses the HNSW index instead.
    pool = max(50, k * 10)
    if max_per_convo is not None:
        pool = max(pool, k * 20)
    ef = min(1000, max(64, pool * 2))        # HNSW search breadth; >= the LIMIT

    where  = "WHERE m.source = %s" if source else ""
    params = [qlit]                          # SELECT distance literal
    if source:
        params.append(source)
    params += [qlit, pool]                   # ORDER BY literal, LIMIT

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

    out, seen_parent, convo_count = [], set(), {}
    for r in rows:                           # rows are distance-ascending
        sim = 1.0 - float(r["distance"])
        if min_sim is not None and sim < min_sim:
            break                            # ascending distance -> all later are lower
        if r["parent_id"] in seen_parent:
            continue
        cid = r["conversation_id"]
        if max_per_convo is not None and convo_count.get(cid, 0) >= max_per_convo:
            continue
        seen_parent.add(r["parent_id"])
        convo_count[cid] = convo_count.get(cid, 0) + 1
        out.append(r)
        if len(out) >= k:
            break
    return out


# ----------------------------------------------------------------------------
# Display
# ----------------------------------------------------------------------------
def _indent(text, pad="      "):
    return "\n".join(pad + line for line in text.splitlines()) or (pad + text)


def _short(text, n=160):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "..."


def show(results, query, show_full):
    print(f'\nQuery: "{query}"')
    print("=" * 70)
    if not results:
        print("No matches.")
        return
    for i, r in enumerate(results, 1):
        sim = 1.0 - float(r["distance"])     # cosine distance -> similarity
        title = r["title"] or "(untitled)"
        when  = r["created_at"] or ""
        print(f"\n[{i}] sim={sim:.3f}  {r['source']}  |  {title}  |  {when}")
        print(f"    matched chunk (paragraph #{r['position']}):")
        print(_indent(r["chunk_text"]))
        if r["question"]:
            print(f"    \u21b3 preceding question: {_short(r['question'])}")
        if show_full:
            print("    full parent answer:")
            print(_indent(r["answer"]))
    print()


def run(conn, model, q, args):
    results = search(conn, model, q, args.top, args.source,
                     args.min_sim, args.max_per_convo)
    active = []
    if args.min_sim is not None:
        active.append(f"min_sim={args.min_sim}")
    if args.max_per_convo is not None:
        active.append(f"max_per_convo={args.max_per_convo}")
    if active:
        print(f"(filters: {', '.join(active)})")
    show(results, q, args.full)


def main():
    ap = argparse.ArgumentParser(description="Chunk-level semantic retrieval over System A.")
    ap.add_argument("query", nargs="*", help="search text; omit for interactive mode")
    ap.add_argument("-k", "--top", type=int, default=5, help="distinct answers to return")
    ap.add_argument("--source", help="restrict to one source (e.g. claude, gemini, grok)")
    ap.add_argument("--min-sim", type=float, default=None,
                    help="drop results below this cosine similarity, e.g. 0.42")
    ap.add_argument("--max-per-convo", type=int, default=None,
                    help="cap results from any single conversation, e.g. 2")
    ap.add_argument("--full", action="store_true", help="also print the full parent answer")
    args = ap.parse_args()

    import psycopg
    from psycopg.rows import dict_row

    model = load_model()
    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        if args.query:
            run(conn, model, " ".join(args.query), args)
        else:
            print("Interactive retrieval. Blank line or Ctrl-D to quit.")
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
