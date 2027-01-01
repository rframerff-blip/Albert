"""baseline_coin and baseline_mom20. The bar every other signal has to clear.

Coin is reproducible: the seed is the symbol and the entry session.
Momentum is the sign of the last 20 sessions' excess return versus the
name's benchmark (its sector ETF, or SPY when it has none).
"""
import random
from decimal import Decimal

from blueprints.money.calendar import next_entry_session


def _insert(cur, signal, symbol, horizon, entry, direction, confidence, rationale):
    cur.execute(
        """INSERT INTO mm.predictions
               (signal, symbol, horizon, entry_session, direction, confidence, rationale)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (signal, symbol, horizon, entry_session) DO NOTHING""",
        (signal, symbol, horizon, entry, direction, confidence, rationale))
    return cur.rowcount


def _closes(cur, symbol, n):
    cur.execute(
        """SELECT close FROM mm.prices_daily
            WHERE symbol = %s ORDER BY session DESC LIMIT %s""",
        (symbol, n))
    return [row["close"] for row in cur.fetchall()]


def run(conn, info, now=None):
    entry = next_entry_session(now)
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, sector_etf FROM mm.instruments
                WHERE active ORDER BY symbol""")
        names = cur.fetchall()
        for row in names:
            symbol = row["symbol"]
            bench = row["sector_etf"] or "SPY"
            for horizon in (5, 20):
                rng = random.Random(f"{symbol}:{entry.isoformat()}:{horizon}")
                direction = rng.choice([-1, 1])
                made += _insert(cur, "baseline_coin", symbol, horizon, entry, direction,
                                Decimal("0.50"), "Coin flip, seeded by symbol and session.")
            closes = _closes(cur, symbol, 21)
            bench_closes = _closes(cur, bench, 21)
            if symbol == bench or len(closes) < 21 or len(bench_closes) < 21:
                continue
            if not closes[-1] or not bench_closes[-1]:
                continue
            name_ret = closes[0] / closes[-1] - 1
            bench_ret = bench_closes[0] / bench_closes[-1] - 1
            excess = name_ret - bench_ret
            if excess == 0:
                continue
            direction = 1 if excess > 0 else -1
            rationale = f"Last 20 sessions excess vs {bench} was {float(excess):+.1%}."
            for horizon in (5, 20):
                made += _insert(cur, "baseline_mom20", symbol, horizon, entry, direction,
                                Decimal("0.55"), rationale)
    info["rows_in"] = made
    info["message"] = f"{made} baseline predictions for {entry.isoformat()}"
    return made
