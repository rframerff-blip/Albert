#!/usr/bin/env python3
"""
lab_plot.py -- sample lab markers across their date span and render SVG trend charts.

For each named test pattern (ILIKE), pull dated numeric values, keep the earliest
and latest points plus up to 4 evenly spaced points in between (≤ 6 total), fit a
simple linear trend, and draw an SVG chart. Up to three tests can be plotted
side by side (separate charts — units often differ).
"""

from __future__ import annotations

import html
import math
import re
from datetime import date, datetime

NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
TARGET_POINTS = 6          # earliest + latest + 4 in between
CHART_COLORS = ("#0f6f68", "#a85a06", "#3a5673")
# Testosterone sometimes lands as ng/mL (~1–20) and sometimes as a larger scale.
# Values below this threshold are treated as the small scale and ×100 for plotting.
TESTOSTERONE_SCALE_MAX = 80
TESTOSTERONE_UNIT = "mg/dL"


def _as_date(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return None


def _num(row):
    """Prefer value_num; else leading number from value_text."""
    if row.get("value_num") is not None:
        try:
            return float(row["value_num"])
        except (TypeError, ValueError):
            pass
    m = NUM_RE.search(row.get("value_text") or "")
    return float(m.group(0)) if m else None


def _is_testosterone(name):
    return "testosterone" in (name or "").lower()


def normalize_testosterone(name, unit, points):
    """For testosterone: values < 80 are ×100 before plotting; unit is mg/dL."""
    if not _is_testosterone(name) or not points:
        return unit, points
    out = []
    for p in points:
        q = dict(p)
        if q["value"] < TESTOSTERONE_SCALE_MAX:
            q["value"] = q["value"] * 100.0
            q["scaled"] = True
        else:
            q["scaled"] = False
        q["unit"] = TESTOSTERONE_UNIT
        out.append(q)
    return TESTOSTERONE_UNIT, out


def fetch_series(conn, pattern):
    """All dated numeric points for test_name ILIKE %pattern%, oldest first.
    Returns (resolved_name, unit, points) where points are
    [{date, value, value_text, flag}, ...]. If several names match, pick the
    one with the most numeric points (ties: alphabetical).
    Testosterone values below 80 are multiplied by 100 and labeled mg/dL."""
    pat = (pattern or "").strip()
    if not pat:
        return None, None, []
    with conn.cursor() as cur:
        cur.execute(
            """SELECT test_name, test_date, value_num, value_text, unit, flag
                 FROM lab_results_flat
                WHERE test_name ILIKE %s
                  AND test_date IS NOT NULL
                ORDER BY test_name, test_date""",
            (f"%{pat}%",))
        rows = cur.fetchall()
    by_name = {}
    for r in rows:
        val = _num(r)
        if val is None:
            continue
        d = _as_date(r["test_date"])
        if d is None:
            continue
        by_name.setdefault(r["test_name"], []).append({
            "date": d,
            "value": val,
            "value_text": r.get("value_text"),
            "unit": r.get("unit"),
            "flag": r.get("flag"),
        })
    if not by_name:
        return None, None, []
    name = max(by_name.keys(),
               key=lambda n: (len(by_name[n]), n.lower()))
    pts = by_name[name]
    unit = next((p["unit"] for p in pts if p.get("unit")), None)
    unit, pts = normalize_testosterone(name, unit, pts)
    return name, unit, pts


def sample_span(points, n=TARGET_POINTS):
    """Keep earliest, latest, and evenly spaced points in between (≤ n)."""
    if not points:
        return []
    if len(points) <= n:
        return list(points)
    idxs = sorted({int(round(i * (len(points) - 1) / (n - 1))) for i in range(n)})
    return [points[i] for i in idxs]


def linear_trend(points):
    """Least-squares slope/intercept on day-index vs value.
    Returns (slope_per_day, intercept, direction) or None if < 2 points."""
    if len(points) < 2:
        return None
    xs = [(p["date"] - points[0]["date"]).days for p in points]
    ys = [p["value"] for p in points]
    n = len(xs)
    sx, sy = sum(xs), sum(ys)
    sxx = sum(x * x for x in xs)
    sxy = sum(x * y for x, y in zip(xs, ys))
    den = n * sxx - sx * sx
    if den == 0:
        return 0.0, ys[0], "flat"
    slope = (n * sxy - sx * sy) / den
    intercept = (sy - slope * sx) / n
    if abs(slope) < 1e-12:
        direction = "flat"
    elif slope > 0:
        direction = "rising"
    else:
        direction = "falling"
    return slope, intercept, direction


def build_chart(pattern, conn):
    """Fetch + sample + trend for one pattern. Dict ready for the template."""
    name, unit, all_pts = fetch_series(conn, pattern)
    if not name:
        return {
            "pattern": pattern,
            "ok": False,
            "error": f'No numeric results matched "{pattern}".',
        }
    sampled = sample_span(all_pts)
    trend = linear_trend(sampled)
    return {
        "pattern": pattern,
        "ok": True,
        "name": name,
        "unit": unit or "",
        "n_total": len(all_pts),
        "n_plotted": len(sampled),
        "first": sampled[0]["date"].isoformat() if sampled else None,
        "last": sampled[-1]["date"].isoformat() if sampled else None,
        "points": sampled,
        "trend": trend,
        "svg": render_svg(name, unit or "", sampled, trend),
        "direction": (trend[2] if trend else "n/a"),
    }


def render_svg(title, unit, points, trend, width=420, height=260):
    """Self-contained SVG: points + connecting polyline + dashed trend line."""
    if not points:
        return '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="80">' \
               '<text x="12" y="40" fill="#5b6675">No points to plot</text></svg>'

    pad_l, pad_r, pad_t, pad_b = 48, 16, 28, 40
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    dates = [p["date"] for p in points]
    vals = [p["value"] for p in points]
    t0, t1 = dates[0], dates[-1]
    span_days = max((t1 - t0).days, 1)
    vmin, vmax = min(vals), max(vals)
    if vmin == vmax:
        vmin -= 1
        vmax += 1
    # pad y a little
    pad_y = (vmax - vmin) * 0.08 or 0.5
    vmin -= pad_y
    vmax += pad_y

    def x_of(d):
        return pad_l + ((d - t0).days / span_days) * plot_w

    def y_of(v):
        return pad_t + (1 - (v - vmin) / (vmax - vmin)) * plot_h

    coords = [(x_of(p["date"]), y_of(p["value"])) for p in points]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="{html.escape(title)} trend">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fff" rx="10"/>',
        # axes
        f'<line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" '
        f'stroke="#e3e7ec" stroke-width="1"/>',
        f'<line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" '
        f'y2="{pad_t + plot_h}" stroke="#e3e7ec" stroke-width="1"/>',
    ]

    # y ticks
    for i in range(5):
        v = vmin + (vmax - vmin) * i / 4
        y = y_of(v)
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}" '
            f'stroke="#f0f3f6" stroke-width="1"/>')
        label = f"{v:.3g}"
        parts.append(
            f'<text x="{pad_l - 6}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-size="10" fill="#5b6675" font-family="system-ui,sans-serif">'
            f'{html.escape(label)}</text>')

    # trend line (dashed)
    if trend is not None:
        slope, intercept, _ = trend
        y0 = intercept
        y1 = intercept + slope * span_days
        parts.append(
            f'<line x1="{pad_l}" y1="{y_of(y0):.1f}" x2="{pad_l + plot_w}" '
            f'y2="{y_of(y1):.1f}" stroke="#a85a06" stroke-width="1.5" '
            f'stroke-dasharray="5 4" opacity="0.85"/>')

    # data polyline + points
    parts.append(
        f'<polyline fill="none" stroke="#0f6f68" stroke-width="2" '
        f'points="{poly}"/>')
    for (x, y), p in zip(coords, points):
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#0f6f68"/>')
        parts.append(
            f'<title>{html.escape(p["date"].isoformat())}: '
            f'{html.escape(str(p["value"]))}'
            f'{(" " + html.escape(unit)) if unit else ""}</title>')

    # x labels: first, middle, last
    label_idxs = sorted({0, len(points) // 2, len(points) - 1})
    for i in label_idxs:
        p = points[i]
        x = x_of(p["date"])
        parts.append(
            f'<text x="{x:.1f}" y="{pad_t + plot_h + 16}" text-anchor="middle" '
            f'font-size="10" fill="#5b6675" font-family="system-ui,sans-serif">'
            f'{html.escape(p["date"].isoformat())}</text>')

    unit_bit = f" ({unit})" if unit else ""
    parts.append(
        f'<text x="{pad_l}" y="18" font-size="13" font-weight="700" fill="#18222e" '
        f'font-family="system-ui,sans-serif">{html.escape(title)}'
        f'{html.escape(unit_bit)}</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def plot_tests(conn, patterns):
    """Build chart dicts for up to 3 non-blank patterns."""
    charts = []
    for pat in patterns[:3]:
        pat = (pat or "").strip()
        if not pat:
            continue
        charts.append(build_chart(pat, conn))
    return charts
