#!/usr/bin/env python3
"""
lab_reconcile.py -- clean up and re-link committed lab records.

WHY THIS EXISTS
    A batch of report photos was loaded without the canonical rename, so many
    lab_reports rows have a NULL source_image. Worse, reprocessing the same photo
    later inserted a SECOND row instead of updating the first: the dedup constraint
    is on (facility, panel_category, test_date, sample_id), and canonicalization
    drifted between runs (e.g. panel_category "chemistry" -> "CLINICALCHEMISTRY",
    facility "Sample Clinic" -> "Sample Medical Center"), so
    ON CONFLICT never fired. The result is duplicate report rows -- one with an
    image, one without -- for the same physical document.

    This tool does two jobs, each a separate subcommand, each report-first and
    only mutating under an explicit --apply (with a pg_dump backup taken first):

      dedup   Find duplicate lab_reports rows for the SAME document, merge them
              onto one survivor (keeping the richer/cleaner row and copying the
              image onto it), and delete the extras. Their lab_results cascade.

      link    Given renamed drafts produced by lab_extract (JSON in Lab_Reports_Out),
              match each to a surviving row and set its source_image (the fix for
              the NULL-image rows), flag re-shoots of already-linked reports, and
              list genuinely new reports for the verify gate.

DESIGN ALIGNMENT (see DESIGN_DECISIONS.md)
    * The dedup KEY is a human judgment (§8, §10). So this proposes; you approve.
      High-confidence groups (same real accession + overlapping result sets) apply
      by default; anything weaker (synthetic sample id, or a merge that would DROP
      result rows the survivor lacks) is held back as REVIEW unless you pass --force.
    * The verify gate (§3) still governs NEW reports: link never auto-inserts unless
      you pass --load-new, and even then it routes through load_labs' normal path.
    * value_text stays the source of truth; this tool never edits result values.

USAGE
    python3 lab_reconcile.py dedup                 # report only, no writes
    python3 lab_reconcile.py dedup --apply         # backup, then merge high-confidence
    python3 lab_reconcile.py dedup --apply --force # also apply REVIEW groups

    python3 lab_reconcile.py link                  # report only (reads Lab_Reports_Out)
    python3 lab_reconcile.py link --apply          # set source_image on matched rows
    python3 lab_reconcile.py link --apply --load-new   # also load unmatched via load_labs

    Shared db flags: --db (default albert) --user --host --pgport
"""

import argparse
import datetime
import glob
import json
import os
import re
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row

import lab_extract          # reuse: canon_facility, canonical_name, copy_to_photo_store
import load_labs            # reuse: do_load (verify-gate insert path)
import albert_settings

CFG = {"db": albert_settings.hippo_db(), "user": None, "host": None, "pgport": None}

# Controlled vocabulary for panel_category (from lab_schema.sql). A row whose panel
# is one of these is "clean"; a row carrying raw OCR header text ("CLINICALCHEMISTRY")
# is not -- used only as a tie-breaker when choosing which duplicate to keep.
CONTROLLED_PANELS = {"chemistry", "hematology", "lipid", "urinalysis",
                     "imaging", "serology", "hormone", "electrolytes"}

# Fold a panel_category (clean OR raw OCR) to a coarse family, so "chemistry" and
# "Clinical Chemistry" and "CLINICALCHEMISTRY" all read as one thing. Substring match,
# first hit wins; order matters (specific before generic).
_PANEL_FAMILY = [
    ("hemat", "hematology"), ("cbc", "hematology"),
    ("chem", "chemistry"),
    ("lipid", "lipid"),
    ("urin", "urinalysis"), ("uranaly", "urinalysis"),
    ("microscopy", "urinalysis"),
    ("electro", "electrolytes"),
    ("serolog", "serology"), ("immun", "serology"),
    ("typhi", "serology"), ("dengue", "serology"),
    ("imag", "imaging"), ("x-ray", "imaging"), ("xray", "imaging"),
    ("ultra", "imaging"), ("ecg", "imaging"), ("echo", "imaging"),
    ("hormone", "hormone"), ("pellet", "hormone"),
    ("endocr", "hormone"), ("testoster", "hormone"),
]

# A "real" lab accession: optional short prefix then >= 4 digits (10002345, AB001234,
# 0000123456). A suffix we appended by hand ("-chem", "-panel") is stripped so the
# reprocessed-without-suffix row buckets with it. Synthetic ids ("ecg-2026-01-15",
# "clinic-visit-...") do NOT match and fall back to facility+date grouping.
_ACCESSION_RE = re.compile(r"^([A-Za-z]{0,3}\d{4,})")


# ------------------------------------------------------------------ db plumbing
def connect():
    kw = {"dbname": CFG["db"], "row_factory": dict_row}
    if CFG["user"]:
        kw["user"] = CFG["user"]
    if CFG["host"]:
        kw["host"] = CFG["host"]
    if CFG["pgport"]:
        kw["port"] = CFG["pgport"]
    return psycopg.connect(**kw)


def load_reports(cur):
    """Every lab_reports row plus the set of (casefolded) test_names on it."""
    cur.execute("""SELECT id, facility, panel_category, test_date, report_date,
                          sample_id, ordering_physician, narrative, summary,
                          source_image
                     FROM lab_reports ORDER BY id""")
    reports = {r["id"]: r for r in cur.fetchall()}
    for r in reports.values():
        r["tests"] = set()
    cur.execute("SELECT report_id, test_name FROM lab_results")
    for row in cur.fetchall():
        rep = reports.get(row["report_id"])
        if rep is not None and row["test_name"]:
            rep["tests"].add(row["test_name"].strip().casefold())
    return list(reports.values())


# ------------------------------------------------------------------ identity helpers
def accession_key(sample_id):
    """Normalized accession, or None if the id is synthetic/blank."""
    m = _ACCESSION_RE.match((sample_id or "").strip())
    return m.group(1).casefold() if m else None


def panel_family(panel_category):
    low = (panel_category or "").casefold()
    for frag, fam in _PANEL_FAMILY:
        if frag in low:
            return fam
    return low or "other"


def facility_key(facility):
    return lab_extract.canon_facility(facility or "").strip().casefold()


def overlap_coef(a, b):
    """|A n B| / min(|A|,|B|) -- robust to different set sizes, so a 5-test reprocess
    of a 17-test report still reads as the same document (unlike Jaccard)."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def same_document(x, y):
    """Do two rows in one bucket describe the same physical report? Result-set overlap
    is the principled signal (chemistry tests vs hematology tests barely overlap even
    when they share an accession); panel family is the fallback for tiny/empty sets."""
    if x["tests"] and y["tests"]:
        if overlap_coef(x["tests"], y["tests"]) >= 0.5:
            return True
        # strong disagreement on a shared accession => different panels, same draw
        if overlap_coef(x["tests"], y["tests"]) <= 0.15:
            return False
    return panel_family(x["panel_category"]) == panel_family(y["panel_category"])


# ------------------------------------------------------------------ grouping
def build_buckets(reports):
    """Coarse buckets that MIGHT contain duplicates: by real accession, else by
    (facility, test_date). Rows with neither a real accession nor a date stand alone."""
    buckets = {}
    for r in reports:
        acc = accession_key(r["sample_id"])
        if acc:
            key = ("acc", acc)
        elif r["test_date"]:
            key = ("fd", facility_key(r["facility"]), str(r["test_date"]))
        else:
            key = ("solo", r["id"])
        buckets.setdefault(key, []).append(r)
    return buckets


def cluster(bucket_rows):
    """Split a bucket into clusters of same-document rows (greedy union)."""
    clusters = []
    for r in bucket_rows:
        placed = False
        for c in clusters:
            if any(same_document(r, other) for other in c):
                c.append(r)
                placed = True
                break
        if not placed:
            clusters.append([r])
    return clusters


def choose_survivor(group):
    """Pick the row to KEEP: most result rows (most data), then a clean controlled-vocab
    panel, then one that actually has a test_date, then the lowest id (oldest)."""
    def rank(r):
        return (len(r["tests"]),
                1 if (r["panel_category"] or "").strip().casefold() in CONTROLLED_PANELS else 0,
                1 if r["test_date"] else 0,
                -r["id"])
    return max(group, key=rank)


BACKFILL_FIELDS = ["test_date", "report_date", "sample_id", "ordering_physician",
                   "narrative", "summary", "source_image"]


def plan_group(group):
    """Turn a duplicate cluster into an actionable plan dict."""
    survivor = choose_survivor(group)
    losers = [r for r in group if r["id"] != survivor["id"]]

    # image: prefer the survivor's own; else adopt one from a loser that has it
    image_from = None
    if not survivor["source_image"]:
        for l in losers:
            if l["source_image"]:
                image_from = l
                break

    # safe metadata backfill: fill a survivor NULL from the single loser that has it
    backfill = {}
    for f in BACKFILL_FIELDS:
        if f == "source_image":
            continue
        if survivor.get(f):
            continue
        vals = [l[f] for l in losers if l.get(f)]
        if len(set(map(str, vals))) == 1 and vals:
            backfill[f] = vals[0]

    # would any loser's tests be lost (not present on the survivor)? => data loss risk
    lost = {}
    for l in losers:
        missing = l["tests"] - survivor["tests"]
        if missing:
            lost[l["id"]] = sorted(missing)

    bucket_synthetic = accession_key(survivor["sample_id"]) is None and \
        all(accession_key(l["sample_id"]) is None for l in losers)

    confidence = "HIGH"
    reasons = []
    if lost:
        confidence = "REVIEW"
        n = sum(len(v) for v in lost.values())
        reasons.append(f"duplicate has {n} test(s) not on the survivor; apply MIGRATES "
                       f"them to the survivor (no loss) -- tidy names later in lab_edit")
    if bucket_synthetic:
        confidence = "REVIEW"
        reasons.append("matched on facility+date (no real accession number)")

    return {
        "survivor": survivor,
        "losers": losers,
        "image_from": image_from,
        "backfill": backfill,
        "lost": lost,
        "confidence": confidence,
        "reasons": reasons,
    }


def find_dup_plans(reports):
    plans = []
    for _key, rows in build_buckets(reports).items():
        for c in cluster(rows):
            if len(c) > 1:
                plans.append(plan_group(c))
    plans.sort(key=lambda p: (p["confidence"] != "HIGH", str(p["survivor"]["test_date"])))
    return plans


# ------------------------------------------------------------------ dedup: report
def _r1(r):
    img = "img" if r["source_image"] else "   "
    return (f"    #{r['id']:<3} [{img}] {len(r['tests']):>2} tests  "
            f"{(r['panel_category'] or '?'):<34} {str(r['test_date'] or '(undated)'):<12} "
            f"sample={r['sample_id'] or '-'}")


def dedup_report(plans):
    if not plans:
        print("No duplicate report rows found.")
        return
    hi = sum(1 for p in plans if p["confidence"] == "HIGH")
    print(f"Found {len(plans)} duplicate group(s): {hi} HIGH, {len(plans)-hi} REVIEW.\n")
    for i, p in enumerate(plans, 1):
        s = p["survivor"]
        print(f"[{i}] {p['confidence']}  {s['facility']}  {panel_family(s['panel_category'])}")
        print(f"    KEEP  {_r1(s).strip()}")
        for l in p["losers"]:
            print(f"    DROP  {_r1(l).strip()}")
        if p["image_from"]:
            print(f"    -> copy source_image '{p['image_from']['source_image']}' onto #{s['id']}")
        if p["backfill"]:
            bits = ", ".join(f"{k}={v}" for k, v in p["backfill"].items())
            print(f"    -> backfill on #{s['id']}: {bits}")
        for lid, names in p["lost"].items():
            print(f"    -> migrate from #{lid} to #{s['id']}: {', '.join(names)}")
        for why in p["reasons"]:
            print(f"    note: {why}")
        print()
    print("Report only. Re-run with --apply to execute (a pg_dump backup is taken first).")


# ------------------------------------------------------------------ dedup: apply
def backup_db():
    os.makedirs("backups", exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.abspath(os.path.join("backups", f"{CFG['db']}_{stamp}.sql"))
    cmd = ["pg_dump", CFG["db"]]
    if CFG["user"]:
        cmd += ["-U", CFG["user"]]
    if CFG["host"]:
        cmd += ["-h", CFG["host"]]
    if CFG["pgport"]:
        cmd += ["-p", str(CFG["pgport"])]
    with open(path, "w") as fh:
        proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"pg_dump failed, nothing changed:\n{proc.stderr}")
    print(f"Backup written: {path}")
    return path


def dedup_apply(plans, force):
    todo = [p for p in plans if p["confidence"] == "HIGH" or force]
    held = [p for p in plans if p not in todo]
    if not todo:
        print("Nothing to apply (all groups are REVIEW; re-run with --force to include them).")
        if held:
            print(f"{len(held)} REVIEW group(s) held back.")
        return
    backup_db()
    merged = deleted = migrated = 0
    with connect() as conn:
        with conn.cursor() as cur:
            for p in todo:
                s = p["survivor"]
                sets, vals = [], []
                if p["image_from"]:
                    sets.append("source_image = %s")
                    vals.append(p["image_from"]["source_image"])
                for k, v in p["backfill"].items():
                    sets.append(f"{k} = %s")
                    vals.append(v)
                try:
                    if sets:
                        cur.execute(f"UPDATE lab_reports SET {', '.join(sets)} WHERE id = %s",
                                    vals + [s["id"]])
                    # move each loser's UNIQUE tests onto the survivor so nothing is lost;
                    # the overlapping (truly duplicate) rows cascade away with the delete.
                    for lid, names in p["lost"].items():
                        cur.execute(
                            "UPDATE lab_results SET report_id = %s "
                            "WHERE report_id = %s AND lower(btrim(test_name)) = ANY(%s)",
                            (s["id"], lid, names))
                        migrated += cur.rowcount
                    loser_ids = [l["id"] for l in p["losers"]]
                    cur.execute("DELETE FROM lab_reports WHERE id = ANY(%s)", (loser_ids,))
                    deleted += len(loser_ids)
                    merged += 1
                except psycopg.Error as e:
                    conn.rollback()
                    raise SystemExit(f"Aborted on group keeping #{s['id']}: {e}")
        conn.commit()
    print(f"\nMerged {merged} group(s); migrated {migrated} unique result row(s); "
          f"deleted {deleted} duplicate row(s) (their remaining results cascaded).")
    if held:
        print(f"Held back {len(held)} REVIEW group(s) -- inspect with the report, "
              f"then re-run with --apply --force if correct.")
    print("Next: python3 embed_lab_summaries.py   # re-embed if summaries changed")


# ------------------------------------------------------------------ link: drafts -> rows
def load_drafts(drafts_dir):
    """Every *.json in drafts_dir, each a lab_extract draft (list of one report,
    or a bare report object). Returns [(path, report_dict), ...]."""
    out = []
    for path in sorted(glob.glob(os.path.join(drafts_dir, "*.json"))):
        try:
            data = json.loads(open(path, encoding="utf-8").read())
        except (OSError, ValueError):
            continue
        rep = data[0] if isinstance(data, list) and data else data
        if isinstance(rep, dict):
            out.append((path, rep))
    return out


def draft_tests(rep):
    return {(r.get("test_name") or "").strip().casefold()
            for r in (rep.get("results") or []) if r.get("test_name")}


def match_row(rep, db_reports):
    """Best existing row for a draft, or None. Accession first (with panel-family or
    result-overlap agreement), then facility+date+family."""
    acc = accession_key(rep.get("sample_id"))
    rtests = draft_tests(rep)
    rfam = panel_family(rep.get("panel_category"))

    def agrees(row):
        if rtests and row["tests"] and overlap_coef(rtests, row["tests"]) >= 0.5:
            return True
        return panel_family(row["panel_category"]) == rfam

    if acc:
        cands = [r for r in db_reports if accession_key(r["sample_id"]) == acc and agrees(r)]
        if cands:
            return max(cands, key=lambda r: overlap_coef(rtests, r["tests"]))
    fkey, date = facility_key(rep.get("facility")), str(rep.get("test_date") or "")
    if date:
        cands = [r for r in db_reports
                 if facility_key(r["facility"]) == fkey and str(r["test_date"] or "") == date
                 and agrees(r)]
        if cands:
            return max(cands, key=lambda r: overlap_coef(rtests, r["tests"]))
    return None


def classify_drafts(drafts, db_reports):
    """Bucket each draft into set_image / already / reshoot / new."""
    plans = []
    for path, rep in drafts:
        img = rep.get("source_image")
        row = match_row(rep, db_reports)
        if row is None:
            kind = "new"
        elif not row["source_image"]:
            kind = "set_image"
        elif row["source_image"] == img:
            kind = "already"
        else:
            kind = "reshoot"
        plans.append({"path": path, "rep": rep, "img": img, "row": row, "kind": kind})

    # Collision guard: if two drafts both want to set the image on ONE row, neither is
    # trustworthy (usually two related reports the date-parser failed to tell apart).
    # Hold them ALL back as conflicts rather than let the last write win.
    from collections import Counter
    targets = Counter(p["row"]["id"] for p in plans if p["kind"] == "set_image")
    for p in plans:
        if p["kind"] == "set_image" and targets[p["row"]["id"]] > 1:
            p["kind"] = "conflict"
    return plans


def link_report(plans):
    order = {"set_image": 0, "conflict": 1, "new": 2, "reshoot": 3, "already": 4}
    plans = sorted(plans, key=lambda p: order[p["kind"]])
    counts = {k: sum(1 for p in plans if p["kind"] == k) for k in order}
    print(f"{len(plans)} draft(s): {counts['set_image']} to link, {counts['conflict']} conflict, "
          f"{counts['new']} new, {counts['reshoot']} re-shoot, {counts['already']} already linked.\n")
    for p in plans:
        rep, row = p["rep"], p["row"]
        head = f"{os.path.basename(p['path'])}  ->  {rep.get('facility')} / {rep.get('panel_category')}"
        if p["kind"] == "set_image":
            print(f"[LINK]   {head}\n         set source_image='{p['img']}' on row #{row['id']} "
                  f"(currently NULL)")
        elif p["kind"] == "conflict":
            print(f"[CONFLICT] {head}\n         multiple drafts matched row #{row['id']} "
                  f"({row['panel_category']} {row['sample_id'] or ''}); held back -- "
                  f"disambiguate by hand")
        elif p["kind"] == "new":
            print(f"[NEW]    {head}\n         no matching row -- needs verify-gate load "
                  f"(--load-new) with image '{p['img']}'")
        elif p["kind"] == "reshoot":
            print(f"[RESHOT] {head}\n         row #{row['id']} already linked to "
                  f"'{row['source_image']}'; this draft is '{p['img']}' -- skipped")
        else:
            print(f"[OK]     {head}\n         already linked to '{p['img']}'")
        print()
    print("Report only. Re-run with --apply (add --load-new to insert the NEW ones).")


def link_apply(plans, out_dir, load_new):
    to_link = [p for p in plans if p["kind"] == "set_image"]
    to_new = [p for p in plans if p["kind"] == "new"]
    if not to_link and not (load_new and to_new):
        print("Nothing to apply.")
        return
    backup_db()
    linked = 0
    with connect() as conn:
        with conn.cursor() as cur:
            for p in to_link:
                cur.execute("UPDATE lab_reports SET source_image = %s WHERE id = %s",
                            (p["img"], p["row"]["id"]))
                _ensure_photo(p["img"], out_dir)
                linked += 1
        conn.commit()
    print(f"Linked {linked} image(s) to existing rows.")
    if load_new:
        if to_new:
            print(f"\nLoading {len(to_new)} new report(s) via load_labs ...")
            for p in to_new:
                _ensure_photo(p["img"], out_dir)
            load_labs.DB_NAME = CFG["db"]
            load_labs.do_load([p["rep"] for p in to_new])
    elif to_new:
        print(f"{len(to_new)} new report(s) NOT loaded (pass --load-new to insert them).")


def _ensure_photo(source_image, out_dir):
    """Make sure the renamed image is in the retrieval photo store, copying it from
    the drafts/out dir if lab_extract didn't already place it."""
    if not source_image:
        return
    dest = os.path.join(os.path.abspath(lab_extract.PHOTO_DIR), source_image)
    if os.path.exists(dest):
        return
    src = os.path.join(out_dir, source_image)
    if os.path.exists(src):
        lab_extract.copy_to_photo_store(src, source_image)


# ------------------------------------------------------------------ main
def add_db_args(ap):
    ap.add_argument("--db", default=CFG["db"])
    ap.add_argument("--user", default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--pgport", type=int, default=None)


def main():
    ap = argparse.ArgumentParser(description="Clean up and re-link committed lab records.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dedup", help="merge duplicate lab_reports rows")
    add_db_args(d)
    d.add_argument("--apply", action="store_true", help="execute (default: report only)")
    d.add_argument("--force", action="store_true", help="also apply REVIEW-confidence groups")

    l = sub.add_parser("link", help="link renamed drafts to rows / load new ones")
    add_db_args(l)
    l.add_argument("--drafts-dir", default=lab_extract.OUT_DIR,
                   help=f"folder of lab_extract JSON drafts (default: {lab_extract.OUT_DIR})")
    l.add_argument("--apply", action="store_true", help="execute (default: report only)")
    l.add_argument("--load-new", action="store_true",
                   help="also insert unmatched reports via load_labs (verify-gate path)")

    args = ap.parse_args()
    CFG.update(db=args.db, user=args.user, host=args.host, pgport=args.pgport)

    if args.cmd == "dedup":
        with connect() as conn, conn.cursor() as cur:
            reports = load_reports(cur)
        plans = find_dup_plans(reports)
        if args.apply:
            dedup_apply(plans, args.force)
        else:
            dedup_report(plans)

    elif args.cmd == "link":
        drafts = load_drafts(os.path.abspath(args.drafts_dir))
        if not drafts:
            print(f"No JSON drafts in {os.path.abspath(args.drafts_dir)}.\n"
                  f"Run lab_extract on your photos first, then link.")
            return
        with connect() as conn, conn.cursor() as cur:
            db_reports = load_reports(cur)
        plans = classify_drafts(drafts, db_reports)
        if args.apply:
            link_apply(plans, os.path.abspath(args.drafts_dir), args.load_new)
        else:
            link_report(plans)


if __name__ == "__main__":
    main()
