#!/usr/bin/env python3
"""
chunk_memories.py
Paragraph-level chunking for System A (the semantic store) of the Hippocampus.

WHAT IT DOES
    Reads every answer in `memories`, splits it into paragraph-sized chunks,
    embeds each chunk with all-MiniLM-L6-v2 (384-dim, local), and writes one
    row per chunk into `chunks`. `memories` is NEVER modified -- it stays the
    source of record. `chunks` is a derived projection you can drop and rebuild.

WHY
    Today one answer = one vector. Mean-pooling a long answer averages the whole
    thing, so a relevant point buried in a long answer gets diluted and ranks too
    low. One vector per paragraph fixes that: each vector
    represents one tight span and matches at full strength. On a hit, resolve the
    chunk back to its parent (parent_id) to recover the full answer for context.

RUN ORDER  (verify-then-commit, same discipline as the labs load)
    python chunk_memories.py --dry-run    # split REAL data, print stats+samples, NO writes
    python chunk_memories.py --rebuild    # TRUNCATE chunks, then full build
    python chunk_memories.py              # incremental: only parents with no chunks yet

Look at --dry-run output FIRST. Tune MIN_CHARS / MAX_TOKENS below until the chunk
breakdown looks right on your data, THEN do the real build.
"""

import argparse
import os
import re
import statistics
import albert_settings

# ----------------------------------------------------------------------------
# CONFIG
#   Names verified against load_memories.py where possible.
#   STILL UNVERIFIED: the memories PRIMARY KEY column name. load_memories.py
#   never names it -- it's auto-generated, and TRUNCATE ... RESTART IDENTITY
#   doesn't reveal it. `id` is the assumption. Confirm with `\d memories` and
#   fix MEM_ID here + the FK line in chunks_schema.sql if it differs.
# ----------------------------------------------------------------------------
DB_NAME = albert_settings.hippo_db()
MODEL_NAME = "all-MiniLM-L6-v2"     # 384-dim, local; the same model memories used
EMBED_DIM  = 384

MEM_TABLE = "memories"   # source table
MEM_ID    = "id"         # PRIMARY KEY -> chunks.parent_id   (UNVERIFIED -- see above)
MEM_TEXT  = "answer"     # prose column to chunk             (VERIFIED: load_memories.py)
# memories stores its vector in `answer_embedding` (that's for retrieve.py, not here).
# memories embeddings are NOT normalized -- we match that in flush_batch below.

# Splitting knobs (tune from the dry-run)
MIN_CHARS  = 40    # paragraphs shorter than this merge forward into the next, so
                   # 'Yes.' or a bare heading doesn't become its own noisy vector
MAX_TOKENS = 256   # all-MiniLM-L6-v2 truncates past ~256 wordpieces. Paragraphs
                   # longer than this are sub-split on sentence boundaries so the
                   # tail isn't silently dropped -- which would re-introduce the
                   # very dilution problem chunking exists to fix.

PARENT_BATCH = 200   # parents processed per embed+commit cycle (progress + memory)
EMBED_BATCH  = 64    # texts per model.encode() call

# ----------------------------------------------------------------------------
# Paragraph splitting  (pure stdlib -- importable and testable without a DB/model)
# ----------------------------------------------------------------------------
_PARA = re.compile(r"\n\s*\n+")        # one or more blank lines separate paragraphs
_WS   = re.compile(r"\s+")
_SENT = re.compile(r"(?<=[.!?])\s+")   # rough sentence boundary; used ONLY for overflow


def split_paragraphs(text: str) -> list[str]:
    """Blank-line-separated blocks -> cleaned paragraphs. Intra-block single
    newlines are collapsed to spaces; empty blocks dropped."""
    if not text:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for block in _PARA.split(text):
        block = _WS.sub(" ", block).strip()
        if block:
            out.append(block)
    return out


def merge_short(paras: list[str], min_chars: int) -> list[str]:
    """Fold trivially short paragraphs forward into the next (and a trailing short
    one backward), so tiny fragments don't get their own vector."""
    if not paras:
        return []
    merged, buf = [], ""
    for p in paras:
        buf = (buf + " " + p).strip() if buf else p
        if len(buf) >= min_chars:
            merged.append(buf)
            buf = ""
    if buf:                       # leftover short tail
        if merged:
            merged[-1] = merged[-1] + " " + buf
        else:
            merged.append(buf)
    return merged


def split_long(para: str, count_tokens, max_tokens: int) -> list[str]:
    """If a paragraph exceeds the model window, split on sentence boundaries into
    pieces that each fit. Only fires on genuinely long paragraphs."""
    if count_tokens(para) <= max_tokens:
        return [para]
    pieces, cur = [], ""
    for sent in _SENT.split(para):
        cand = (cur + " " + sent).strip() if cur else sent
        if cur and count_tokens(cand) > max_tokens:
            pieces.append(cur)
            cur = sent
        else:
            cur = cand
    if cur:
        pieces.append(cur)
    # A single monster sentence can still exceed the window; the model will
    # truncate that residue. Unavoidable without hard token slicing, and rare.
    return pieces


def chunk_answer(text: str, count_tokens) -> list[str]:
    """Full pipeline: paragraphs -> merge shorts -> split longs -> ordered chunks."""
    out = []
    for p in merge_short(split_paragraphs(text), MIN_CHARS):
        out.extend(split_long(p, count_tokens, MAX_TOKENS))
    return out


# ----------------------------------------------------------------------------
# Model
# ----------------------------------------------------------------------------
def load_model():
    """Returns (model, count_tokens). count_tokens uses the model's OWN tokenizer
    so the token measurement matches exactly what encode() will see.

    GUARD: aborts loudly if the model's output dimension doesn't match EMBED_DIM
    (and therefore the chunks.chunk_embedding vector(N) column). This turns a
    future model swap from a cryptic insert failure into a clear instruction."""
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL_NAME)

    actual_dim = (getattr(model, "get_embedding_dimension", None)
                  or model.get_sentence_embedding_dimension)()
    if actual_dim != EMBED_DIM:
        raise SystemExit(
            f"\nDIMENSION MISMATCH -- aborting before any DB writes.\n"
            f"  model '{MODEL_NAME}' outputs {actual_dim}-dim vectors,\n"
            f"  but EMBED_DIM = {EMBED_DIM} and chunks.chunk_embedding is vector({EMBED_DIM}).\n"
            f"  To switch models cleanly:\n"
            f"    1. set EMBED_DIM = {actual_dim} at the top of this script\n"
            f"    2. recreate the column at vector({actual_dim}) (edit chunks_schema.sql,\n"
            f"       DROP TABLE chunks, re-run the schema -- this also drops the index)\n"
            f"    3. python3 {os.path.basename(__file__)} --rebuild, then rebuild the index\n"
            f"    4. do the SAME for load_memories.py / the memories table\n"
        )

    def count_tokens(s: str) -> int:
        return len(model.tokenizer.encode(s, add_special_tokens=True))

    return model, count_tokens


# ----------------------------------------------------------------------------
# DB
# ----------------------------------------------------------------------------
def vec_literal(vec):
    """pgvector text form '[0.1,0.2,...]' -- same 6-dp format load_memories.py uses,
    inserted as a plain string so no `pgvector` python package is required."""
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def fetch_parents(conn, incremental: bool):
    sql = f"SELECT {MEM_ID}, {MEM_TEXT} FROM {MEM_TABLE}"
    if incremental:
        sql += " WHERE " + MEM_ID + " NOT IN (SELECT DISTINCT parent_id FROM chunks)"
    sql += f" ORDER BY {MEM_ID}"
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


def flush_batch(conn, model, batch):
    """batch = list of (parent_id, [chunk_text, ...]). Embeds all chunks in the
    batch in one encode() call, then inserts. Commits once."""
    texts, index = [], []          # index[i] = (parent_id, position) for texts[i]
    for pid, chunks in batch:
        for pos, c in enumerate(chunks):
            texts.append(c)
            index.append((pid, pos))
    if not texts:
        return 0

    embs = model.encode(
        texts, batch_size=EMBED_BATCH,
        show_progress_bar=False,       # NO normalize_embeddings -- matches load_memories.py
    )
    # Insert each vector as a pgvector text literal, exactly like load_memories.py.
    params = [(pid, pos, txt, vec_literal(emb))
              for (pid, pos), txt, emb in zip(index, texts, embs)]

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO chunks (parent_id, position, chunk_text, chunk_embedding) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (parent_id, position) DO NOTHING",
            params,
        )
    conn.commit()
    return len(params)


# ----------------------------------------------------------------------------
# Modes
# ----------------------------------------------------------------------------
def do_dry_run():
    import psycopg
    model, count_tokens = load_model()

    with psycopg.connect(dbname=DB_NAME) as conn:
        rows = fetch_parents(conn, incremental=False)

    per_parent, tok_counts = [], []
    n_subsplit = n_empty = n_over = 0
    samples = []

    for pid, text in rows:
        chunks = []
        for p in merge_short(split_paragraphs(text or ""), MIN_CHARS):
            sub = split_long(p, count_tokens, MAX_TOKENS)
            if len(sub) > 1:
                n_subsplit += 1
            chunks.extend(sub)
        if not chunks:
            n_empty += 1
        per_parent.append(len(chunks))
        for c in chunks:
            t = count_tokens(c)
            tok_counts.append(t)
            if t > MAX_TOKENS:
                n_over += 1
        if len(samples) < 5 and len(chunks) >= 2:
            samples.append((pid, chunks))

    def stats(xs):
        return (min(xs), int(statistics.median(xs)), round(statistics.mean(xs), 1), max(xs))

    print("\n=== DRY RUN (no writes) ===")
    print(f"parents (answers) scanned : {len(rows)}")
    print(f"parents producing 0 chunks: {n_empty}")
    print(f"total chunks that WOULD be written: {sum(per_parent)}")
    if per_parent:
        lo, md, mn, hi = stats(per_parent)
        print(f"chunks per parent  min/median/mean/max : {lo} / {md} / {mn} / {hi}")
    if tok_counts:
        lo, md, mn, hi = stats(tok_counts)
        print(f"tokens per chunk   min/median/mean/max : {lo} / {md} / {mn} / {hi}")
    print(f"paragraphs sub-split for length : {n_subsplit}")
    print(f"chunks STILL over {MAX_TOKENS} tokens (monster sentences) : {n_over}")

    print("\n--- sample breakdowns ---")
    for pid, chunks in samples:
        print(f"\nmemories.{MEM_ID} = {pid}  ->  {len(chunks)} chunks")
        for i, c in enumerate(chunks):
            preview = c if len(c) <= 110 else c[:107] + "..."
            print(f"  [{i}] ({count_tokens(c)} tok) {preview}")
    print()


def do_build(rebuild: bool):
    import psycopg

    model, count_tokens = load_model()

    with psycopg.connect(dbname=DB_NAME) as conn:
        if rebuild:
            with conn.cursor() as cur:
                cur.execute("TRUNCATE chunks RESTART IDENTITY")
            conn.commit()
            print("chunks TRUNCATEd.")

        rows = fetch_parents(conn, incremental=not rebuild)
        print(f"{len(rows)} parent answers to process "
              f"({'rebuild' if rebuild else 'incremental'}).")

        total = 0
        batch = []
        for i, (pid, text) in enumerate(rows, 1):
            chunks = chunk_answer(text or "", count_tokens)
            if chunks:
                batch.append((pid, chunks))
            if len(batch) >= PARENT_BATCH or i == len(rows):
                total += flush_batch(conn, model, batch)
                print(f"  {i}/{len(rows)} parents | {total} chunks written")
                batch = []

        print(f"Done. {total} chunks in `chunks`.")
        print("Now build the vector index (see chunks_schema.sql) and re-point retrieve.py.")


def main():
    ap = argparse.ArgumentParser(description="Paragraph-level chunking for System A.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true",
                   help="split + print stats/samples only, no embedding, no writes")
    g.add_argument("--rebuild", action="store_true",
                   help="TRUNCATE chunks then full (re)build")
    args = ap.parse_args()

    if args.dry_run:
        do_dry_run()
    else:
        do_build(rebuild=args.rebuild)


if __name__ == "__main__":
    main()
