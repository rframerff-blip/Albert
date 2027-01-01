"""Read and write the turn tables. Jobs use the owner connection."""
import datetime as dt
import json

from money_machine.intraday.params import VERSION


def upsert_bars(conn, bars, feed):
    written = 0
    with conn.cursor() as cur:
        for bar in bars:
            cur.execute(
                """INSERT INTO mm.bars_1m (symbol, ts, feed, open, high, low, close, volume)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (symbol, ts, feed) DO UPDATE
                     SET open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
                         close = EXCLUDED.close, volume = EXCLUDED.volume""",
                (bar["symbol"], bar["ts"], feed, bar["open"], bar["high"], bar["low"],
                 bar["close"], bar["volume"]))
            written += 1
    return written


def load_minutes(conn, symbol, start, end, feed):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT ts, open, high, low, close, volume
                 FROM mm.bars_1m
                WHERE symbol = %s AND feed = %s AND ts >= %s AND ts <= %s
                ORDER BY ts""",
            (symbol, feed, start, end))
        return [_float_bar(row) for row in cur.fetchall()]


def _float_bar(row):
    return {
        "ts": row["ts"], "open": float(row["open"]), "high": float(row["high"]),
        "low": float(row["low"]), "close": float(row["close"]), "volume": int(row["volume"]),
    }


def insert_events(conn, events, source):
    """Write events. A second write of the same event changes nothing."""
    made = 0
    with conn.cursor() as cur:
        for event in events:
            cur.execute(
                """INSERT INTO mm.turn_events
                       (symbol, session, fired_at, direction, detector, source,
                        params_version, price, invalid_price, score, detail)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                   ON CONFLICT (symbol, fired_at, direction, detector, source, params_version)
                   DO NOTHING""",
                (event["symbol"], event["session"], event["fired_at"], event["direction"],
                 event["detector"], source, event.get("params_version", VERSION),
                 event["price"], event.get("invalid_price"), event.get("score"),
                 json.dumps(event.get("detail") or {})))
            made += cur.rowcount
    return made


def active_focus(conn):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT f.symbol, f.bench, f.added_at, f.removed_at, i.name, i.sector_etf
                 FROM mm.focus_stocks f
                 JOIN mm.instruments i ON i.symbol = f.symbol
                WHERE f.removed_at IS NULL
                ORDER BY f.symbol""")
        return cur.fetchall()


def power_on(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM mm.settings WHERE key = 'turns_power'")
        row = cur.fetchone()
    if row is None:
        return True
    return bool(row["value"])


def setting_number(conn, key):
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM mm.settings WHERE key = %s", (key,))
        row = cur.fetchone()
    if row is None or row["value"] is None:
        return None
    return float(row["value"])
