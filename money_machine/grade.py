"""Fill a prediction once, after its exit session has closed. Splits and dividends
are ignored in v1: the return is exit close / entry open − 1, on adjusted prices.
"""
from blueprints.money.calendar import exit_session, session_closed_by


def _px(cur, symbol, session, column):
    if symbol is None or session is None:
        return None
    cur.execute(
        f"SELECT {column} AS v FROM mm.prices_daily WHERE symbol = %s AND session = %s",
        (symbol, session))
    row = cur.fetchone()
    return None if row is None else row["v"]


def grade_ready(conn, now=None):
    """Grade every prediction whose exit close is already in the price table.

    Returns how many rows were graded. Missing prices are left for the next run.
    """
    closed = session_closed_by(now)
    graded = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT p.id, p.symbol, p.horizon, p.entry_session, i.sector_etf
                 FROM mm.predictions p
                 JOIN mm.instruments i ON i.symbol = p.symbol
                WHERE p.graded_at IS NULL
                ORDER BY p.entry_session, p.id""")
        rows = cur.fetchall()
        for row in rows:
            exit_day = exit_session(row["entry_session"], row["horizon"])
            if exit_day > closed:
                continue
            entry_open = _px(cur, row["symbol"], row["entry_session"], "open")
            exit_close = _px(cur, row["symbol"], exit_day, "close")
            spy_open = _px(cur, "SPY", row["entry_session"], "open")
            spy_close = _px(cur, "SPY", exit_day, "close")
            sector = row["sector_etf"]
            sec_open = _px(cur, sector, row["entry_session"], "open") if sector else None
            sec_close = _px(cur, sector, exit_day, "close") if sector else None
            if not (entry_open and exit_close and spy_open and spy_close):
                continue
            if entry_open == 0 or spy_open == 0:
                continue
            ret = exit_close / entry_open - 1
            ret_spy = spy_close / spy_open - 1
            ret_sector = None
            if sector and sec_open and sec_close and sec_open != 0:
                ret_sector = sec_close / sec_open - 1
            cur.execute(
                """UPDATE mm.predictions
                      SET exit_session = %s, ret = %s, ret_spy = %s, ret_sector = %s,
                          graded_at = now()
                    WHERE id = %s AND graded_at IS NULL""",
                (exit_day, ret, ret_spy, ret_sector, row["id"]))
            graded += cur.rowcount
    return graded
