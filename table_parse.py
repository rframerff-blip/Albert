#!/usr/bin/env python3
"""
table_parse.py
Turn a PP-StructureV3 HTML lab-panel table into clean result rows for lab_extract.
Pure stdlib -- no paddle, no network -- so it runs in your main 3.14 pipeline.
The paddle side (pp_table.py, in paddle-env) only PRODUCES the HTML; this makes
sense of it.

Handles the real-world messiness seen on multi-column lab panels:
  - Dual-unit layout: a row is repeating (name, value, range) triples. Each triple
    becomes one result row, correctly paired -- conventional AND S.I., each with
    ITS own value/unit/range (the thing flat text could never do).
  - The dump-cell glitch: PP-Structure occasionally mashes a whole column of values
    into one cell on the first/last row. A cell carrying 3+ numbers is treated as
    junk and skipped, so the row's real values (which also appear in their own
    cells) still come through.
  - Name canonicalization: OCR drops/joins (TCIHDLRATIO, TOTALCHOLESTEROL,
    CREATININE SERUM) folded to canonical names so trends don't fragment.
  - Splitting "92.5mg/dL" -> value "92.5", unit "mg/dL".

Usage:
    from table_parse import parse_table_html
    rows = parse_table_html(html_string)        # -> list of result dicts
    # or CLI:
    python3 table_parse.py table.html
"""
import html.parser
import json
import re
import sys

import albert_runtime


# --------------------------------------------------------------------------- HTML -> grid
class _Grid(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def html_to_grid(html_str):
    g = _Grid()
    g.feed(html_str)
    return g.rows


# --------------------------------------------------------------------------- cell roles
_RANGE = re.compile(r"^[<>]\s*\d|\d\s*[-\u2013]\s*\d")     # "<4.5", ">35", "0.7-1.4"
_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_VAL = re.compile(r"^(-?\d+(?:\.\d+)?)\s*([A-Za-z\u00b5%/].*)?$")


def _role(cell):
    if not cell:
        return "empty"
    if _RANGE.search(cell):
        return "range"
    if len(_NUM.findall(cell)) >= 3:          # a whole column dumped into one cell
        return "dump"
    if _VAL.match(cell.replace(" ", "")):
        return "value"
    if re.search(r"[A-Za-z]", cell):
        return "name"
    return "empty"


# Units are a closed, well-known set, so normalizing their CASING is safe and
# keeps trends from splitting on mg/dL vs mg/dl. Values are never touched.
_UNIT_CANON = {
    "mg/dl": "mg/dL", "umol/l": "umol/L", "mmol/l": "mmol/L",
    "u/l": "U/L", "iu/l": "IU/L", "g/dl": "g/dL", "ng/ml": "ng/mL",
    "pg/ml": "pg/mL", "miu/l": "mIU/L", "uiu/ml": "uIU/mL", "%": "%",
}


def _norm_unit(unit):
    if unit is None:
        return None
    return _UNIT_CANON.get(unit.lower(), unit)


def norm_unit(unit):
    """Public: normalize a unit's casing (mg/dl -> mg/dL). Used by the flat path
    so its results match table-path results in trends."""
    return _norm_unit(unit)


def _split_value_unit(cell):
    m = _VAL.match(cell.replace(" ", ""))
    if m:
        return m.group(1), _norm_unit(m.group(2) or None)
    return cell, None


# --------------------------------------------------------------------------- name canon
_CANON = {
    "FASTINGBLOODSUGAR": "FASTING BLOOD SUGAR",
    "SERUMFASTINGBLOODSUGAR": "FASTING BLOOD SUGAR",
    "CREATININESERUM": "CREATININE",
    "CREATININE": "CREATININE",
    "BLOODURICACID": "URIC ACID",
    "SGPT/ALT": "SGPT/ALT",
    "SGPTALT": "SGPT/ALT",
    "HDL": "HDL",
    "LDL": "LDL",
    "TRIGLYCERIDES": "TRIGLYCERIDES",
    "TOTALCHOLESTEROL": "TOTAL CHOLESTEROL",
    "TCIHDLRATIO": "TC/HDL RATIO",
    "TC/HDLRATIO": "TC/HDL RATIO",
    "TESTOSTERON": "TESTOSTERONE",
    "TESTOSTERONE": "TESTOSTERONE",
}


def _load_overrides():
    """Merge learned rules (canon_overrides.json, written by review_corrections.py)
    on top of the seed maps. Seed wins on conflict; overrides only fill new keys, so
    learning adds without overwriting curated entries."""
    path = albert_runtime.data_root() / "canon_overrides.json"
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    for k, v in (data.get("test_name") or {}).items():
        _CANON.setdefault(k, v)
    for k, v in (data.get("unit") or {}).items():
        _UNIT_CANON.setdefault(k.lower(), v)


_load_overrides()


def canon_name(name):
    key = re.sub(r"[^A-Z0-9/]", "", name.upper())
    return _CANON.get(key, name.strip())      # unknown names pass through; extend the map


# --------------------------------------------------------------------------- parse
def parse_table_html(html_str):
    """HTML table -> list of {test_name, value_text, unit, ref_range, flag}."""
    results = []
    for row in html_to_grid(html_str):
        roles = [_role(c) for c in row]
        if "value" not in roles and "dump" not in roles:
            continue                          # header / label row -> skip
        cur = None
        for cell, role in zip(row, roles):
            if role == "name":
                if cur:
                    results.append(cur)
                cur = {"test_name": canon_name(cell), "value_text": None,
                       "unit": None, "ref_range": None, "flag": None}
            elif role == "value" and cur and cur["value_text"] is None:
                cur["value_text"], cur["unit"] = _split_value_unit(cell)
            elif role == "range" and cur and cur["ref_range"] is None:
                cur["ref_range"] = cell
            # dump / empty -> ignore
        if cur:
            results.append(cur)
    # keep only rows that actually got a value
    return [r for r in results if r["value_text"] is not None]


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: python3 table_parse.py <table.html>")
    html_str = open(sys.argv[1], encoding="utf-8").read()
    rows = parse_table_html(html_str)
    print(json.dumps(rows, indent=2))
    print(f"\n{len(rows)} result rows", file=sys.stderr)


if __name__ == "__main__":
    main()
