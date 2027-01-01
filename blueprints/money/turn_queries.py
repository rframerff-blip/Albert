"""The Turn board page: rows, scoreboard, history, the day chart. Read-only."""
import datetime as dt
import io
import csv
import statistics
from zoneinfo import ZoneInfo

from blueprints.money.calendar import is_session, previous_session, sessions_in_range
from blueprints.money.queries import intraday_dot
from money_machine.intraday.alerts import manila_et
from money_machine.intraday.engine import run
from money_machine.intraday.params import VERSION
from money_machine.intraday.replay import close_clock
from money_machine.intraday.sizing import ROBINHOOD_STOP, gap_line, size_trade
from money_machine.intraday.store import load_minutes, power_on, setting_number
from money_machine.signals.event_drift import _stdev
from money_machine.stats import format_move

ET = ZoneInfo("America/New_York")
MANILA = ZoneInfo("Asia/Manila")
LIMIT_LINE = ("These mark possible turns after they start. Each test is being graded; "
              "trust the scoreboard below, not the alert.")
R_NOTE = "R assumes a stop filled exactly at its price. Real fills can be worse."
OFF_LINE = "The board is off. History is still filled in after each close."
DETECTORS = ("structure", "vwap", "failed_break", "rs_turn", "exhaustion", "alert", "baseline_random")
TOO_EARLY = 30
PAGE = 100


def _now(now):
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=ET)
    return now


def current_session(now=None):
    now_et = _now(now).astimezone(ET)
    if is_session(now_et.date()):
        return now_et.date()
    return previous_session(now_et.date() - dt.timedelta(days=1))


def _pct(value):
    if value is None:
        return "—"
    text = f"{value:+.1%}"
    return text.replace("-", "−")


def _px(value):
    if value is None:
        return "—"
    return f"${value:,.2f}"


def board(conn, now=None):
    """One row per focus stock, plus today's events and the feed status."""
    now = _now(now)
    session = current_session(now)
    on = power_on(conn)
    color, feed = intraday_dot(conn, now)
    rows = []
    with conn.cursor() as cur:
        cur.execute(
            """SELECT f.symbol, f.bench, f.added_at, i.name
                 FROM mm.focus_stocks f
                 JOIN mm.instruments i ON i.symbol = f.symbol
                WHERE f.removed_at IS NULL
                ORDER BY f.symbol""")
        focus = cur.fetchall()
    risk = setting_number(conn, "risk_per_trade_usd")
    cap = setting_number(conn, "max_position_usd")
    thin = _thin(conn)
    for row in focus:
        rows.append(_row(conn, row, session, risk, cap, symbol_is_thin=row["symbol"] in thin))
    return {
        "on": on, "off_line": OFF_LINE, "limit": LIMIT_LINE,
        "feed": feed, "feed_color": color, "session": session,
        "rows": rows, "events": today_events(conn, session, risk, cap),
        "count": len(focus), "risk": risk, "cap": cap,
    }


def _row(conn, focus, session, risk, cap, symbol_is_thin):
    begin = dt.datetime.combine(session, dt.time(8, 0), ET)
    end = dt.datetime.combine(session, dt.time(20, 0), ET)
    stock = load_minutes(conn, focus["symbol"], begin, end, "iex")
    bench = load_minutes(conn, focus["bench"], begin, end, "iex")
    prior = _daily(conn, focus["symbol"], session)
    bench_prior = _daily(conn, focus["bench"], session)
    with conn.cursor() as cur:
        stdev = _stdev(cur, focus["symbol"], focus["bench"], session)
    history = _prior_minutes(conn, focus["symbol"], session, "iex")
    bench_history = _prior_minutes(conn, focus["bench"], session, "iex")
    result = run(
        stock, bench, prior=prior, bench_prior_close=(bench_prior or {}).get("close"),
        stdev=stdev, prior_stock_sessions=history, prior_bench_sessions=bench_history,
        session_close=close_clock(session),
    ) if stock else None
    levels = result["levels"] if result else {}
    state = result["state"] if result else "—"
    last_event = _last_event(conn, focus["symbol"], session)
    sized = None
    if last_event and last_event["invalid_price"] is not None and levels.get("last"):
        sized = size_trade(levels["last"], float(last_event["invalid_price"]), risk, cap, levels.get("atr"))
    move = levels.get("move")
    shock = move is not None and abs(move) >= 2
    return {
        "symbol": focus["symbol"], "name": focus["name"], "bench": focus["bench"],
        "added": focus["added_at"].astimezone(MANILA).strftime("%b ") + str(focus["added_at"].day),
        "last": _px(levels.get("last")), "day": _pct(levels.get("day_pct")),
        "versus": _pct(levels.get("versus_bench")),
        "move": format_move(move), "move_value": move,
        "state": state, "state_class": _state_class(state),
        "vwap": _vwap_text(levels), "rel": "—" if levels.get("rel_volume") is None else f"{levels['rel_volume']:.1f}×",
        "last_event": _event_blurb(last_event),
        "stop": _stop_text(last_event),
        "shares": "set your risk" if sized and sized["shares"] is None else (
            "—" if not sized else str(sized["shares"])),
        "chip": sized["chip"] if sized else None,
        "note": sized["note"] if sized else None,
        "thin": symbol_is_thin, "shock": shock, "story": _story(conn, focus["symbol"]) if shock else None,
        "href": f"/money/turns/day/{focus['symbol']}/{session.isoformat()}",
    }


def _state_class(state):
    if state.startswith("TURNING UP"):
        return "up"
    if state.startswith("TURNING DOWN"):
        return "down"
    return ""


def _vwap_text(levels):
    if not levels.get("vwap_side"):
        return "—"
    if levels.get("vwap_atr") is None:
        return levels["vwap_side"]
    return f"{levels['vwap_side']} {levels['vwap_atr']:.1f} ATR"


def _event_blurb(event):
    if not event:
        return "—"
    word = "up" if event["direction"] == 1 else "down"
    return f"{manila_et(event['fired_at']).split('·')[0].strip()} {event['detector']} {word}"


def _stop_text(event):
    if not event or event["invalid_price"] is None:
        return "—"
    side = "below" if event["direction"] == 1 else "above"
    return f"{side} {_px(float(event['invalid_price']))}"


def _last_event(conn, symbol, session):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT fired_at, direction, detector, price, invalid_price, score
                 FROM mm.turn_events
                WHERE symbol = %s AND session = %s AND source = 'live' AND detector <> 'baseline_random'
                ORDER BY fired_at DESC LIMIT 1""",
            (symbol, session))
        return cur.fetchone()


def _daily(conn, symbol, session):
    prev = previous_session(session - dt.timedelta(days=1))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT high, low, close FROM mm.prices_daily WHERE symbol = %s AND session = %s",
            (symbol, prev))
        row = cur.fetchone()
    if not row:
        return {}
    return {"high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"])}


def _prior_minutes(conn, symbol, session, feed):
    days = sessions_in_range(session - dt.timedelta(days=40), session - dt.timedelta(days=1))[-20:]
    out = []
    for day in days:
        bars = load_minutes(
            conn, symbol,
            dt.datetime.combine(day, dt.time(9, 30), ET),
            dt.datetime.combine(day, dt.time(16, 0), ET), feed)
        if bars:
            out.append(bars)
    return out


def _thin(conn):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, (ts AT TIME ZONE 'America/New_York')::date AS session, feed,
                      sum(volume) AS volume
                 FROM mm.bars_1m
                WHERE ts > now() - interval '40 days'
                GROUP BY symbol, session, feed""")
        rows = cur.fetchall()
    by = {}
    for row in rows:
        by.setdefault((row["symbol"], row["session"]), {})[row["feed"]] = float(row["volume"])
    shares = {}
    for (symbol, _session), feeds in by.items():
        if feeds.get("sip") and feeds.get("iex") is not None:
            shares.setdefault(symbol, []).append(feeds["iex"] / feeds["sip"])
    thin = set()
    for symbol, values in shares.items():
        if len(values) >= 5 and sum(1 for v in values if v < 0.01) * 2 > len(values):
            thin.add(symbol)
    return thin


def _story(conn, symbol):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT event_type, detail, public_at FROM mm.events
                WHERE symbol = %s AND event_type IN ('news', '8k_2.02', '8k_5.02', '8k_1.01')
                  AND public_at > now() - interval '24 hours'
                ORDER BY public_at DESC LIMIT 1""",
            (symbol,))
        row = cur.fetchone()
    if not row:
        return None
    detail = row["detail"] or {}
    if row["event_type"] == "news":
        return {"text": detail.get("headline") or "headline", "when": manila_et(row["public_at"])}
    return {"text": f"8-K item {row['event_type'].replace('8k_', '')}", "when": manila_et(row["public_at"])}


def today_events(conn, session, risk, cap):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, fired_at, direction, detector, price, invalid_price, score, detail
                 FROM mm.turn_events
                WHERE session = %s AND source = 'live' AND detector <> 'baseline_random'
                ORDER BY fired_at DESC LIMIT 100""",
            (session,))
        rows = cur.fetchall()
    out = []
    for row in rows:
        sized = None
        if row["invalid_price"] is not None:
            atr = (row["detail"] or {}).get("atr")
            sized = size_trade(float(row["price"]), float(row["invalid_price"]), risk, cap, atr)
        out.append({
            "time": manila_et(row["fired_at"]),
            "symbol": row["symbol"], "detector": row["detector"],
            "direction": "up" if row["direction"] == 1 else "down",
            "price": _px(float(row["price"])),
            "stop": _stop_text(row),
            "distance": "—" if not sized or sized["pct"] is None else f"{sized['pct']:.1%}",
            "shares": "set your risk" if sized and sized["shares"] is None else ("—" if not sized else str(sized["shares"])),
            "chip": sized["chip"] if sized else None,
        })
    return out


def focus_list(conn):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT f.symbol, i.name, f.bench, f.added_at
                 FROM mm.focus_stocks f JOIN mm.instruments i ON i.symbol = f.symbol
                WHERE f.removed_at IS NULL ORDER BY f.symbol""")
        rows = cur.fetchall()
    return [{
        "symbol": r["symbol"], "name": r["name"], "bench": r["bench"],
        "added": r["added_at"].astimezone(MANILA).strftime("%Y-%m-%d"),
    } for r in rows]


def scoreboard(conn, source="replay", symbol=""):
    params = [source, VERSION]
    clause = ""
    if symbol:
        clause = " AND symbol = %s"
        params.append(symbol)
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT detector, direction, r_60m, r_close, ret_60m, mae_60m,
                      entry_price, stopped_at, detail
                 FROM mm.turn_events
                WHERE graded_at IS NOT NULL AND source = %s AND params_version = %s
                  {clause}""",
            params)
        rows = cur.fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault((row["detector"], row["direction"]), []).append(row)
    base = {}
    for direction in (1, -1):
        sample = grouped.get(("baseline_random", direction), [])
        closes = [float(r["r_close"]) for r in sample if r["r_close"] is not None]
        base[direction] = sum(closes) / len(closes) if closes else None
    out = []
    for detector in DETECTORS:
        for direction in (1, -1):
            sample = grouped.get((detector, direction), [])
            n = len(sample)
            r60 = [float(r["r_60m"]) for r in sample if r["r_60m"] is not None]
            rclose = [float(r["r_close"]) for r in sample if r["r_close"] is not None]
            wins = [r for r in sample if r["ret_60m"] is not None and r["direction"] * float(r["ret_60m"]) > 0]
            maes = [float(r["mae_60m"]) for r in sample if r["mae_60m"] is not None]
            atrs = []
            for r in sample:
                atr = (r["detail"] or {}).get("atr")
                if atr and r["mae_60m"] is not None and r["entry_price"]:
                    atrs.append(float(r["mae_60m"]) * float(r["entry_price"]) / float(atr))
            stopped = sum(1 for r in sample if r["stopped_at"] is not None)
            avg_close = sum(rclose) / len(rclose) if rclose else None
            versus = None if avg_close is None or base[direction] is None or detector == "baseline_random" else avg_close - base[direction]
            out.append({
                "detector": detector, "direction": "up" if direction == 1 else "down",
                "n": n, "early": n < TOO_EARLY,
                "win": "—" if not n else f"{len(wins) / n:.0%}",
                "r60": "—" if not r60 else f"{sum(r60) / len(r60):+.2f}",
                "rclose": "—" if avg_close is None else f"{avg_close:+.2f}",
                "stopped": "—" if not n else f"{stopped / n:.0%}",
                "mae": _mae(maes, atrs),
                "versus": "—" if versus is None else f"{versus:+.2f}",
            })
    return out


def _mae(maes, atrs):
    if not maes:
        return "—"
    text = f"{statistics.median(maes):.1%}"
    if atrs:
        text += f" · {statistics.median(atrs):.1f} ATR"
    return text


def history(conn, symbol="", start=None, end=None, detector="", source="replay", page=1):
    where = ["params_version = %s", "source = %s"]
    params = [VERSION, source or "replay"]
    if symbol:
        where.append("symbol = %s")
        params.append(symbol.upper())
    if detector:
        where.append("detector = %s")
        params.append(detector)
    if start:
        where.append("session >= %s")
        params.append(start)
    if end:
        where.append("session <= %s")
        params.append(end)
    clause = " AND ".join(where)
    page = max(1, int(page or 1))
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM mm.turn_events WHERE {clause}", params)
        total = cur.fetchone()["n"]
        cur.execute(
            f"""SELECT id, symbol, session, fired_at, direction, detector, source, price,
                       invalid_price, r_60m, r_close, stopped_at
                  FROM mm.turn_events WHERE {clause}
                  ORDER BY fired_at DESC LIMIT %s OFFSET %s""",
            params + [PAGE, (page - 1) * PAGE])
        rows = cur.fetchall()
    view = []
    for row in rows:
        view.append({
            "symbol": row["symbol"], "session": row["session"].isoformat(),
            "time": manila_et(row["fired_at"]), "detector": row["detector"],
            "direction": "up" if row["direction"] == 1 else "down",
            "price": _px(float(row["price"])),
            "stop": _stop_text(row),
            "r60": "—" if row["r_60m"] is None else f"{float(row['r_60m']):+.2f}",
            "rclose": "—" if row["r_close"] is None else f"{float(row['r_close']):+.2f}",
            "stopped": "yes" if row["stopped_at"] else "",
            "href": f"/money/turns/day/{row['symbol']}/{row['session'].isoformat()}?source={row['source']}",
        })
    pages = max(1, (total + PAGE - 1) // PAGE)
    return {"rows": view, "page": page, "pages": pages, "total": total}


def history_csv(conn, **filters):
    filters = {k: v for k, v in filters.items() if k != "page"}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["symbol", "session", "time", "detector", "direction", "price", "stop", "r_60m", "r_close", "stopped"])
    page = 1
    while True:
        chunk = history(conn, page=page, **filters)
        for row in chunk["rows"]:
            writer.writerow([row["symbol"], row["session"], row["time"], row["detector"],
                             row["direction"], row["price"], row["stop"], row["r60"], row["rclose"], row["stopped"]])
        if page >= chunk["pages"]:
            break
        page += 1
    return buf.getvalue()


def rule5(conn):
    """shock_fade beside event_drift, for the focus list and for every stock."""
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM mm.focus_stocks WHERE removed_at IS NULL")
        focus = {row["symbol"] for row in cur.fetchall()}
        cur.execute(
            """SELECT signal, symbol, direction, ret, ret_spy
                 FROM mm.predictions
                WHERE graded_at IS NOT NULL AND signal IN ('shock_fade', 'event_drift')""")
        rows = cur.fetchall()
    out = []
    for signal in ("shock_fade", "event_drift"):
        for scope, pred in (("focus", lambda r: r["symbol"] in focus), ("all", lambda r: True)):
            sample = [r for r in rows if r["signal"] == signal and pred(r)]
            hits = [r for r in sample if r["ret"] is not None and r["direction"] * float(r["ret"]) > 0]
            out.append({
                "signal": signal, "scope": scope, "n": len(sample),
                "hit": "—" if not sample else f"{len(hits) / len(sample):.0%}",
            })
    return out


def sizer_quote(conn, symbol, entry, stop, risk, cap):
    if entry is None or stop is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """SELECT session, open, close FROM mm.prices_daily
                WHERE symbol = %s ORDER BY session""",
            (symbol.upper(),))
        bars = [{"open": float(r["open"]), "close": float(r["close"])} for r in cur.fetchall()]
    sized = size_trade(entry, stop, risk, cap, atr=None)
    return {"sized": sized, "gaps": gap_line(bars), "robinhood": ROBINHOOD_STOP}


def day_chart(conn, symbol, session, source):
    feed = "iex" if source == "live" else _preferred_feed(conn, symbol, session, source)
    begin = dt.datetime.combine(session, dt.time(8, 0), ET)
    end = dt.datetime.combine(session, dt.time(20, 0), ET)
    stock = load_minutes(conn, symbol, begin, end, feed)
    with conn.cursor() as cur:
        cur.execute("SELECT bench FROM mm.focus_stocks WHERE symbol = %s", (symbol,))
        row = cur.fetchone()
        bench_name = row["bench"] if row else "SPY"
    bench = load_minutes(conn, bench_name, begin, end, feed)
    prior = _daily(conn, symbol, session)
    result = run(stock, bench, prior=prior, session_close=close_clock(session)) if stock else None
    five = result["five"] if result else []
    vwap = []
    if result:
        from money_machine.intraday.levels import vwap_at_five
        vwap = vwap_at_five(stock, five, close_t=close_clock(session))
    with conn.cursor() as cur:
        cur.execute(
            """SELECT fired_at, direction, detector, price, invalid_price, score,
                      r_60m, r_close, ret_60m
                 FROM mm.turn_events
                WHERE symbol = %s AND session = %s AND source = %s AND params_version = %s
                ORDER BY fired_at""",
            (symbol, session, source, VERSION))
        events = cur.fetchall()
    days = sessions_in_range(session - dt.timedelta(days=10), session + dt.timedelta(days=10))
    prev_day = next((d for d in reversed(days) if d < session), None)
    next_day = next((d for d in days if d > session), None)
    return {
        "symbol": symbol, "session": session, "source": source, "feed": feed,
        "svg": _svg(five, vwap, result["levels"] if result else {}, events),
        "events": [{
            "time": manila_et(e["fired_at"]), "detector": e["detector"],
            "direction": "up" if e["direction"] == 1 else "down",
            "price": _px(float(e["price"])),
            "r60": "—" if e["r_60m"] is None else f"{float(e['r_60m']):+.2f}",
            "rclose": "—" if e["r_close"] is None else f"{float(e['r_close']):+.2f}",
        } for e in events],
        "prev": prev_day.isoformat() if prev_day else None,
        "next": next_day.isoformat() if next_day else None,
        "refresh": source == "live" and session == current_session() and power_on(conn),
        "note": R_NOTE,
    }


def _preferred_feed(conn, symbol, session, source):
    if source == "live":
        return "iex"
    begin = dt.datetime.combine(session, dt.time(9, 30), ET)
    end = dt.datetime.combine(session, dt.time(20, 0), ET)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT 1 FROM mm.bars_1m
                WHERE symbol = %s AND feed = 'sip' AND ts >= %s AND ts <= %s LIMIT 1""",
            (symbol, begin, end))
        if cur.fetchone():
            return "sip"
    return "iex"


def _svg(five, vwap, levels, events):
    if not five:
        return ""
    width, height, pad = 760, 280, 18
    prices = [b["high"] for b in five] + [b["low"] for b in five]
    for event in events:
        prices.append(float(event["price"]))
        if event["invalid_price"] is not None:
            prices.append(float(event["invalid_price"]))
    for key in ("or_high", "or_low", "prior_high", "prior_low", "prior_close"):
        if levels.get(key) is not None:
            prices.append(levels[key])
    lo, hi = min(prices), max(prices)
    if hi == lo:
        hi = lo + 1

    def x_of(i):
        return pad + (width - 2 * pad) * (i / max(1, len(five) - 1))

    def y_of(price):
        return pad + (height - 2 * pad) * (1 - (price - lo) / (hi - lo))

    close_pts = " ".join(f"{x_of(i):.1f},{y_of(b['close']):.1f}" for i, b in enumerate(five))
    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img">',
             f'<polyline fill="none" stroke="#1c1915" stroke-width="1.6" points="{close_pts}"/>']
    if vwap and any(v is not None for v in vwap):
        pts = " ".join(f"{x_of(i):.1f},{y_of(v):.1f}" for i, v in enumerate(vwap) if v is not None)
        parts.append(f'<polyline fill="none" stroke="#0f6f68" stroke-width="1.2" points="{pts}"/>')
    for key, color in (("prior_high", "#8a847c"), ("prior_low", "#8a847c"), ("prior_close", "#1c1915"),
                       ("or_high", "#8a5a12"), ("or_low", "#8a5a12")):
        if levels.get(key) is None:
            continue
        y = y_of(levels[key])
        parts.append(f'<line x1="{pad}" x2="{width - pad}" y1="{y:.1f}" y2="{y:.1f}" stroke="{color}" stroke-dasharray="3 3"/>')
    by_end = {b["ts"].astimezone(ET) + dt.timedelta(minutes=5): i for i, b in enumerate(five)}
    for event in events:
        fired = event["fired_at"].astimezone(ET).replace(second=0, microsecond=0)
        index = by_end.get(fired)
        if index is None:
            continue
        x = x_of(index)
        y = y_of(float(event["price"]))
        size = 8 if event["detector"] == "alert" else 5
        if event["direction"] == 1:
            points = f"{x:.1f},{y - size:.1f} {x - size:.1f},{y + size:.1f} {x + size:.1f},{y + size:.1f}"
            color = "#0f6f68"
        else:
            points = f"{x:.1f},{y + size:.1f} {x - size:.1f},{y - size:.1f} {x + size:.1f},{y - size:.1f}"
            color = "#9a3412"
        parts.append(f'<polygon points="{points}" fill="{color}"/>')
        if event["invalid_price"] is not None:
            iy = y_of(float(event["invalid_price"]))
            parts.append(f'<line x1="{x - 4:.1f}" x2="{x + 4:.1f}" y1="{iy:.1f}" y2="{iy:.1f}" stroke="{color}"/>')
    parts.append("</svg>")
    return "".join(parts)


def state_json(conn, now=None):
    payload = board(conn, now)
    return {
        "on": payload["on"], "feed": payload["feed"], "feed_color": payload["feed_color"],
        "rows": payload["rows"], "events": payload["events"],
    }
