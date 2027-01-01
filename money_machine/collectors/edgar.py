"""SEC EDGAR: ticker→CIK, then recent 8-K, Form 4, and 13D/G for the universe.

Free. At most 10 requests a second, and every request sends a contact User-Agent.
"""
import json
import time

from money_machine.collectors.http import get_json, get_text
from money_machine.config import EDGAR_USER_AGENT

TICKERS = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVES = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"
WANT = {"4", "8-K", "8-K/A", "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A"}


def _headers():
    if not EDGAR_USER_AGENT or "@" not in EDGAR_USER_AGENT:
        raise RuntimeError("Set EDGAR_USER_AGENT to a contact string that includes an email")
    return {"User-Agent": EDGAR_USER_AGENT, "Accept": "application/json"}


def _pad(cik):
    return str(cik).zfill(10)


def sync(conn, info, lookback_days=4, max_docs=30, sleeper=time.sleep, symbols=None):
    headers = _headers()
    payload = get_json(TICKERS, headers=headers)
    sleeper(0.15)
    by_ticker = {}
    for item in payload.values():
        ticker = (item.get("ticker") or "").upper()
        if ticker:
            by_ticker[ticker] = _pad(item.get("cik_str") or "")
    updated = stored = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, cik FROM mm.instruments
                WHERE active AND kind = 'stock' ORDER BY symbol""")
        names = cur.fetchall()
        if symbols is not None:
            wanted = {s.upper() for s in symbols}
            names = [row for row in names if row["symbol"] in wanted]
        for row in names:
            cik = by_ticker.get(row["symbol"])
            if cik and cik != row["cik"]:
                cur.execute("UPDATE mm.instruments SET cik = %s WHERE symbol = %s", (cik, row["symbol"]))
                updated += 1
        cur.execute(
            """SELECT symbol, cik FROM mm.instruments
                WHERE active AND cik IS NOT NULL AND kind = 'stock'""")
        rows = cur.fetchall()
        if symbols is not None:
            wanted = {s.upper() for s in symbols}
            rows = [row for row in rows if row["symbol"] in wanted]
        for row in rows:
            if stored >= max_docs:
                break
            sub = get_json(SUBMISSIONS.format(cik=row["cik"]), headers=headers)
            sleeper(0.15)
            source_id = f"submissions:{row['cik']}"
            cur.execute(
                """INSERT INTO mm.raw_docs (source, source_id, payload)
                   VALUES ('edgar', %s, %s::jsonb)
                   ON CONFLICT (source, source_id) DO UPDATE SET payload = EXCLUDED.payload,
                                                                  fetched_at = now()""",
                (source_id, json.dumps(sub)))
            recent = (sub.get("filings") or {}).get("recent") or {}
            forms = recent.get("form") or []
            dates = recent.get("filingDate") or []
            accessions = recent.get("accessionNumber") or []
            docs = recent.get("primaryDocument") or []
            for form, day, acc, doc in zip(forms, dates, accessions, docs):
                if stored >= max_docs or form not in WANT:
                    continue
                if day < _cutoff(lookback_days):
                    continue
                doc_id = f"{acc}:{doc}"
                cur.execute("SELECT 1 FROM mm.raw_docs WHERE source = 'edgar' AND source_id = %s", (doc_id,))
                if cur.fetchone():
                    continue
                url = ARCHIVES.format(cik=str(int(row["cik"])), acc=acc.replace("-", ""), doc=doc)
                try:
                    text = get_text(url, headers=headers)
                except Exception:
                    continue
                sleeper(0.15)
                cur.execute(
                    """INSERT INTO mm.raw_docs (source, source_id, published_at, payload)
                       VALUES ('edgar', %s, %s, %s::jsonb)
                       ON CONFLICT (source, source_id) DO NOTHING""",
                    (doc_id, day, json.dumps({
                        "symbol": row["symbol"], "form": form, "filed": day,
                        "url": url, "text": text[:200000]})))
                stored += 1
    info["rows_in"] = stored
    info["message"] = f"{updated} CIKs updated, {stored} new filings"
    return stored


def _cutoff(days):
    import datetime as dt
    return (dt.date.today() - dt.timedelta(days=days)).isoformat()
