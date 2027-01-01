#!/usr/bin/env python3
"""
trend.py
Relational trend retrieval over System B (lab_results) -- the "exact-value,
recalled by precise query" half of unified retrieval. Where the semantic
retriever answers "what did we DISCUSS about X", this answers "what are my
X VALUES, over time".

This is recall, not clinical advice: it transcribes values, units, reference
ranges, and flags faithfully and does not interpret them.

USAGE
    python3 trend.py "LDL"                 # every test whose name contains 'LDL', as a dated series
    python3 trend.py "cholesterol"         # all cholesterol-ish markers
    python3 trend.py "LDL" --since 2024-01-01
    python3 trend.py --list                # list all distinct test names (discover what's trackable)
    python3 trend.py --list chol           # list test names containing 'chol'
"""

import os
import argparse
import albert_settings

DB_NAME = albert_settings.hippo_db()


def list_markers(conn, term=None):
    where, params = "", []
    if term:
        where = "WHERE lr.test_name ILIKE %s"
        params = [f"%{term}%"]
    sql = f"""
        SELECT lr.test_name,
               COUNT(*)           AS n,
               MIN(rep.test_date) AS first_date,
               MAX(rep.test_date) AS last_date
        FROM   lab_results lr
        JOIN   lab_reports rep ON rep.id = lr.report_id
        {where}
        GROUP  BY lr.test_name
        ORDER  BY n DESC, lr.test_name
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def marker_trends(conn, term, since=None, until=None):
    """Return {test_name: [point, ...]} for every test whose name contains `term`,
    each list ordered by date. A point is a lab_results row joined to its report."""
    where = ["lr.test_name ILIKE %s"]
    params = [f"%{term}%"]
    if since:
        where.append("rep.test_date >= %s")
        params.append(since)
    if until:
        where.append("rep.test_date <= %s")
        params.append(until)
    sql = f"""
        SELECT lr.test_name, rep.test_date, lr.value_num, lr.value_text,
               lr.unit, lr.ref_range, lr.flag, rep.facility
        FROM   lab_results lr
        JOIN   lab_reports rep ON rep.id = lr.report_id
        WHERE  {' AND '.join(where)}
        ORDER  BY lr.test_name, rep.test_date NULLS LAST
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    series = {}
    for r in rows:
        series.setdefault(r["test_name"], []).append(r)
    return series


# ----------------------------------------------------------------------------
# Display
# ----------------------------------------------------------------------------
def show_list(rows, term):
    label = f' containing "{term}"' if term else ""
    print(f"\nDistinct lab markers{label}: {len(rows)}")
    print("=" * 70)
    for r in rows:
        span = f"{r['first_date']} \u2192 {r['last_date']}" if r["first_date"] else "(undated)"
        print(f"  {r['n']:>3}x  {r['test_name']:<40}  {span}")
    print()


def _fmt_value(r):
    v = f"{r['value_num']}" if r["value_num"] is not None else (r["value_text"] or "")
    unit = f" {r['unit']}" if r["unit"] else ""
    rng  = f"  (ref {r['ref_range']})" if r["ref_range"] else ""
    flag = f"  [{r['flag']}]" if r["flag"] else ""
    return f"{v}{unit}{rng}{flag}"


def show_trends(series, term):
    print(f'\nTrend: "{term}"')
    print("=" * 70)
    if not series:
        print("No markers match. Discover what's trackable with:  python3 trend.py --list")
        return
    for name, pts in series.items():
        dated = [p for p in pts if p["test_date"]]
        span = f"{dated[0]['test_date']} \u2192 {dated[-1]['test_date']}" if dated else "(undated)"
        print(f"\n{name}  ({len(pts)} reading{'s' if len(pts) != 1 else ''}, {span})")
        for p in pts:
            d = str(p["test_date"]) if p["test_date"] else "(undated)"
            print(f"  {d:<12} {_fmt_value(p):<30}  {p['facility'] or ''}")
    print()


def main():
    ap = argparse.ArgumentParser(description="Relational trend retrieval over lab_results (System B).")
    ap.add_argument("term", nargs="*", help="marker to trend (matched as a substring of the test name)")
    ap.add_argument("--list", nargs="?", const="", default=None,
                    help="list distinct test names (optionally filtered by a substring)")
    ap.add_argument("--since", help="only readings on/after this date (YYYY-MM-DD)")
    ap.add_argument("--until", help="only readings on/before this date (YYYY-MM-DD)")
    args = ap.parse_args()

    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(dbname=DB_NAME, row_factory=dict_row) as conn:
        if args.list is not None:
            show_list(list_markers(conn, args.list or None), args.list or None)
        elif args.term:
            term = " ".join(args.term)
            show_trends(marker_trends(conn, term, args.since, args.until), term)
        else:
            ap.print_help()


if __name__ == "__main__":
    main()
