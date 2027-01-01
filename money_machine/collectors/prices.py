"""End-of-day prices from Massive (formerly Polygon). Free tier: 5 calls a minute.

Adjusted daily bars. The session date is the New York date of the bar.
"""
import datetime as dt
import time
from zoneinfo import ZoneInfo

from money_machine.collectors.http import get_json
from money_machine.config import MASSIVE_API_KEY

ET = ZoneInfo("America/New_York")
URL = "https://api.polygon.io/v2/aggs/ticker/{symbol}/range/1/day/{start}/{end}"


def session_of(millis):
    moment = dt.datetime.fromtimestamp(millis / 1000, dt.timezone.utc).astimezone(ET)
    return moment.date()


def rows_from_payload(symbol, payload):
    out = []
    for bar in payload.get("results") or []:
        if not all(k in bar for k in ("o", "h", "l", "c", "t")):
            continue
        out.append({
            "symbol": symbol,
            "session": session_of(bar["t"]),
            "open": bar["o"], "high": bar["h"], "low": bar["l"], "close": bar["c"],
            "volume": bar.get("v"),
            "source": "massive",
        })
    return out


def fetch_symbol(symbol, start, end, api_key, pause, sleeper=time.sleep):
    payload = get_json(
        URL.format(symbol=symbol, start=start.isoformat(), end=end.isoformat()),
        {"adjusted": "true", "sort": "asc", "limit": 50000, "apiKey": api_key})
    sleeper(pause)
    status = payload.get("status")
    if status not in (None, "OK", "DELAYED"):
        raise RuntimeError(f"{symbol}: {payload.get('error') or status}")
    return rows_from_payload(symbol, payload)


def sync(conn, info, pause=13, sleeper=time.sleep, today=None):
    """Pull from the day after the newest bar, or 120 calendar days on a first run."""
    if not MASSIVE_API_KEY:
        raise RuntimeError("MASSIVE_API_KEY is not set (POLYGON_API_KEY is accepted too)")
    today = today or dt.datetime.now(ET).date()
    written = 0
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM mm.instruments WHERE active ORDER BY symbol")
        symbols = [row["symbol"] for row in cur.fetchall()]
        for symbol in symbols:
            cur.execute("SELECT max(session) AS latest FROM mm.prices_daily WHERE symbol = %s", (symbol,))
            latest = cur.fetchone()["latest"]
            start = (latest + dt.timedelta(days=1)) if latest else (today - dt.timedelta(days=120))
            if start > today:
                continue
            for row in fetch_symbol(symbol, start, today, MASSIVE_API_KEY, pause, sleeper):
                cur.execute(
                    """INSERT INTO mm.prices_daily
                           (symbol, session, open, high, low, close, volume, source)
                       VALUES (%(symbol)s, %(session)s, %(open)s, %(high)s, %(low)s,
                               %(close)s, %(volume)s, %(source)s)
                       ON CONFLICT (symbol, session) DO NOTHING""",
                    row)
                written += cur.rowcount
    info["rows_in"] = written
    info["message"] = f"{written} new bars"
    return written


def backfill(conn, days=730, pause=13, sleeper=time.sleep, today=None):
    """Pull `days` of daily bars for every active symbol. Free-tier pace is 5 calls a minute."""
    if not MASSIVE_API_KEY:
        raise RuntimeError("MASSIVE_API_KEY is not set (POLYGON_API_KEY is accepted too)")
    today = today or dt.datetime.now(ET).date()
    start = today - dt.timedelta(days=days)
    written = 0
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM mm.instruments WHERE active ORDER BY symbol")
        for row in cur.fetchall():
            for bar in fetch_symbol(row["symbol"], start, today, MASSIVE_API_KEY, pause, sleeper):
                cur.execute(
                    """INSERT INTO mm.prices_daily
                           (symbol, session, open, high, low, close, volume, source)
                       VALUES (%(symbol)s, %(session)s, %(open)s, %(high)s, %(low)s,
                               %(close)s, %(volume)s, %(source)s)
                       ON CONFLICT (symbol, session) DO NOTHING""",
                    bar)
                written += cur.rowcount
    return written
