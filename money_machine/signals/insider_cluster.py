"""Two or more insiders buying, $100k or more, inside 30 days. Sells are ignored.

10b5-1 plans are dropped at extraction, so they never get here.
"""
import datetime as dt
from decimal import Decimal

from blueprints.money.calendar import next_entry_session


def run(conn, info, now=None):
    entry = next_entry_session(now)
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol,
                      count(DISTINCT detail->>'owner') AS owners,
                      COALESCE(SUM(magnitude), 0) AS dollars
                 FROM mm.events
                WHERE event_type = 'insider_buy' AND public_at >= %s AND symbol IS NOT NULL
                GROUP BY symbol
               HAVING count(DISTINCT detail->>'owner') >= 2
                  AND COALESCE(SUM(magnitude), 0) >= 100000""",
            (since,))
        clusters = cur.fetchall()
        for row in clusters:
            rationale = (f"{row['owners']} insiders bought ${float(row['dollars']):,.0f} "
                         "in 30 days. Wrong if the cluster is plans we failed to exclude.")
            for horizon in (5, 20):
                cur.execute(
                    """INSERT INTO mm.predictions
                           (signal, symbol, horizon, entry_session, direction, confidence, rationale)
                       VALUES ('insider_cluster', %s, %s, %s, 1, %s, %s)
                       ON CONFLICT (signal, symbol, horizon, entry_session) DO NOTHING""",
                    (row["symbol"], horizon, entry, Decimal("0.60"), rationale))
                made += cur.rowcount
    info["rows_in"] = made
    info["message"] = f"{made} insider-cluster predictions"
    return made
