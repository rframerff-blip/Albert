"""Rule extraction from EDGAR text the collector stored. Qwen is not used here.

8-K items 2.02, 5.02, and 1.01 become events. Form 4 open-market purchases
(code P), excluding 10b5-1 plan trades, become insider_buy events.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
_ITEM = re.compile(r"item\s+(2\.02|5\.02|1\.01)\b", re.I)
_CODE = re.compile(r"<transactionCode>\s*([A-Z])\s*</transactionCode>", re.I)
_ACQUIRED = re.compile(r"<transactionAcquiredDisposedCode>\s*([AD])\s*</transactionAcquiredDisposedCode>", re.I)
_SHARES = re.compile(r"<transactionShares>.*?<value>\s*([0-9.]+)\s*</value>", re.I | re.S)
_PRICE = re.compile(r"<transactionPricePerShare>.*?<value>\s*([0-9.]+)\s*</value>", re.I | re.S)
_OWNER = re.compile(r"<rptOwnerName>\s*([^<]+)\s*</rptOwnerName>", re.I)
_PLAN = re.compile(r"10b5-1", re.I)


def _exists(cur, raw_id, event_type):
    cur.execute(
        "SELECT 1 FROM mm.events WHERE raw_doc_id = %s AND event_type = %s LIMIT 1",
        (raw_id, event_type))
    return cur.fetchone() is not None


def _public_at(filed):
    if isinstance(filed, dt.datetime):
        return filed if filed.tzinfo else filed.replace(tzinfo=ET)
    if isinstance(filed, dt.date):
        return dt.datetime.combine(filed, dt.time(16, 0), ET)
    return dt.datetime.combine(dt.date.fromisoformat(str(filed)[:10]), dt.time(16, 0), ET)


def extract(conn, info):
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, payload, published_at FROM mm.raw_docs
                WHERE source = 'edgar' AND payload ? 'text'
                ORDER BY id""")
        docs = cur.fetchall()
        for doc in docs:
            payload = doc["payload"]
            text = payload.get("text") or ""
            symbol = payload.get("symbol")
            form = payload.get("form") or ""
            filed = doc["published_at"] or payload.get("filed")
            if not symbol or not filed:
                continue
            if form.startswith("8-K"):
                for item in sorted(set(_ITEM.findall(text))):
                    event_type = f"8k_{item}"
                    if _exists(cur, doc["id"], event_type):
                        continue
                    cur.execute(
                        """INSERT INTO mm.events
                               (raw_doc_id, symbol, event_type, public_at, direction,
                                extracted_by, detail)
                           VALUES (%s, %s, %s, %s, 0, 'rule:8k-item', %s::jsonb)""",
                        (doc["id"], symbol, event_type, _public_at(filed),
                         '{"item": "%s"}' % item))
                    made += 1
            elif form == "4" or form.startswith("4"):
                if _PLAN.search(text):
                    continue
                codes = _CODE.findall(text)
                acquired = _ACQUIRED.findall(text)
                if "P" not in codes or (acquired and "A" not in acquired):
                    continue
                if _exists(cur, doc["id"], "insider_buy"):
                    continue
                shares = _SHARES.search(text)
                price = _PRICE.search(text)
                dollars = None
                if shares and price:
                    dollars = float(shares.group(1)) * float(price.group(1))
                owner = _OWNER.search(text)
                cur.execute(
                    """INSERT INTO mm.events
                           (raw_doc_id, symbol, event_type, public_at, direction,
                            magnitude, extracted_by, detail)
                       VALUES (%s, %s, 'insider_buy', %s, 1, %s, 'rule:form4-P', %s::jsonb)""",
                    (doc["id"], symbol, _public_at(filed), dollars,
                     '{"owner": "%s"}' % ((owner.group(1).strip().replace('"', "")) if owner else "")))
                made += 1
    info["rows_in"] = made
    info["message"] = f"{made} events"
    return made
