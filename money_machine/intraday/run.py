"""The live turn process. One process per session, started at 9:15 AM ET.

    python -m money_machine.intraday.run
"""
import datetime as dt
import time
from zoneinfo import ZoneInfo

from blueprints.money.calendar import is_session, session_close, session_open
from money_machine.db import connect
from money_machine.intraday.alerts import deliver, format_alert
from money_machine.intraday.engine import run
from money_machine.intraday.feed import BACKOFF, FeedError, MinuteStream, fetch_bars
from money_machine.intraday.replay import close_clock
from money_machine.intraday.store import (
    active_focus, insert_events, load_minutes, power_on, setting_number, upsert_bars,
)
from money_machine.signals.event_drift import _stdev

ET = ZoneInfo("America/New_York")


def subscription(conn):
    rows = active_focus(conn)
    symbols = {row["symbol"] for row in rows} | {row["bench"] for row in rows} | {"SPY"}
    return rows, sorted(symbols)


def serve(now_fn=None, sleeper=time.sleep, stream=None, fetcher=None, alerter=None):
    """Run until 10 minutes after the close. Does nothing on a holiday."""
    now_fn = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    today = now_fn().astimezone(ET).date()
    if not is_session(today):
        _finish_job(_open_job(today), "ok", "NYSE closed")
        return
    job_id = _open_job(today)
    stream = stream if stream is not None else MinuteStream()
    fetcher = fetcher or fetch_bars
    alerter = alerter or deliver
    backoff = 0
    last_touch = now_fn()
    connected = False
    try:
        while now_fn() < session_close(today) + dt.timedelta(minutes=10):
            with connect() as conn:
                on = power_on(conn)
            if not on:
                if connected:
                    stream.close()
                    connected = False
                sleeper(15)
                continue
            try:
                with connect() as conn:
                    rows, symbols = subscription(conn)
                    if not symbols:
                        sleeper(15)
                        continue
                    stream.subscribe(symbols)
                    connected = True
                    backoff = 0
                    fresh = stream.recv(20)
                if fresh:
                    _take(fresh, rows, alerter, fetcher)
                if now_fn() - last_touch >= dt.timedelta(minutes=5):
                    _touch(job_id, _newest_label())
                    last_touch = now_fn()
            except Exception as err:
                connected = False
                try:
                    stream.close()
                except Exception:
                    pass
                wait = BACKOFF[min(backoff, len(BACKOFF) - 1)]
                backoff += 1
                _touch(job_id, f"reconnecting after {err}"[:240])
                sleeper(wait)
                _fill_gap(fetcher)
        _finish_job(job_id, "ok", _newest_label())
    except Exception as err:
        _finish_job(job_id, "error", str(err).split("\n", 1)[0][:500])
        raise
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _take(bars, rows, alerter, fetcher):
    """Store closed minute bars, then score only the 5-minute bar they just completed."""
    by_symbol = {}
    for bar in bars:
        by_symbol.setdefault(bar["symbol"], []).append(bar)
    boundary = _completed_five(bars)
    with connect() as conn:
        upsert_bars(conn, bars, "iex")
        if boundary is None or not power_on(conn):
            conn.commit()
            return
        risk = setting_number(conn, "risk_per_trade_usd")
        cap = setting_number(conn, "max_position_usd")
        problems = []
        for row in rows:
            if row["symbol"] not in by_symbol and row["bench"] not in by_symbol:
                continue
            if _has_hole(conn, row["symbol"], boundary):
                _fill_symbol(conn, row["symbol"], fetcher, boundary)
                if _has_hole(conn, row["symbol"], boundary):
                    continue
            made = _events_on_boundary(conn, row, boundary)
            for event in made:
                err = alerter(format_alert(
                    row["symbol"], event, risk, cap, (event.get("detail") or {}).get("atr")), power=True)
                if err:
                    problems.append(err)
        conn.commit()
    if problems:
        _touch_latest("; ".join(problems)[:240])


def _events_on_boundary(conn, row, boundary):
    begin = dt.datetime.combine(boundary.astimezone(ET).date(), dt.time(8, 0), ET)
    stock = load_minutes(conn, row["symbol"], begin, boundary, "iex")
    bench = load_minutes(conn, row["bench"], begin, boundary, "iex")
    from money_machine.intraday.replay import _history, _prior_daily
    prior, _close = _prior_daily(conn, row["symbol"], boundary.date())
    _bench_prior, bench_close = _prior_daily(conn, row["bench"], boundary.date())
    with conn.cursor() as cur:
        stdev = _stdev(cur, row["symbol"], row["bench"], boundary.date())
    result = run(
        stock, bench, prior=prior, bench_prior_close=bench_close, stdev=stdev,
        prior_stock_sessions=_history(conn, row["symbol"], boundary.date(), "iex"),
        prior_bench_sessions=_history(conn, row["bench"], boundary.date(), "iex"),
        session_close=close_clock(boundary.date()),
    )
    fresh = []
    for event in result["events"]:
        if event["fired_at"] != boundary or event["detector"] == "baseline_random":
            continue
        detail = dict(event.get("detail") or {})
        if event["bar_index"] < len(result["atr"]) and result["atr"][event["bar_index"]] is not None:
            detail["atr"] = result["atr"][event["bar_index"]]
        fresh.append({
            "symbol": row["symbol"], "session": boundary.astimezone(ET).date(),
            "fired_at": event["fired_at"], "direction": event["direction"],
            "detector": event["detector"], "price": event["price"],
            "invalid_price": event["invalid_price"], "score": event["score"],
            "detail": detail,
        })
    # insert_events returns how many were new. Send only those, so a replay of the
    # same bar does not alert twice and a late bar is not announced on a later minute.
    sent = []
    for event in fresh:
        if insert_events(conn, [event], "live"):
            sent.append(event)
    return sent


def _completed_five(bars):
    """The 5-minute close, if one of these minute bars is the fifth minute of a slot."""
    done = []
    for bar in bars:
        et = bar["ts"].astimezone(ET).replace(second=0, microsecond=0)
        if et.minute % 5 == 4:
            done.append(et + dt.timedelta(minutes=1))
    return max(done) if done else None


def _has_hole(conn, symbol, boundary):
    day = boundary.astimezone(ET).date()
    start = dt.datetime.combine(day, dt.time(9, 30), ET)
    bars = load_minutes(conn, symbol, start, boundary - dt.timedelta(minutes=1), "iex")
    got = {b["ts"].astimezone(ET).replace(second=0, microsecond=0) for b in bars}
    moment = start
    last = (boundary - dt.timedelta(minutes=1)).astimezone(ET).replace(second=0, microsecond=0)
    while moment <= last:
        if moment not in got:
            return True
        moment += dt.timedelta(minutes=1)
    return False


def _fill_symbol(conn, symbol, fetcher, boundary):
    day = boundary.astimezone(ET).date()
    start = dt.datetime.combine(day, dt.time(9, 30), ET)
    try:
        bars = fetcher([symbol], start, boundary, "iex")
    except FeedError:
        return
    upsert_bars(conn, bars, "iex")


def _fill_gap(fetcher):
    """After a reconnect, pull the minutes the socket missed before scoring again."""
    now = dt.datetime.now(ET)
    if not is_session(now.date()):
        return
    start = max(session_open(now.date()).astimezone(ET), now - dt.timedelta(minutes=30))
    with connect() as conn:
        _rows, symbols = subscription(conn)
        try:
            bars = fetcher(symbols, start, now, "iex")
        except FeedError:
            return
        upsert_bars(conn, bars, "iex")
        conn.commit()


def _open_job(session):
    conn = connect()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, status FROM mm.job_runs
                    WHERE job = 'intraday'
                      AND (started_at AT TIME ZONE 'America/New_York')::date = %s
                    ORDER BY started_at DESC LIMIT 1""",
                (session,))
            row = cur.fetchone()
            if row:
                cur.execute(
                    """UPDATE mm.job_runs
                          SET status = 'running', finished_at = NULL, message = %s
                        WHERE id = %s""",
                    (f"session {session.isoformat()}", row["id"]))
                return row["id"]
            cur.execute(
                """INSERT INTO mm.job_runs (job, message) VALUES ('intraday', %s) RETURNING id""",
                (f"session {session.isoformat()}",))
            return cur.fetchone()["id"]
    finally:
        conn.close()


def _touch(job_id, message):
    conn = connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("UPDATE mm.job_runs SET message = %s WHERE id = %s", (message, job_id))
    conn.close()


def _touch_latest(message):
    conn = connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE mm.job_runs SET message = %s
                WHERE id = (SELECT id FROM mm.job_runs WHERE job = 'intraday'
                            ORDER BY started_at DESC LIMIT 1)""",
            (message,))
    conn.close()


def _finish_job(job_id, status, message):
    if job_id is None:
        return
    conn = connect()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE mm.job_runs
                  SET finished_at = now(), status = %s, message = %s
                WHERE id = %s""",
            (status, message, job_id))
    conn.close()


def _newest_label():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT max(ts) AS ts FROM mm.bars_1m WHERE feed = 'iex'")
            row = cur.fetchone()
    finally:
        conn.close()
    if not row or not row["ts"]:
        return "no bars yet"
    end = row["ts"] + dt.timedelta(minutes=1)
    return "newest bar " + end.astimezone(ET).strftime("%H:%M ET")


def backfill_recent(conn, sessions=20, fetcher=None):
    """First install: 20 sessions of IEX minutes so relative volume has something to compare."""
    from blueprints.money.calendar import sessions_in_range
    fetcher = fetcher or fetch_bars
    today = dt.datetime.now(ET).date()
    days = sessions_in_range(today - dt.timedelta(days=40), today)
    days = [day for day in days if day < today][-sessions:]
    _rows, symbols = subscription(conn)
    if not symbols or not days:
        return 0
    start = dt.datetime.combine(days[0], dt.time(8, 0), ET)
    end = dt.datetime.combine(days[-1], dt.time(20, 0), ET)
    bars = fetcher(symbols, start, end, "iex")
    return upsert_bars(conn, bars, "iex")


def main():
    today = dt.datetime.now(ET).date()
    if is_session(today):
        try:
            with connect() as conn:
                backfill_recent(conn)
                conn.commit()
        except FeedError as err:
            _touch_latest(f"backfill skipped: {err}"[:240])
    serve()
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
