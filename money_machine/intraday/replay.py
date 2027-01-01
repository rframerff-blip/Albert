"""Replay a session from stored bars, then grade it. Live and replay call the same engine."""
import datetime as dt
import random
from zoneinfo import ZoneInfo

from blueprints.money.calendar import is_session, previous_session, session_close, sessions_in_range
from money_machine.intraday.engine import run
from money_machine.intraday.feed import FeedError, fetch_bars
from money_machine.intraday.grade import grade_event
from money_machine.intraday.levels import vwap_through
from money_machine.intraday.params import DEFAULT, VERSION
from money_machine.intraday.store import active_focus, insert_events, load_minutes, upsert_bars
from money_machine.signals.event_drift import _stdev

ET = ZoneInfo("America/New_York")


def session_window(session):
    """8:00 AM ET through the cash close, so pre-market highs and lows are kept."""
    close = session_close(session).astimezone(ET)
    start = dt.datetime.combine(session, dt.time(8, 0), ET)
    return start, close


def close_clock(session):
    return session_close(session).astimezone(ET).time()


def watch_on(conn, session):
    """Focus stocks that were on the list at any point during that session, plus benches."""
    start, end = session_window(session)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT f.symbol, f.bench
                 FROM mm.focus_stocks f
                WHERE f.added_at <= %s
                  AND (f.removed_at IS NULL OR f.removed_at > %s)
                ORDER BY f.symbol""",
            (end, start))
        rows = cur.fetchall()
    if not rows:
        rows = [{"symbol": r["symbol"], "bench": r["bench"]} for r in active_focus(conn)]
    return rows


def materialize(symbol, session, stock_minutes, bench_minutes, *, prior, bench_prior_close,
                stdev, prior_stock, prior_bench, session_close_t, source):
    """Engine events plus the four random baselines, ready to insert."""
    result = run(
        stock_minutes, bench_minutes, prior=prior, bench_prior_close=bench_prior_close,
        stdev=stdev, prior_stock_sessions=prior_stock, prior_bench_sessions=prior_bench,
        session_close=session_close_t,
    )
    events = []
    for event in result["events"]:
        detail = dict(event.get("detail") or {})
        atr = None
        if event["bar_index"] < len(result["atr"]):
            atr = result["atr"][event["bar_index"]]
        if atr is not None:
            detail["atr"] = atr
        events.append({
            "symbol": symbol,
            "session": session,
            "fired_at": event["fired_at"],
            "direction": event["direction"],
            "detector": event["detector"],
            "price": event["price"],
            "invalid_price": event["invalid_price"],
            "score": event["score"],
            "detail": detail,
            "params_version": VERSION,
        })
    events.extend(baselines(symbol, session, result["five"], result["atr"]))
    return events, result


def baselines(symbol, session, five, atrs):
    pool = []
    for index, bar in enumerate(five):
        clock = bar["ts"].astimezone(ET).time()
        if DEFAULT.baseline_start <= clock < DEFAULT.baseline_end and atrs[index]:
            pool.append((index, bar))
    out = []
    for k in range(DEFAULT.baseline_count):
        rng = random.Random(f"{symbol}:{session.isoformat()}:{k}")
        if not pool:
            break
        index, bar = pool[rng.randrange(len(pool))]
        direction = rng.choice([-1, 1])
        atr = atrs[index]
        invalid = bar["close"] - atr if direction == 1 else bar["close"] + atr
        end = bar["ts"].astimezone(ET) + dt.timedelta(minutes=5)
        out.append({
            "symbol": symbol, "session": session, "fired_at": end,
            "direction": direction, "detector": "baseline_random",
            "price": bar["close"], "invalid_price": invalid, "score": None,
            "detail": {"k": k, "atr": atr}, "params_version": VERSION,
        })
    return out


def _prior_daily(conn, symbol, session):
    prev = previous_session(session - dt.timedelta(days=1))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT high, low, close FROM mm.prices_daily WHERE symbol = %s AND session = %s",
            (symbol, prev))
        row = cur.fetchone()
    if not row:
        return {}, None
    return {"high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"])}, float(row["close"])


def _history(conn, symbol, session, feed, sessions=20):
    start = session - dt.timedelta(days=40)
    days = [day for day in sessions_in_range(start, session - dt.timedelta(days=1))]
    days = days[-sessions:]
    out = []
    for day in days:
        begin, end = session_window(day)
        bars = load_minutes(conn, symbol, begin, end, feed)
        if bars:
            out.append(bars)
    return out


def grade_session(conn, session):
    """Grade every ungraded event that day. Full-market bars when that feed was stored."""
    close_t = close_clock(session)
    graded = 0
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, symbol, fired_at, direction, invalid_price
                 FROM mm.turn_events
                WHERE session = %s AND graded_at IS NULL
                ORDER BY id""",
            (session,))
        rows = cur.fetchall()
    begin, end = session_window(session)
    cache = {}
    for row in rows:
        feed = _grade_feed(conn, row["symbol"], session)
        stock = cache.get((row["symbol"], feed))
        if stock is None:
            stock = load_minutes(conn, row["symbol"], begin, end, feed)
            cache[(row["symbol"], feed)] = stock
        bench_name = _bench(conn, row["symbol"])
        bench = cache.get((bench_name, feed))
        if bench is None:
            bench = load_minutes(conn, bench_name, begin, end, feed)
            cache[(bench_name, feed)] = bench
        fields = grade_event(
            {"fired_at": row["fired_at"], "direction": row["direction"],
             "invalid_price": float(row["invalid_price"]) if row["invalid_price"] is not None else None},
            stock, bench, close_t)
        if not fields:
            continue
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE mm.turn_events
                      SET entry_price = %s, ret_15m = %s, ret_60m = %s, ret_close = %s,
                          bench_ret_60m = %s, mfe_60m = %s, mae_60m = %s, stopped_at = %s,
                          r_60m = %s, r_close = %s, graded_at = now()
                    WHERE id = %s AND graded_at IS NULL""",
                (fields["entry_price"], fields["ret_15m"], fields["ret_60m"], fields["ret_close"],
                 fields["bench_ret_60m"], fields["mfe_60m"], fields["mae_60m"], fields["stopped_at"],
                 fields["r_60m"], fields["r_close"], row["id"]))
            graded += cur.rowcount
    return graded


def _grade_feed(conn, symbol, session):
    begin, end = session_window(session)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT feed FROM mm.bars_1m
                WHERE symbol = %s AND ts >= %s AND ts <= %s AND feed = 'sip' LIMIT 1""",
            (symbol, begin, end))
        if cur.fetchone():
            return "sip"
    return "iex"


def _bench(conn, symbol):
    with conn.cursor() as cur:
        cur.execute("SELECT bench FROM mm.focus_stocks WHERE symbol = %s", (symbol,))
        row = cur.fetchone()
        if row:
            return row["bench"]
        cur.execute("SELECT sector_etf FROM mm.instruments WHERE symbol = %s", (symbol,))
        inst = cur.fetchone()
    if inst and inst["sector_etf"]:
        return inst["sector_etf"]
    return "SPY"


def run_symbol(conn, symbol, bench, session, feed, source):
    begin, end = session_window(session)
    stock = load_minutes(conn, symbol, begin, end, feed)
    other = load_minutes(conn, bench, begin, end, feed)
    if not stock:
        return 0
    prior, _close = _prior_daily(conn, symbol, session)
    bench_prior, bench_close = _prior_daily(conn, bench, session)
    with conn.cursor() as cur:
        stdev = _stdev(cur, symbol, bench, session)
    events, _result = materialize(
        symbol, session, stock, other, prior=prior, bench_prior_close=bench_close,
        stdev=stdev, prior_stock=_history(conn, symbol, session, feed),
        prior_bench=_history(conn, bench, session, feed),
        session_close_t=close_clock(session), source=source,
    )
    return insert_events(conn, events, source)


def store_feed(conn, session, symbols, feed, fetcher=None):
    begin, end = session_window(session)
    fetcher = fetcher or fetch_bars
    bars = fetcher(symbols, begin, end, feed)
    for bar in bars:
        bar["symbol"] = bar["symbol"].upper()
    upsert_bars(conn, bars, feed)
    return len(bars)


def close_session(conn, session, info, fetcher=None):
    """Full-market bars, replay, baselines, grades. Falls back to IEX if SIP is refused."""
    if not is_session(session):
        info["message"] = "NYSE closed"
        return
    rows = watch_on(conn, session)
    symbols = sorted({r["symbol"] for r in rows} | {r["bench"] for r in rows} | {"SPY"})
    note = ""
    feed = "sip"
    try:
        count = store_feed(conn, session, symbols, "sip", fetcher)
    except FeedError as err:
        feed = "iex"
        count = store_feed(conn, session, symbols, "iex", fetcher)
        note = f" full-market bars refused ({err}); loaded IEX."
    made = 0
    for row in rows:
        made += run_symbol(conn, row["symbol"], row["bench"], session, feed, "replay")
    graded = grade_session(conn, session)
    compare = _compare(conn, session, [r["symbol"] for r in rows])
    info["rows_in"] = made
    info["message"] = (f"{session.isoformat()} {feed} {count} bars, {made} replay rows, "
                       f"{graded} graded.{note} {compare}").strip()


def close_pending(conn, info, only=None, today=None):
    """Every session since the last replay, through the last closed session."""
    from blueprints.money.calendar import session_closed_by
    if only is not None:
        sessions = [only]
    else:
        last_closed = session_closed_by(today)
        with conn.cursor() as cur:
            cur.execute("SELECT max(session) AS session FROM mm.turn_events WHERE source = 'replay'")
            row = cur.fetchone()
        start = row["session"] if row and row["session"] else last_closed
        if start > last_closed:
            sessions = []
        else:
            sessions = sessions_in_range(start, last_closed)
    if not sessions:
        info["message"] = "nothing due"
        return
    parts = []
    for session in sessions:
        sub = {}
        close_session(conn, session, sub)
        parts.append(sub.get("message") or session.isoformat())
    info["message"] = " | ".join(parts)[:900]
    info["rows_in"] = len(sessions)


def _compare(conn, session, symbols):
    begin, end = session_window(session)
    bits = []
    for symbol in symbols:
        iex = load_minutes(conn, symbol, begin, end, "iex")
        sip = load_minutes(conn, symbol, begin, end, "sip")
        if not iex or not sip:
            continue
        vw_i = vwap_through(iex, iex[-1]["ts"])
        vw_s = vwap_through(sip, sip[-1]["ts"])
        vol_i = sum(b["volume"] for b in iex)
        vol_s = sum(b["volume"] for b in sip)
        share = (vol_i / vol_s) if vol_s else 0
        if vw_i is None or vw_s is None:
            continue
        bits.append(f"{symbol} vwap {vw_i - vw_s:+.2f} iex {share:.1%}")
    return " ".join(bits)


def backfill(conn, start, info, fetcher=None, end=None):
    """One-time history. source = 'backfill'. end defaults to the last closed session."""
    from blueprints.money.calendar import session_closed_by
    end = end or session_closed_by()
    sessions = [day for day in sessions_in_range(start, end)]
    total = 0
    for session in sessions:
        rows = watch_on(conn, session) or [{"symbol": r["symbol"], "bench": r["bench"]} for r in active_focus(conn)]
        symbols = sorted({r["symbol"] for r in rows} | {r["bench"] for r in rows} | {"SPY"})
        feed = "sip"
        try:
            store_feed(conn, session, symbols, "sip", fetcher)
        except FeedError:
            feed = "iex"
            store_feed(conn, session, symbols, "iex", fetcher)
        for row in rows:
            total += run_symbol(conn, row["symbol"], row["bench"], session, feed, "backfill")
        grade_session(conn, session)
    info["rows_in"] = total
    info["message"] = f"backfill {start.isoformat()} to {end.isoformat()}: {total} rows"
    return total


def main(argv=None):
    import sys
    from money_machine.db import connect
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "--from" or len(args) < 2:
        print("Usage: python -m money_machine.intraday.replay --from 2026-06-01", file=sys.stderr)
        return 2
    start = dt.date.fromisoformat(args[1])
    info = {}
    with connect() as conn:
        backfill(conn, start, info)
        conn.commit()
    print(info["message"])
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
