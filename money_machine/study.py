"""Two years of daily shocks, and what fading them returned.

    python -m money_machine.study shocks

Prices only. The stock list was chosen with hindsight, and the printer says so.
"""
import datetime as dt
import statistics
import sys

from money_machine.stats import excess_stdev


def _aligned(stock, bench):
    other = {row["session"]: row for row in bench}
    out = []
    prev_s = prev_b = None
    for row in stock:
        b = other.get(row["session"])
        if prev_s and prev_b and b and b["close"] and row["close"] and b["open"] and row["open"]:
            excess = (row["close"] / prev_s - 1) - (b["close"] / prev_b - 1)
            out.append({
                "session": row["session"], "open": row["open"], "close": row["close"],
                "bench_open": b["open"], "bench_close": b["close"], "excess": excess,
            })
        if b and row["close"] and b["close"]:
            prev_s, prev_b = row["close"], b["close"]
    return out


def find_shocks(stock_rows, bench_rows):
    """Shocks defined only from data before that day. Each row can be faded later."""
    rows = _aligned(stock_rows, bench_rows)
    found = []
    for i, row in enumerate(rows):
        scale = excess_stdev(r["excess"] for r in rows[:i])
        if not scale:
            continue
        multiple = row["excess"] / scale
        if abs(multiple) <= 2:
            continue
        found.append({**row, "multiple": multiple, "index": i})
    return rows, found


def fade_results(rows, shocks):
    """For each shock, the fade's excess return over 1, 5 and 20 sessions."""
    out = []
    for shock in shocks:
        entry_i = shock["index"] + 1
        record = {"session": shock["session"], "multiple": shock["multiple"], "horizons": {}}
        for horizon in (1, 5, 20):
            exit_i = entry_i + horizon - 1
            if exit_i >= len(rows) or entry_i >= len(rows):
                continue
            entry, exit_ = rows[entry_i], rows[exit_i]
            if not entry["open"] or not entry["bench_open"]:
                continue
            stock_ret = exit_["close"] / entry["open"] - 1
            bench_ret = exit_["bench_close"] / entry["bench_open"] - 1
            excess = stock_ret - bench_ret
            # A down shock is faded by being long. An up shock is faded by being short.
            faded = excess if shock["multiple"] < 0 else -excess
            record["horizons"][horizon] = faded
        out.append(record)
    return out


def summarize(records, focus_symbols):
    """Buckets: focus or the rest, down shocks or up shocks, one horizon at a time."""
    buckets = {}
    for horizon in (1, 5, 20):
        for group in ("focus", "rest"):
            for side in ("down", "up"):
                values = []
                for record in records:
                    value = record["horizons"].get(horizon)
                    if value is None:
                        continue
                    in_focus = record.get("symbol") in focus_symbols
                    if (group == "focus") != in_focus:
                        continue
                    if (side == "down") != (record["multiple"] < 0):
                        continue
                    values.append(value)
                buckets[(horizon, group, side)] = _stats(values)
    return buckets


def _stats(values):
    if not values:
        return {"n": 0, "win": None, "mean": None, "median": None, "worst": None}
    return {
        "n": len(values),
        "win": sum(1 for v in values if v > 0) / len(values),
        "mean": sum(values) / len(values),
        "median": statistics.median(values),
        "worst": min(values),
    }


CAVEAT = ("The stock list was chosen with hindsight, and a shock here is price only. "
          "This says how often a fade paid, not why.")


def render(buckets):
    lines = [CAVEAT, ""]
    header = f"{'horizon':<8}{'group':<8}{'shock':<8}{'n':>6}{'won':>8}{'mean':>10}{'median':>10}{'worst':>10}"
    lines.append(header)
    for horizon in (1, 5, 20):
        for group in ("focus", "rest"):
            for side in ("down", "up"):
                stat = buckets[(horizon, group, side)]
                if not stat["n"]:
                    lines.append(f"{horizon:<8}{group:<8}{side:<8}{0:>6}{'—':>8}{'—':>10}{'—':>10}{'—':>10}")
                    continue
                lines.append(
                    f"{horizon:<8}{group:<8}{side:<8}{stat['n']:>6}"
                    f"{stat['win']:>8.0%}{stat['mean']:>10.1%}{stat['median']:>10.1%}{stat['worst']:>10.1%}")
    return "\n".join(lines)


def _load(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM mm.focus_stocks WHERE removed_at IS NULL")
        focus = {row["symbol"] for row in cur.fetchall()}
        cur.execute(
            """SELECT symbol, session, open, high, low, close
                 FROM mm.prices_daily ORDER BY symbol, session""")
        by_symbol = {}
        for row in cur.fetchall():
            by_symbol.setdefault(row["symbol"], []).append({
                "session": row["session"], "open": float(row["open"]), "close": float(row["close"]),
            })
        cur.execute("SELECT symbol, sector_etf FROM mm.instruments WHERE active")
        bench = {row["symbol"]: row["sector_etf"] or "SPY" for row in cur.fetchall()}
    return by_symbol, focus, bench


def compute(conn):
    by_symbol, focus, bench_of = _load(conn)
    records = []
    for symbol, rows in by_symbol.items():
        bench = bench_of.get(symbol) or "SPY"
        if symbol == bench or bench not in by_symbol:
            continue
        _aligned_rows, shocks = find_shocks(rows, by_symbol[bench])
        for record in fade_results(_aligned_rows, shocks):
            record["symbol"] = symbol
            records.append(record)
    return summarize(records, focus)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["shocks"]:
        print("Usage: python -m money_machine.study shocks", file=sys.stderr)
        return 2
    from money_machine.collectors.prices import backfill
    from money_machine.db import connect
    with connect() as conn:
        backfill(conn, days=730)
        conn.commit()
        print(render(compute(conn)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
