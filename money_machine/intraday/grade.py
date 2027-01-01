"""Grade a turn event from 1-minute bars. The firing bar itself cannot be traded."""
import datetime as dt
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _et(ts):
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ET)
    return ts.astimezone(ET)


def _regular(minutes, close_t):
    rows = []
    for bar in minutes or []:
        clock = _et(bar["ts"]).time()
        if dt.time(9, 30) <= clock < close_t:
            rows.append(bar)
    rows.sort(key=lambda b: b["ts"])
    return rows


def grade_event(event, stock_minutes, bench_minutes=None, session_close=None):
    """Return the grading fields, or None when there is no bar after the signal."""
    session_close = session_close or dt.time(16, 0)
    stock = _regular(stock_minutes, session_close)
    bench = _regular(bench_minutes, session_close)
    fired = _et(event["fired_at"])
    entry = next((bar for bar in stock if _et(bar["ts"]) >= fired), None)
    if entry is None or not entry["open"]:
        return None
    entry_ts = _et(entry["ts"])
    entry_px = float(entry["open"])
    close_px = float(stock[-1]["close"])
    direction = int(event["direction"])
    invalid = event.get("invalid_price")
    invalid = None if invalid is None else float(invalid)

    def price_at(delta):
        target = entry_ts + delta
        if target.time() >= session_close or target.date() != entry_ts.date():
            return close_px
        bar = next((b for b in stock if _et(b["ts"]) >= target), None)
        if bar is None:
            return close_px
        return float(bar["open"])

    def frac(price):
        return price / entry_px - 1

    px15 = price_at(dt.timedelta(minutes=15))
    px60 = price_at(dt.timedelta(minutes=60))
    window = [b for b in stock if entry_ts <= _et(b["ts"]) < entry_ts + dt.timedelta(minutes=60)]
    if not window:
        window = [entry]
    hi = max(float(b["high"]) for b in window)
    lo = min(float(b["low"]) for b in window)
    if direction == 1:
        mfe = (hi - entry_px) / entry_px
        mae = (entry_px - lo) / entry_px
    else:
        mfe = (entry_px - lo) / entry_px
        mae = (hi - entry_px) / entry_px

    stopped = None
    if invalid is not None:
        for bar in stock:
            if _et(bar["ts"]) < entry_ts:
                continue
            touched = float(bar["low"]) <= invalid if direction == 1 else float(bar["high"]) >= invalid
            if touched:
                stopped = _et(bar["ts"])
                break

    risk = None if invalid is None else abs(entry_px - invalid)

    def r_value(price, horizon_end):
        if risk is None or risk == 0:
            return None
        if stopped is not None and stopped < horizon_end:
            return -1.0
        move = (price - entry_px) if direction == 1 else (entry_px - price)
        return move / risk

    bench_ret = None
    bench_entry = next((b for b in bench if _et(b["ts"]) >= entry_ts), None)
    if bench_entry and bench_entry["open"]:
        bpx = float(bench_entry["open"])
        target = entry_ts + dt.timedelta(minutes=60)
        if target.time() >= session_close:
            later = float(bench[-1]["close"]) if bench else None
        else:
            found = next((b for b in bench if _et(b["ts"]) >= target), None)
            later = float(found["open"]) if found else (float(bench[-1]["close"]) if bench else None)
        if later is not None and bpx:
            bench_ret = later / bpx - 1

    close_horizon = _et(stock[-1]["ts"]) + dt.timedelta(minutes=1)
    return {
        "entry_price": entry_px,
        "ret_15m": frac(px15),
        "ret_60m": frac(px60),
        "ret_close": frac(close_px),
        "bench_ret_60m": bench_ret,
        "mfe_60m": mfe,
        "mae_60m": mae,
        "stopped_at": stopped,
        "r_60m": r_value(px60, entry_ts + dt.timedelta(minutes=60)),
        "r_close": r_value(close_px, close_horizon),
    }
