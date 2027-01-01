"""Annual figures from EDGAR companyfacts, for quality_value.

Funds and ETFs are skipped. A name with no CIK is skipped, not failed.
"""
import datetime as dt
import json
import sys
import time

from money_machine.collectors.http import get_json
from money_machine.config import EDGAR_USER_AGENT

URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
# Candidate tags per measure, in order of preference when two report the same period.
# Companies switch tags over the years (Apple: Revenues until 2018, then
# RevenueFromContract...), so every candidate is pooled and the latest period wins.
TAGS = {
    "revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "cfo": ("NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment",),
    # Total long-term debt (current portion included) first; some filers only tag one.
    "debt": ("LongTermDebt", "LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"),
    "equity": ("StockholdersEquity",
               "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
    # Multi-class filers (Meta, Coupang) have no single cover-page count, so the
    # diluted weighted average is the last resort.
    "shares": ("dei:EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding",
               "WeightedAverageNumberOfDilutedSharesOutstanding"),
}
FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F", "40-F/A"}
YEAR = (350, 380)     # days in a fiscal year, 52/53-week years included
SLACK = 10            # days of give when matching period ends a year apart
STALE = 550           # a balance-sheet figure older than this before as_of is ignored


def _date(text):
    return dt.date.fromisoformat(text)


def _points(fact, names):
    """All filed points for the tags, deduped. {(start, end): (val, filed)}.

    The same period is repeated in later filings as a comparative; the latest
    filing wins. Across tags, the earlier tag in `names` wins.
    """
    facts = fact.get("facts") or {}
    out = {}
    for rank, name in enumerate(names):
        space, tag = name.split(":", 1) if ":" in name else ("us-gaap", name)
        units = ((facts.get(space) or {}).get(tag) or {}).get("units") or {}
        for unit, points in units.items():
            for point in points:
                if point.get("form") not in FORMS or point.get("val") is None or not point.get("end"):
                    continue
                key = (point.get("start"), point["end"])
                cand = (rank, point.get("filed") or "", point["val"])
                old = out.get(key)
                if old is None or cand[0] < old[0] or (cand[0] == old[0] and cand[1] > old[1]):
                    out[key] = cand
    return {(None if s is None else _date(s), _date(e)): (v, f) for (s, e), (_, f, v) in out.items()}


def _near(a, b):
    return abs((a - b).days) <= SLACK


def _ttm_at(points, end):
    """Trailing-twelve-month total for a flow ending on `end`, or None.

    Either a fiscal-year figure ends there, or a year-to-date figure does and
    TTM = last fiscal year + this YTD - the same YTD a year earlier.
    """
    durations = [(s, e, v) for (s, e), (v, _f) in points.items() if s is not None]
    for s, e, v in durations:
        if e == end and YEAR[0] <= (e - s).days <= YEAR[1]:
            return v
    for s, e, v in durations:
        if e != end or (e - s).days >= YEAR[0]:
            continue
        year = next((yv for ys, ye, yv in durations
                     if YEAR[0] <= (ye - ys).days <= YEAR[1] and 0 <= (s - ye).days <= SLACK), None)
        prior = next((pv for ps, pe, pv in durations
                      if _near(pe, e - dt.timedelta(days=365)) and _near(ps, s - dt.timedelta(days=365))
                      and abs((pe - ps).days - (e - s).days) <= SLACK), None)
        if year is not None and prior is not None:
            return year + v - prior
    return None


def _flow(fact, names):
    """(ttm, end, ttm a year earlier) for the latest period that can be totalled."""
    points = _points(fact, names)
    ends = sorted({e for (s, e) in points if s is not None}, reverse=True)
    for end in ends:
        value = _ttm_at(points, end)
        if value is None:
            continue
        prior = None
        for back in ends:
            if _near(back, end - dt.timedelta(days=365)):
                prior = _ttm_at(points, back)
                if prior is not None:
                    break
        return value, end, prior
    return None, None, None


def _instant(fact, names, as_of=None):
    """(value, end) of the latest balance-sheet style point, or Nones when there is
    none or it is more than STALE days older than as_of (a tag the filer dropped)."""
    points = _points(fact, names)
    if not points:
        return None, None
    (_s, end), (value, _f) = max(points.items(), key=lambda kv: (kv[0][1], kv[1][1]))
    if as_of is not None and (as_of - end).days > STALE:
        return None, None
    return value, end


def measures(fact, price):
    """earnings yield, fcf yield, debt/equity, revenue growth on trailing-twelve-month
    figures from the latest filing. Nones where the filing lacks it.

    as_of is the end of the latest revenue period (net income or cash flow if the
    company reports no revenue). None when no period can be dated.
    """
    revenue, rev_end, rev_prior = _flow(fact, TAGS["revenue"])
    income, inc_end, _ = _flow(fact, TAGS["net_income"])
    cfo, cfo_end, _ = _flow(fact, TAGS["cfo"])
    capex, _, _ = _flow(fact, TAGS["capex"])
    as_of = rev_end or inc_end or cfo_end
    debt, _ = _instant(fact, TAGS["debt"], as_of)
    equity, _ = _instant(fact, TAGS["equity"], as_of)
    shares, _ = _instant(fact, TAGS["shares"], as_of)
    growth = (revenue / rev_prior - 1) if revenue is not None and rev_prior else None
    market = (shares * price) if shares and price else None
    earnings_yield = (income / market) if income is not None and market else None
    fcf = None if cfo is None else cfo - (capex or 0)
    fcf_yield = (fcf / market) if fcf is not None and market else None
    debt_equity = (debt / equity) if debt is not None and equity else None
    return {
        "as_of": as_of.isoformat() if as_of else None,
        "earnings_yield": earnings_yield,
        "fcf_yield": fcf_yield,
        "debt_equity": debt_equity,
        "revenue_growth": growth,
    }


def sync(conn, info, sleeper=time.sleep, limit=None):
    if not EDGAR_USER_AGENT or "@" not in EDGAR_USER_AGENT:
        raise RuntimeError("Set EDGAR_USER_AGENT to a contact string that includes an email")
    headers = {"User-Agent": EDGAR_USER_AGENT, "Accept": "application/json"}
    stored = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT i.symbol, i.cik,
                      (SELECT close FROM mm.prices_daily p
                        WHERE p.symbol = i.symbol ORDER BY session DESC LIMIT 1) AS price
                 FROM mm.instruments i
                WHERE i.active AND i.kind = 'stock' AND i.cik IS NOT NULL
                ORDER BY i.symbol""")
        rows = cur.fetchall()
        if limit:
            rows = rows[:limit]
        failed = []
        for row in rows:
            try:
                fact = get_json(URL.format(cik=row["cik"]), headers=headers)
            except (RuntimeError, OSError, ValueError) as err:
                # One bad CIK (404, timeout, bad JSON) skips that name, not the run.
                print(f"fundamentals: {row['symbol']} (CIK {row['cik']}) skipped: {err}",
                      file=sys.stderr)
                failed.append(row["symbol"])
                sleeper(0.15)
                continue
            sleeper(0.15)
            got = measures(fact, float(row["price"]) if row["price"] else None)
            cur.execute(
                """INSERT INTO mm.raw_docs (source, source_id, payload)
                   VALUES ('edgar', %s, %s::jsonb)
                   ON CONFLICT (source, source_id) DO UPDATE
                     SET payload = EXCLUDED.payload, fetched_at = now()""",
                (f"facts:{row['cik']}", json.dumps({
                    "symbol": row["symbol"], "url": URL.format(cik=row["cik"]),
                    "measures": got}, default=str)))
            if not got["as_of"] or not any(
                    got[k] is not None for k in ("earnings_yield", "fcf_yield", "debt_equity", "revenue_growth")):
                continue
            cur.execute(
                """INSERT INTO mm.fundamentals
                       (symbol, as_of, earnings_yield, fcf_yield, debt_equity, revenue_growth, source)
                   VALUES (%s, %s, %s, %s, %s, %s, 'edgar')
                   ON CONFLICT (symbol, as_of) DO UPDATE
                     SET earnings_yield = EXCLUDED.earnings_yield,
                         fcf_yield = EXCLUDED.fcf_yield,
                         debt_equity = EXCLUDED.debt_equity,
                         revenue_growth = EXCLUDED.revenue_growth""",
                (row["symbol"], got["as_of"], got["earnings_yield"], got["fcf_yield"],
                 got["debt_equity"], got["revenue_growth"]))
            stored += 1
    if rows and len(failed) == len(rows):
        raise RuntimeError(f"companyfacts fetch failed for all {len(rows)} names; first: {failed[0]}")
    info["rows_in"] = stored
    info["message"] = f"{stored} fundamental rows"
    if failed:
        info["message"] += f"; {len(failed)} skipped (fetch failed): " + ", ".join(failed[:10])
    return stored
