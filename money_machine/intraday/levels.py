"""Bars in, levels out. No database and no clock. money_machine_turns_spec.md §4."""
import datetime as dt
from zoneinfo import ZoneInfo

from money_machine.intraday.params import DEFAULT

ET = ZoneInfo("America/New_York")


def _et(ts):
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ET)
    return ts.astimezone(ET)


def _time(ts):
    return _et(ts).time().replace(second=0, microsecond=0)


def floor_five(ts):
    et = _et(ts).replace(second=0, microsecond=0)
    return et.replace(minute=(et.minute // 5) * 5)


def median(values):
    ys = sorted(float(v) for v in values)
    if not ys:
        return None
    mid = len(ys) // 2
    if len(ys) % 2:
        return ys[mid]
    return (ys[mid - 1] + ys[mid]) / 2


def build_five(minutes, open_t=None, close_t=None):
    """Closed 5-minute bars on clock boundaries. A bar missing a minute is dropped."""
    open_t = open_t or DEFAULT.rth_open
    close_t = close_t or DEFAULT.rth_close
    groups = {}
    for bar in minutes or []:
        et = _et(bar["ts"]).replace(second=0, microsecond=0)
        if et.time() < open_t or et.time() >= close_t:
            continue
        start = floor_five(et)
        groups.setdefault(start, {})[et] = bar
    out = []
    for start in sorted(groups):
        expected = [start + dt.timedelta(minutes=k) for k in range(5)]
        got = groups[start]
        if any(minute not in got for minute in expected):
            continue
        bars = [got[minute] for minute in expected]
        out.append({
            "ts": start,
            "open": float(bars[0]["open"]),
            "high": max(float(b["high"]) for b in bars),
            "low": min(float(b["low"]) for b in bars),
            "close": float(bars[-1]["close"]),
            "volume": sum(int(b["volume"]) for b in bars),
        })
    return out


def bar_end(bar):
    return _et(bar["ts"]) + dt.timedelta(minutes=5)


def true_ranges(bars):
    out = []
    prev = None
    for bar in bars:
        span = float(bar["high"]) - float(bar["low"])
        if prev is None:
            tr = span
        else:
            tr = max(span, abs(float(bar["high"]) - prev), abs(float(bar["low"]) - prev))
        out.append(tr)
        prev = float(bar["close"])
    return out


def atr_series(bars, n=None):
    """Mean true range ending at each bar. None until n bars exist."""
    n = DEFAULT.atr_bars if n is None else n
    trs = true_ranges(bars)
    out = []
    for i in range(len(bars)):
        if i + 1 < n:
            out.append(None)
        else:
            out.append(sum(trs[i + 1 - n:i + 1]) / n)
    return out


def vwap_through(minutes, as_of, open_t=None, close_t=None):
    """VWAP from the open through as_of, inclusive, using 1-minute typical prices."""
    open_t = open_t or DEFAULT.rth_open
    close_t = close_t or DEFAULT.rth_close
    as_of = _et(as_of).replace(second=0, microsecond=0)
    pv = vol = 0.0
    for bar in minutes or []:
        et = _et(bar["ts"]).replace(second=0, microsecond=0)
        if et.time() < open_t or et.time() >= close_t or et > as_of:
            continue
        typical = (float(bar["high"]) + float(bar["low"]) + float(bar["close"])) / 3
        volume = float(bar["volume"])
        pv += typical * volume
        vol += volume
    if vol <= 0:
        return None
    return pv / vol


def vwap_at_five(minutes, five_bars, close_t=None):
    """VWAP at the close of each 5-minute bar."""
    return [vwap_through(minutes, bar_end(bar) - dt.timedelta(minutes=1), close_t=close_t) for bar in five_bars]


def opening_range(five_bars, open_t=None, minutes=None):
    """High and low of the opening range. None before it has closed."""
    open_t = open_t or DEFAULT.rth_open
    minutes = DEFAULT.opening_range_minutes if minutes is None else minutes
    end = (dt.datetime.combine(dt.date(2000, 1, 1), open_t) + dt.timedelta(minutes=minutes)).time()
    chosen = [b for b in five_bars if open_t <= _time(b["ts"]) < end]
    if not chosen or bar_end(chosen[-1]).time() < end:
        return None, None
    # The range is defined once every opening 5-minute slot through `end` exists.
    starts = {_time(b["ts"]) for b in chosen}
    slot = open_t
    while slot < end:
        if slot not in starts:
            return None, None
        slot = (dt.datetime.combine(dt.date(2000, 1, 1), slot) + dt.timedelta(minutes=5)).time()
    return max(b["high"] for b in chosen), min(b["low"] for b in chosen)


def premarket(minutes, open_t=None, pre_t=None):
    open_t = open_t or DEFAULT.rth_open
    pre_t = pre_t or DEFAULT.premarket_open
    chosen = []
    for bar in minutes or []:
        clock = _time(bar["ts"])
        if pre_t <= clock < open_t:
            chosen.append(bar)
    if not chosen:
        return None, None
    return max(float(b["high"]) for b in chosen), min(float(b["low"]) for b in chosen)


def pivots(bars, atrs, wing=None, min_atr=None):
    """Pivot highs and lows, announced `wing` bars after they form.

    A pivot closer than min_atr × ATR to the previous opposite pivot is dropped.
    ATR is the value known at the announcement bar, so the decision does not change later.
    """
    wing = DEFAULT.pivot_wing if wing is None else wing
    min_atr = DEFAULT.pivot_min_atr if min_atr is None else min_atr
    candidates = []
    for i in range(wing, len(bars) - wing):
        hi = float(bars[i]["high"])
        lo = float(bars[i]["low"])
        if all(hi > float(bars[i + d]["high"]) for d in range(-wing, wing + 1) if d):
            candidates.append((i + wing, i, "high", hi))
        if all(lo < float(bars[i + d]["low"]) for d in range(-wing, wing + 1) if d):
            candidates.append((i + wing, i, "low", lo))
    candidates.sort()
    kept = []
    last = {"high": None, "low": None}
    for confirmed, index, kind, price in candidates:
        opposite = "low" if kind == "high" else "high"
        atr = atrs[confirmed] if atrs and confirmed < len(atrs) else None
        prev = last[opposite]
        if prev is not None and atr is not None and abs(price - prev) < min_atr * atr:
            continue
        kept.append({
            "index": index, "kind": kind, "price": price, "confirmed_index": confirmed,
        })
        last[kind] = price
    return kept


def structure_label(pivot_rows, upto):
    """UP, DOWN, or MIXED from pivots known at bar index `upto`."""
    highs = [p["price"] for p in pivot_rows if p["kind"] == "high" and p["confirmed_index"] <= upto]
    lows = [p["price"] for p in pivot_rows if p["kind"] == "low" and p["confirmed_index"] <= upto]
    if len(highs) < 2 or len(lows) < 2:
        return "MIXED"
    if highs[-1] > highs[-2] and lows[-1] > lows[-2]:
        return "UP"
    if highs[-1] < highs[-2] and lows[-1] < lows[-2]:
        return "DOWN"
    return "MIXED"


def _cum_volume(minutes, as_of, open_t, close_t):
    as_of = _et(as_of).replace(second=0, microsecond=0)
    total = 0
    any_bar = False
    for bar in minutes or []:
        et = _et(bar["ts"]).replace(second=0, microsecond=0)
        if et.time() < open_t or et.time() >= close_t or et > as_of:
            continue
        total += int(bar["volume"])
        any_bar = True
    return total if any_bar else None


def relative_volume(today, prior_sessions, as_of, open_t=None, close_t=None, minimum=None):
    """Today's volume since the open ÷ the median of prior sessions to the same minute.

    None until `minimum` prior sessions have bars in that window. Same feed on both sides:
    the caller passes bars from one feed only.
    """
    open_t = open_t or DEFAULT.rth_open
    close_t = close_t or DEFAULT.rth_close
    minimum = DEFAULT.rel_volume_min_sessions if minimum is None else minimum
    today_vol = _cum_volume(today, as_of, open_t, close_t)
    if today_vol is None:
        return None
    samples = []
    for session in prior_sessions or []:
        vol = _cum_volume(session, _replace_clock(session, as_of), open_t, close_t)
        if vol is not None:
            samples.append(vol)
    if len(samples) < minimum:
        return None
    base = median(samples)
    if not base:
        return None
    return today_vol / base


def _replace_clock(session, as_of):
    """The same clock time as as_of, on the session the bars belong to.

    Prior sessions are compared by time of day, not by the calendar date of as_of.
    """
    if not session:
        return as_of
    day = _et(session[0]["ts"]).date()
    clock = _et(as_of)
    return dt.datetime.combine(day, clock.time(), ET)


def session_change(minutes, open_t=None, close_t=None):
    """Percent change from the 9:30 open to the latest regular-session bar. (last, pct)."""
    open_t = open_t or DEFAULT.rth_open
    close_t = close_t or DEFAULT.rth_close
    regular = []
    for bar in minutes or []:
        clock = _time(bar["ts"])
        if open_t <= clock < close_t:
            regular.append(bar)
    if not regular:
        return None, None
    regular.sort(key=lambda b: b["ts"])
    first = float(regular[0]["open"])
    last = float(regular[-1]["close"])
    if not first:
        return last, None
    return last, last / first - 1
