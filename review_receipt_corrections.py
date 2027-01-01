#!/usr/bin/env python3
"""
review_receipt_corrections.py -- consolidate receipt_corrections.jsonl into
merchant-name overrides (parallel to review_corrections.py for labs).

  receipt UI Save  ->  receipt_corrections.jsonl
       review_receipt_corrections  ->  receipt_canon_overrides.json
            receipt_extract.canon_merchant merges it next run

Only merchant_name corrections map cleanly to a lookup. Date/total/category
misses are reported as diagnostics.

USAGE
  python3 review_receipt_corrections.py
  python3 review_receipt_corrections.py --min-count 2 --apply
"""
import argparse
import collections
import json
import os
import re


def _alnum_lower(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def load_records(path):
    recs = []
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return recs


def aggregate(records):
    merchants = collections.defaultdict(collections.Counter)  # clean -> Counter(raw)
    diag = collections.Counter()
    clean = 0
    for r in records:
        hc = r.get("header_changes") or []
        if not hc:
            clean += 1
        for ch in hc:
            field, frm, to = ch.get("field"), ch.get("from"), ch.get("to")
            diag[field] += 1
            if field == "merchant_name" and to:
                merchants[to][(frm or "").strip()] += 1
    return {"merchants": merchants, "diag": diag, "clean": clean}


def build_proposals(agg, min_count):
    """raw_fragment -> clean merchant, when seen >= min_count."""
    out = {}
    for clean, counter in agg["merchants"].items():
        for raw, n in counter.items():
            if n < min_count:
                continue
            key = _alnum_lower(raw) or raw.lower()
            if not key or key == _alnum_lower(clean):
                continue
            out[key] = clean
    return out


def load_overrides(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def apply_overrides(path, proposals):
    data = load_overrides(path)
    merchants = dict(data.get("merchant_name") or {})
    merchants.update(proposals)
    data["merchant_name"] = merchants
    with open(path, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return data


def main():
    ap = argparse.ArgumentParser(description="Consolidate receipt corrections into canon overrides.")
    ap.add_argument("--log", default="receipt_corrections.jsonl")
    ap.add_argument("--overrides", default="receipt_canon_overrides.json")
    ap.add_argument("--min-count", type=int, default=2)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    recs = load_records(args.log)
    agg = aggregate(recs)
    proposals = build_proposals(agg, args.min_count)
    print(f"records: {len(recs)}  clean reads: {agg['clean']}")
    print("diagnostics (times corrected):")
    for k, n in agg["diag"].most_common():
        print(f"  {k}: {n}")
    print(f"merchant proposals (min-count={args.min_count}): {len(proposals)}")
    for raw, clean in sorted(proposals.items()):
        print(f"  {raw!r} -> {clean}")
    if args.apply:
        apply_overrides(args.overrides, proposals)
        print(f"wrote {args.overrides}")
    elif proposals:
        print("(pass --apply to write receipt_canon_overrides.json)")


if __name__ == "__main__":
    main()
