"""Continuation after an 8-K reaction bigger than twice the usual daily excess.

The reaction is the first full session after the filing. The call, if any, is
for the session after that, so it is locked with the reaction already known.
"""
from decimal import Decimal

from blueprints.money.calendar import add_sessions, next_entry_session
from money_machine.stats import excess_stdev


def _close_open(cur, symbol, session):
    cur.execute(
        "SELECT open, close FROM mm.prices_daily WHERE symbol = %s AND session = %s",
        (symbol, session))
    return cur.fetchone()


def _stdev(cur, symbol, bench, before, n=60):
    cur.execute(
        """SELECT n.session,
                  n.close / NULLIF(lag(n.close) OVER (ORDER BY n.session), 0) - 1 AS nret,
                  b.close / NULLIF(lag(b.close) OVER (ORDER BY b.session), 0) - 1 AS bret
             FROM mm.prices_daily n
             JOIN mm.prices_daily b ON b.symbol = %s AND b.session = n.session
            WHERE n.symbol = %s AND n.session < %s
            ORDER BY n.session DESC
            LIMIT %s""",
        (bench, symbol, before, n + 1))
    excess = []
    for row in cur.fetchall():
        if row["nret"] is None or row["bret"] is None:
            continue
        excess.append(float(row["nret"] - row["bret"]))
    return excess_stdev(excess)


def run(conn, info, now=None):
    nxt = next_entry_session(now)
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT e.id, e.symbol, e.public_at, i.sector_etf
                 FROM mm.events e
                 JOIN mm.instruments i ON i.symbol = e.symbol
                WHERE e.event_type IN ('8k_2.02', '8k_5.02', '8k_1.01')
                ORDER BY e.public_at""")
        events = cur.fetchall()
        for event in events:
            # First full session is the next open after the filing.
            reaction = next_entry_session(event["public_at"])
            if reaction >= nxt:
                continue                      # the reaction session has not closed yet
            follow = add_sessions(reaction, 1)
            if follow != nxt:
                continue                      # only lock a call for the coming session
            bench = event["sector_etf"] or "SPY"
            name = _close_open(cur, event["symbol"], reaction)
            other = _close_open(cur, bench, reaction)
            if not name or not other or not name["open"] or not other["open"]:
                continue
            excess = (name["close"] / name["open"] - 1) - (other["close"] / other["open"] - 1)
            scale = _stdev(cur, event["symbol"], bench, reaction)
            if scale is None or scale == 0 or abs(float(excess)) <= 2 * scale:
                continue
            direction = 1 if excess > 0 else -1
            rationale = (f"First full session after the 8-K moved {float(excess):+.1%} vs {bench}, "
                         f"more than twice the usual daily excess. Wrong if that session was a one-off.")
            for horizon in (5, 20):
                cur.execute(
                    """INSERT INTO mm.predictions
                           (signal, symbol, horizon, entry_session, direction, confidence,
                            rationale, event_ids)
                       VALUES ('event_drift', %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (signal, symbol, horizon, entry_session) DO NOTHING""",
                    (event["symbol"], horizon, nxt, direction, Decimal("0.60"),
                     rationale, [event["id"]]))
                made += cur.rowcount
    info["rows_in"] = made
    info["message"] = f"{made} event-drift predictions"
    return made
