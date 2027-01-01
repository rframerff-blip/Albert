#!/usr/bin/env python3
"""
review_corrections.py  --  the consolidation pass over the intake corrections log.

Intake captures every fix you make. THIS turns the fixes that RECUR into proposed
canon-map additions, so the reader stops making them. Kept deliberately separate
from intake (you don't learn during perception): you review the proposals, then
--apply writes the approved ones to canon_overrides.json, which lab_extract and
table_parse merge on top of their seed maps next run. --min-count guards against
baking in a one-off typo -- a correction has to repeat before it becomes a rule.

  lab_intake (capture)  ->  corrections.jsonl
       review_corrections (consolidate)  ->  canon_overrides.json
            pipeline merges it on the next extraction  ->  fewer corrections

Three correction types map cleanly to your existing maps and are safe to apply:
  test_name  -> table_parse._CANON          (normalized key -> clean name)
  unit       -> table_parse._UNIT_CANON     (lowercased     -> clean unit)
  facility   -> lab_extract._FACILITY_CANON (fragment       -> clean name)  [review the fragment]

Everything else (sample_id, physician, panel, dates) is reported as DIAGNOSTICS --
recurring misses that show where the reader is weakest but aren't fixable by a
lookup. They're signal for you, not auto-applied.

USAGE
  python3 review_corrections.py                        # report proposals; change nothing
  python3 review_corrections.py --min-count 3          # only corrections seen >= 3x
  python3 review_corrections.py --apply                # write proposals to canon_overrides.json
  python3 review_corrections.py --log /path/corrections.jsonl --overrides /path/canon_overrides.json
"""
import argparse
import collections
import json
import os
import re

import albert_runtime


def _name_key(s):
    """Same normalization table_parse.canon_name uses for its lookup key."""
    return re.sub(r"[^A-Z0-9/]", "", (s or "").upper())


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


def _result_field_changes(draft, final, field):
    """Aligned-by-position before/after for a result-row field (test_name / unit)."""
    dres = draft.get("results") or []
    fres = final.get("results") or []
    for d, f in zip(dres, fres):
        a = (d.get(field) or "").strip()
        b = (f.get(field) or "").strip()
        if a and b and a != b:
            yield a, b


def aggregate(records):
    names = collections.Counter()        # (name_key, clean) -> count
    units = collections.Counter()        # (unit_lower, clean) -> count
    facil = collections.defaultdict(collections.Counter)   # clean -> Counter(raw_from)
    diag = collections.Counter()         # header field -> times corrected
    clean_reads = 0

    for r in records:
        hc = r.get("header_changes") or []
        if not hc and not r.get("results_changed"):
            clean_reads += 1
        for ch in hc:
            field, frm, to = ch.get("field"), ch.get("from"), ch.get("to")
            diag[field] += 1
            if field == "facility" and to:
                facil[to][(frm or "").strip()] += 1
        draft, final = r.get("draft") or {}, r.get("final") or {}
        for frm, to in _result_field_changes(draft, final, "test_name"):
            names[(_name_key(frm), to)] += 1
        for frm, to in _result_field_changes(draft, final, "unit"):
            units[(frm.lower(), to)] += 1
        if r.get("results_changed"):
            diag["results"] += 1

    return {"names": names, "units": units, "facil": facil,
            "diag": diag, "clean": clean_reads}


def _facility_fragment(raw_counter):
    """Suggest a fragment key for _FACILITY_CANON from the raw OCR reads.
    Longest common prefix of the alnum-lowercased reads, capped to stay distinctive
    but not over-specific. Flagged for review -- fragments are sensitive."""
    raws = [_alnum_lower(x) for x in raw_counter if x]
    if not raws:
        return None
    prefix = raws[0]
    for s in raws[1:]:
        i = 0
        while i < len(prefix) and i < len(s) and prefix[i] == s[i]:
            i += 1
        prefix = prefix[:i]
    if len(prefix) < 4:                       # no stable shared prefix -> use the most common read
        prefix = _alnum_lower(raw_counter.most_common(1)[0][0])
    return prefix[:8] or None


def build_proposals(agg, min_count):
    names = {key: clean for (key, clean), n in agg["names"].items() if n >= min_count}
    units = {u: clean for (u, clean), n in agg["units"].items() if n >= min_count}
    facil = {}
    for clean, raws in agg["facil"].items():
        if sum(raws.values()) >= min_count:
            frag = _facility_fragment(raws)
            if frag:
                facil[frag] = clean
    return {"test_name": names, "unit": units, "facility": facil}


# --------------------------------------------------------------------------- report
def report(agg, proposals, min_count, recs_n):
    out = []
    changed = recs_n - agg["clean"]
    out.append(f"Corrections log: {recs_n} record(s), {changed} with changes, "
               f"{agg['clean']} clean reads.")
    out.append("")
    any_prop = any(proposals.values())
    out.append(f"PROPOSED CANON ADDITIONS  (recurring >= {min_count}x)")
    if not any_prop:
        out.append("  (none yet -- nothing has recurred enough to become a rule)")
    if proposals["test_name"]:
        out.append("  test_name  -> table_parse._CANON")
        for k, v in sorted(proposals["test_name"].items()):
            n = agg["names"][(k, v)]
            out.append(f'      "{k}": "{v}"      (seen {n}x)')
    if proposals["unit"]:
        out.append("  unit  -> table_parse._UNIT_CANON")
        for k, v in sorted(proposals["unit"].items()):
            n = agg["units"][(k, v)]
            out.append(f'      "{k}": "{v}"      (seen {n}x)')
    if proposals["facility"]:
        out.append("  facility  -> lab_extract._FACILITY_CANON   [review the fragment]")
        for k, v in sorted(proposals["facility"].items()):
            raws = ", ".join(sorted(agg["facil"][v]))
            out.append(f'      "{k}": "{v}"      (raw reads: {raws})')
    out.append("")
    out.append("DIAGNOSTICS  (where the reader needed you most -- not auto-fixable)")
    nonfix = [(f, n) for f, n in agg["diag"].most_common()
              if f not in ("facility", "results")]
    if not nonfix:
        out.append("  (no recurring header misses)")
    for field, n in nonfix:
        hint = "   (a panel canon map would capture this)" if field == "panel_category" else ""
        out.append(f"  {field:<20} corrected {n}x{hint}")
    if agg["diag"].get("results"):
        out.append(f"  {'results (rows)':<20} changed   {agg['diag']['results']}x")
    return "\n".join(out)


def apply_overrides(proposals, overrides_path):
    try:
        with open(overrides_path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    added = collections.Counter()
    for kind in ("test_name", "unit", "facility"):
        bucket = data.setdefault(kind, {})
        for k, v in proposals[kind].items():
            if bucket.get(k) != v:
                bucket[k] = v
                added[kind] += 1
    with open(overrides_path, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    return added


def main():
    here = albert_runtime.data_root()
    log = here / "corrections.jsonl"
    if not log.exists():
        log = here / "intake_out" / "corrections.jsonl"
    ap = argparse.ArgumentParser(description="Consolidate recurring lab-intake corrections into canon rules.")
    ap.add_argument("--log", default=str(log),
                    help="path to corrections.jsonl")
    ap.add_argument("--overrides", default=os.path.join(here, "canon_overrides.json"),
                    help="learned-rules file the pipeline merges on top of its seed maps")
    ap.add_argument("--min-count", type=int, default=2,
                    help="how many times a correction must recur before it's proposed")
    ap.add_argument("--apply", action="store_true",
                    help="write the proposals to the overrides file (otherwise report only)")
    args = ap.parse_args()

    recs = load_records(args.log)
    if not recs:
        print(f"No correction records found at {args.log}")
        return
    agg = aggregate(recs)
    proposals = build_proposals(agg, args.min_count)
    print(report(agg, proposals, args.min_count, len(recs)))
    print()
    if args.apply:
        if not any(proposals.values()):
            print("Nothing to apply.")
            return
        added = apply_overrides(proposals, args.overrides)
        summary = ", ".join(f"{n} {k}" for k, n in added.items()) or "no new"
        print(f"Applied to {args.overrides}: {summary} entr{'y' if sum(added.values())==1 else 'ies'}.")
        print("The pipeline merges this on the next run. Review facility fragments before trusting them.")
    else:
        print("Review the proposals above, then re-run with --apply to write them.")


if __name__ == "__main__":
    main()
