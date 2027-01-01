#!/usr/bin/env python3
# rkf/claude - Lab results loader
#
# PURPOSE
#   Read lab_reports.json (verify with --dry-run first), insert each report into
#   lab_reports and each test into lab_results. Same DB / psycopg as the rest of
#   the pipeline; safe to re-run (existing reports skipped on the dedup key).
#
# CLI now matches chunk_memories.py / embed_lab_summaries.py:
#   python3 load_labs.py --dry-run    # print every report/test + parsed value_num, NO writes
#   python3 load_labs.py              # incremental load: insert new reports, skip existing
#   python3 load_labs.py --rebuild    # TRUNCATE both lab tables, then load everything
#
#   *** BEHAVIOR CHANGE from the old --check/--commit version ***
#   The default (no flag) now WRITES (incremental), to match the other build
#   scripts. Previously no flag was a safe dry-run. Use --dry-run to preview.
#
# RE-RUN SAFETY
#   Dedup key = (facility, panel_category, test_date, sample_id). An existing
#   report -- and its result rows -- are skipped, so re-loading is harmless.
#   After loading, run embed_lab_summaries.py to embed any newly added reports.
#
# SETUP (already installed for the memories loader)
#   python3 -m pip install psycopg --break-system-packages

import argparse
import json
import os
import re
import sys
from pathlib import Path

import patient_store            # patient identity + get_or_create + default seed
import albert_settings

DB_NAME = albert_settings.hippo_db()
DEFAULT_FILE = "lab_reports.json"


def _report_patient(rep):
    """Patient fields carried on a report draft. Accepts either a nested {'patient': {...}}
    or flat first_name/last_name/birthdate. Missing => the default (single-user) patient."""
    p = rep.get("patient") if isinstance(rep.get("patient"), dict) else {
        "first_name": rep.get("first_name"),
        "last_name": rep.get("last_name"),
        "birthdate": rep.get("birthdate"),
    }
    if not (p.get("last_name") or "").strip():
        return patient_store.default_patient()
    return p


# ----------------------------------------------------------- value parsing
_NUM_RE = re.compile(r"^\s*[<>≤≥]?\s*(-?\d+(?:\.\d+)?)\s*$")

def parse_value_num(value_text):
    """
    Derive an optional numeric for charting from the text-of-record.
      "105.5"   -> 105.5
      "<25.0"   -> 25.0      (qualifier kept only in value_text)
      ">60.0"   -> 60.0
      "5-10"    -> None      (a count range, not a single value)
      "trace"   -> None
      "Negative"-> None
      "10.0x4.0x4.0" -> None (a dimension string)
    Returns float or None. value_num is a convenience column; value_text is
    always the faithful source.
    """
    if value_text is None:
        return None
    m = _NUM_RE.match(str(value_text))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


# ----------------------------------------------------------- load + parse
def load_file(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):          # a single report (e.g. one lab_extract draft) -> wrap
        data = [data]
    if not isinstance(data, list):
        sys.exit("Expected a JSON array of report objects (or a single report object).")
    return data


# ----------------------------------------------------------- modes
def do_dry_run(data):
    """Print exactly what would load, including parsed value_num. No DB writes."""
    total_tests = 0
    for rep in data:
        date = rep.get("test_date") or "(no date)"
        pat = _report_patient(rep)
        age = patient_store.compute_age(pat.get("birthdate"))
        who = f"{pat.get('first_name','')} {pat.get('last_name','')}".strip()
        print(f"\n=== patient: {who}"
              f"{f' (age {age})' if age is not None else ''}")
        print(f"=== {rep.get('facility','?')} | {rep.get('panel_category','?')}"
              f" | {date} | img: {rep.get('source_image','-')}")
        if rep.get("narrative"):
            print(f"    narrative: {rep['narrative'][:90]}"
                  f"{'...' if len(rep['narrative']) > 90 else ''}")
        for r in rep.get("results", []):
            vt = r.get("value_text", "")
            vn = parse_value_num(vt)
            vn_disp = "" if vn is None else f"  (num={vn})"
            flag = f"  [{r['flag']}]" if r.get("flag") else ""
            unit = r.get("unit") or ""
            rng = r.get("ref_range")
            rng_disp = f"  ref {rng}" if rng else ""
            print(f"      - {r.get('test_name',''):<26} {vt:<14}{unit:<10}"
                  f"{rng_disp}{flag}{vn_disp}")
            total_tests += 1
    print(f"\n=== DRY RUN: {len(data)} reports, {total_tests} tests. Nothing written. ===")


def do_load(data, rebuild=False):
    """Incremental load (default) or full rebuild (--rebuild). Existing reports
    skip on the dedup key; their result rows skip with them (no duplicates)."""
    import psycopg

    inserted_reports = skipped_reports = inserted_tests = 0
    with psycopg.connect(dbname=DB_NAME) as conn:
        with conn.cursor() as cur:
            if rebuild:
                cur.execute("TRUNCATE lab_results, lab_reports RESTART IDENTITY CASCADE;")
                print("[rebuild] lab_results and lab_reports truncated.")

            for rep in data:
                # Resolve (or create) the patient this report belongs to first, so the
                # report row can carry its patient_id. Missing patient => the seed patient.
                pat = _report_patient(rep)
                patient_id = patient_store.get_or_create_patient(
                    cur, pat.get("first_name"), pat.get("last_name"), pat.get("birthdate"))

                # Insert the report; ON CONFLICT on the dedup key makes a re-load
                # a no-op, detected by the empty RETURNING (row is None).
                cur.execute(
                    """
                    INSERT INTO lab_reports
                        (patient_id, facility, panel_category, test_date, report_date,
                         sample_id, ordering_physician, narrative,
                         source_image, summary)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT ON CONSTRAINT lab_reports_dedup DO NOTHING
                    RETURNING id;
                    """,
                    (
                        patient_id,
                        rep.get("facility"),
                        rep.get("panel_category"),
                        rep.get("test_date"),
                        rep.get("report_date"),
                        rep.get("sample_id", "") or "",
                        rep.get("ordering_physician"),
                        rep.get("narrative"),
                        rep.get("source_image"),
                        rep.get("summary"),
                    ),
                )
                row = cur.fetchone()
                if row is None:           # report already present -> skip it AND its results
                    skipped_reports += 1
                    continue
                report_id = row[0]
                inserted_reports += 1

                for r in rep.get("results", []):
                    cur.execute(
                        """
                        INSERT INTO lab_results
                            (report_id, test_name, value_text, value_num,
                             unit, ref_range, flag)
                        VALUES (%s,%s,%s,%s,%s,%s,%s);
                        """,
                        (
                            report_id,
                            r.get("test_name"),
                            r.get("value_text"),
                            parse_value_num(r.get("value_text")),
                            r.get("unit"),
                            r.get("ref_range"),
                            r.get("flag"),
                        ),
                    )
                    inserted_tests += 1
        conn.commit()

    mode = "rebuild" if rebuild else "incremental"
    print(f"\n[{mode}] reports inserted={inserted_reports}, "
          f"skipped(existing)={skipped_reports}, tests inserted={inserted_tests}")
    print("Next: python3 embed_lab_summaries.py   # embed any newly loaded reports")


def main():
    ap = argparse.ArgumentParser(description="Load verified lab reports into Postgres.")
    ap.add_argument("--file", default=DEFAULT_FILE, help="path to lab_reports.json")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true",
                   help="print what would load (no DB writes)")
    g.add_argument("--rebuild", action="store_true",
                   help="TRUNCATE both lab tables, then load everything")
    args = ap.parse_args()

    data = load_file(args.file)
    if args.dry_run:
        do_dry_run(data)
    else:
        do_load(data, rebuild=args.rebuild)


if __name__ == "__main__":
    main()
