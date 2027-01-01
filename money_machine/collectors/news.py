"""Finnhub company news for the focus list. Headlines are stored, not scored.

Endpoint checked 2026-11-29: GET https://finnhub.io/api/v1/company-news
?symbol=&from=YYYY-MM-DD&to=YYYY-MM-DD  (token query or X-Finnhub-Token).
Free tier: 60 calls a minute. Each article has an id.
"""
import datetime as dt
import json
from zoneinfo import ZoneInfo

from money_machine.collectors.http import get_json
from money_machine.config import FINNHUB_API_KEY

ET = ZoneInfo("America/New_York")
URL = "https://finnhub.io/api/v1/company-news"


def fetch_symbol(symbol, start, end, api_key, getter=None):
    getter = getter or (lambda url, params, headers: get_json(url, params, headers=headers))
    payload = getter(
        URL,
        {"symbol": symbol, "from": start.isoformat(), "to": end.isoformat()},
        {"X-Finnhub-Token": api_key},
    )
    if isinstance(payload, dict):
        raise RuntimeError(payload.get("error") or "unexpected Finnhub reply")
    return payload or []


def sync(conn, info, symbols=None, getter=None, today=None):
    if getter is None and not FINNHUB_API_KEY:
        raise RuntimeError("FINNHUB_API_KEY is not set")
    today = today or dt.datetime.now(ET).date()
    start = today - dt.timedelta(days=1)
    with conn.cursor() as cur:
        if symbols is None:
            cur.execute("SELECT symbol FROM mm.focus_stocks WHERE removed_at IS NULL ORDER BY symbol")
            symbols = [row["symbol"] for row in cur.fetchall()]
        stored = 0
        for symbol in symbols:
            articles = fetch_symbol(symbol, start, today, FINNHUB_API_KEY, getter)
            for article in articles:
                if not article.get("id") or not article.get("headline"):
                    continue
                source_id = str(article["id"])
                published = dt.datetime.fromtimestamp(int(article.get("datetime") or 0), dt.timezone.utc)
                cur.execute(
                    """INSERT INTO mm.raw_docs (source, source_id, published_at, payload)
                       VALUES ('finnhub', %s, %s, %s::jsonb)
                       ON CONFLICT (source, source_id) DO NOTHING""",
                    (source_id, published, json.dumps({
                        "symbol": symbol,
                        "headline": article.get("headline"),
                        "publisher": article.get("source"),
                        "url": article.get("url"),
                        "summary": article.get("summary"),
                    })))
                if cur.rowcount == 0:
                    continue
                cur.execute("SELECT id FROM mm.raw_docs WHERE source = 'finnhub' AND source_id = %s", (source_id,))
                raw_id = cur.fetchone()["id"]
                cur.execute(
                    """INSERT INTO mm.events
                           (raw_doc_id, symbol, event_type, public_at, direction, extracted_by, detail)
                       VALUES (%s, %s, 'news', %s, 0, 'finnhub', %s::jsonb)""",
                    (raw_id, symbol, published, json.dumps({
                        "headline": article.get("headline"),
                        "publisher": article.get("source"),
                        "url": article.get("url"),
                        "published": published.isoformat(),
                    })))
                stored += 1
    info["rows_in"] = stored
    info["message"] = f"{stored} new headlines"
    return stored
