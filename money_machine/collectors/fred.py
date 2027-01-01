"""FRED series for the brief. Free, needs FRED_API_KEY. Stored as raw_docs, not prices."""
import json

from money_machine.collectors.http import get_json
from money_machine.config import FRED_API_KEY, FRED_SERIES

URL = "https://api.stlouisfed.org/fred/series/observations"


def sync(conn, info):
    if not FRED_API_KEY:
        raise RuntimeError("FRED_API_KEY is not set")
    stored = 0
    with conn.cursor() as cur:
        for series in FRED_SERIES:
            payload = get_json(URL, {
                "series_id": series, "api_key": FRED_API_KEY, "file_type": "json",
                "sort_order": "desc", "limit": 8,
            })
            cur.execute(
                """INSERT INTO mm.raw_docs (source, source_id, payload)
                   VALUES ('fred', %s, %s::jsonb)
                   ON CONFLICT (source, source_id) DO UPDATE
                     SET payload = EXCLUDED.payload, fetched_at = now()""",
                (series, json.dumps(payload)))
            stored += 1
    info["rows_in"] = stored
    info["message"] = f"{stored} FRED series"
    return stored
