"""Once a month, on the first session, rank stocks and call the top and bottom fifth.

Funds are excluded. A name needs all four measures: earnings yield, free-cash-flow
yield, debt/equity (lower is better), and revenue growth.
"""
from decimal import Decimal

from blueprints.money.calendar import is_session, next_entry_session


def _first_session_of_month(day):
    first = day.replace(day=1)
    if is_session(first):
        return first
    # next session on or after the first
    from blueprints.money.calendar import sessions_in_range
    import datetime as dt
    rows = sessions_in_range(first, first + dt.timedelta(days=10))
    return rows[0] if rows else None


def run(conn, info, now=None):
    entry = next_entry_session(now)
    if entry != _first_session_of_month(entry):
        info["rows_in"] = 0
        info["message"] = f"{entry.isoformat()} is not the first session of the month"
        return 0
    made = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT DISTINCT ON (f.symbol)
                      f.symbol, f.earnings_yield, f.fcf_yield, f.debt_equity, f.revenue_growth
                 FROM mm.fundamentals f
                 JOIN mm.instruments i ON i.symbol = f.symbol
                WHERE i.kind = 'stock' AND i.active
                  AND f.earnings_yield IS NOT NULL AND f.fcf_yield IS NOT NULL
                  AND f.debt_equity IS NOT NULL AND f.revenue_growth IS NOT NULL
                ORDER BY f.symbol, f.as_of DESC""")
        rows = cur.fetchall()
        if len(rows) < 5:
            info["rows_in"] = 0
            info["message"] = "not enough names with all four measures"
            return 0

        def ranks(key, reverse):
            ordered = sorted(rows, key=lambda r: r[key], reverse=reverse)
            return {row["symbol"]: i for i, row in enumerate(ordered)}

        score = {row["symbol"]: 0 for row in rows}
        for key, higher_better in (("earnings_yield", True), ("fcf_yield", True),
                                   ("debt_equity", False), ("revenue_growth", True)):
            for symbol, place in ranks(key, higher_better).items():
                score[symbol] += place
        ordered = sorted(score, key=score.get)
        cut = max(1, len(ordered) // 5)
        picks = [(symbol, 1) for symbol in ordered[:cut]] + [(symbol, -1) for symbol in ordered[-cut:]]
        for symbol, direction in picks:
            word = "top" if direction == 1 else "bottom"
            rationale = (f"Monthly quality-value rank is in the {word} fifth. "
                         "Wrong if the filing figures were stale or one-off.")
            for horizon in (5, 20):
                cur.execute(
                    """INSERT INTO mm.predictions
                           (signal, symbol, horizon, entry_session, direction, confidence, rationale)
                       VALUES ('quality_value', %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (signal, symbol, horizon, entry_session) DO NOTHING""",
                    (symbol, horizon, entry, direction, Decimal("0.55"), rationale))
                made += cur.rowcount
    info["rows_in"] = made
    info["message"] = f"{made} quality-value predictions"
    return made
