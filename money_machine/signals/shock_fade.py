"""Fade a day that moved more than twice a normal day. The opposite of event_drift."""
import datetime as dt
import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from blueprints.money.calendar import next_entry_session, previous_session
from money_machine.signals.event_drift import _close_open, _stdev

ET = ZoneInfo("America/New_York")


def run(conn, info, now=None):
    nxt = next_entry_session(now)
    shock_day = previous_session(nxt - dt.timedelta(days=1))
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, sector_etf FROM mm.instruments
                WHERE active ORDER BY symbol""")
        names = cur.fetchall()
        for row in names:
            symbol = row["symbol"]
            bench = row["sector_etf"] or "SPY"
            if symbol == bench:
                continue
            scale = _stdev(cur, symbol, bench, shock_day)
            name = _close_open(cur, symbol, shock_day)
            other = _close_open(cur, bench, shock_day)
            prev = _prev_close(cur, symbol, shock_day)
            prev_b = _prev_close(cur, bench, shock_day)
            if not scale or not name or not other or not prev or not prev_b:
                continue
            excess = (float(name["close"]) / float(prev) - 1) - (float(other["close"]) / float(prev_b) - 1)
            multiple = excess / scale
            if abs(multiple) <= 2:
                continue
            items, headlines = _story(cur, symbol, shock_day)
            cur.execute(
                """INSERT INTO mm.events
                       (symbol, event_type, public_at, direction, magnitude, extracted_by, detail)
                   SELECT %s, 'price_shock', %s, %s, %s, 'rule:price-shock', %s::jsonb
                    WHERE NOT EXISTS (
                      SELECT 1 FROM mm.events
                       WHERE symbol = %s AND event_type = 'price_shock'
                         AND public_at::date = %s)""",
                (symbol, _shock_time(shock_day), 1 if excess > 0 else -1, multiple,
                 json.dumps({
                     "multiple": round(multiple, 2),
                     "eight_k": items,
                     "headlines": headlines,
                     "bench": bench,
                 }), symbol, shock_day))
            direction = -1 if excess > 0 else 1
            rationale = (f"Moved {multiple:+.1f} times a normal day versus {bench}. "
                         "Fading it. Wrong if the move was the start of a larger one.")
            for horizon in (5, 20):
                cur.execute(
                    """INSERT INTO mm.predictions
                           (signal, symbol, horizon, entry_session, direction, confidence, rationale)
                       VALUES ('shock_fade', %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (signal, symbol, horizon, entry_session) DO NOTHING""",
                    (symbol, horizon, nxt, direction, Decimal("0.55"), rationale))
                made += cur.rowcount
    info["rows_in"] = made
    info["message"] = f"{made} shock-fade predictions"
    return made


def _prev_close(cur, symbol, session):
    cur.execute(
        """SELECT close FROM mm.prices_daily
            WHERE symbol = %s AND session < %s
            ORDER BY session DESC LIMIT 1""",
        (symbol, session))
    row = cur.fetchone()
    return None if row is None else row["close"]


def _story(cur, symbol, session):
    cur.execute(
        """SELECT event_type FROM mm.events
            WHERE symbol = %s AND event_type LIKE '8k_%%'
              AND public_at::date = %s""",
        (symbol, session))
    items = sorted({row["event_type"].replace("8k_", "") for row in cur.fetchall()})
    cur.execute(
        """SELECT count(*) AS n FROM mm.events
            WHERE symbol = %s AND event_type = 'news' AND public_at::date = %s""",
        (symbol, session))
    return items, cur.fetchone()["n"]


def _shock_time(session):
    return dt.datetime.combine(session, dt.time(16, 0), ET)
