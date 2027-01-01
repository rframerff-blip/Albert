"""One pass over the bars so far. The live process and the replay both call run()."""
import datetime as dt

from money_machine.intraday import detectors
from money_machine.intraday.levels import (
    atr_series, build_five, opening_range, pivots, premarket, relative_volume,
    session_change, vwap_at_five,
)
from money_machine.intraday.params import DEFAULT
from money_machine.stats import move_multiple


def run(stock_minutes, bench_minutes=None, *, prior=None, bench_prior_close=None, stdev=None,
        prior_stock_sessions=None, prior_bench_sessions=None, session_close=None, params=None):
    """Levels, the board state, and every event implied by these bars.

    prior is the stock's previous daily bar: high, low, close. session_close is a
    datetime.time in New York (16:00, or earlier on an early-close day).
    """
    params = params or DEFAULT
    session_close = session_close or params.rth_close
    bench_minutes = bench_minutes or []
    stock5 = build_five(stock_minutes, close_t=session_close)
    bench5 = build_five(bench_minutes, close_t=session_close)
    warm = _warmup(prior_stock_sessions, session_close)
    atr = atr_series(warm + stock5, params.atr_bars)[len(warm):]
    bench_warm = _warmup(prior_bench_sessions, session_close)
    bench_atr = atr_series(bench_warm + bench5, params.atr_bars)[len(bench_warm):]
    stock_pivots = pivots(stock5, atr, params.pivot_wing, params.pivot_min_atr)
    bench_pivots = pivots(bench5, bench_atr, params.pivot_wing, params.pivot_min_atr)
    or_high, or_low = opening_range(stock5)
    pre_high, pre_low = premarket(stock_minutes)
    prior = prior or {}
    bench_by_ts = {b["ts"]: b for b in bench5}
    moves = []
    for bar in stock5:
        other = bench_by_ts.get(bar["ts"])
        moves.append(move_multiple(
            bar["close"], prior.get("close"),
            other["close"] if other else None, bench_prior_close, stdev))
    ctx = {
        "vwap": vwap_at_five(stock_minutes, stock5, close_t=session_close),
        "atr": atr,
        "pivots": stock_pivots,
        "bench_pivots": bench_pivots,
        "moves": moves,
        "prior_high": prior.get("high"),
        "prior_low": prior.get("low"),
        "prior_close": prior.get("close"),
        "pre_high": pre_high,
        "pre_low": pre_low,
        "or_high": or_high,
        "or_low": or_low,
    }
    events, labels = detectors.evaluate(stock5, bench5, ctx, params)
    states = [_state(events, labels, i, params) for i in range(len(stock5))]
    return {
        "five": stock5,
        "bench_five": bench5,
        "events": events,
        "states": states,
        "state": states[-1] if states else "MIXED",
        "atr": atr,
        "levels": _levels(stock_minutes, bench_minutes, stock5, atr, ctx, states, prior,
                          bench_prior_close, stdev, prior_stock_sessions, session_close),
    }


def _warmup(sessions, session_close):
    if not sessions:
        return []
    return build_five(sessions[-1], close_t=session_close)


def _state(events, labels, i, params):
    window = params.score_window

    def alerts(direction):
        return [e for e in events if e["detector"] == "alert" and e["direction"] == direction
                and i - window + 1 <= e["bar_index"] <= i]

    up = alerts(1)
    if up:
        return f"TURNING UP {up[-1]['score']}/5"
    down = alerts(-1)
    if down:
        return f"TURNING DOWN {down[-1]['score']}/5"

    def score(direction):
        names = {e["detector"] for e in events
                 if e["direction"] == direction and e["detector"] != "alert"
                 and i - window + 1 <= e["bar_index"] <= i}
        return len(names)

    if score(1) == 2:
        return "maybe up 2/5"
    if score(-1) == 2:
        return "maybe down 2/5"
    return labels[i] if labels else "MIXED"


def _levels(stock_minutes, bench_minutes, stock5, atr, ctx, states, prior, bench_prior_close,
            stdev, prior_sessions, session_close):
    last, day_pct = session_change(stock_minutes, close_t=session_close)
    bench_last, bench_pct = session_change(bench_minutes, close_t=session_close)
    versus = None if day_pct is None or bench_pct is None else day_pct - bench_pct
    move = None
    if last is not None:
        move = move_multiple(last, prior.get("close"), bench_last, bench_prior_close, stdev)
    as_of = None
    if stock_minutes:
        regular = [b for b in stock_minutes if _in_session(b, session_close)]
        if regular:
            as_of = max(regular, key=lambda b: b["ts"])["ts"]
    vwap = ctx["vwap"][-1] if ctx["vwap"] else None
    atr_now = next((value for value in reversed(atr) if value), None)
    side = None
    distance = None
    if last is not None and vwap is not None:
        side = "above" if last >= vwap else "below"
        if atr_now:
            distance = abs(last - vwap) / atr_now
    rel = None
    if as_of is not None:
        rel = relative_volume(stock_minutes, prior_sessions or [], as_of, close_t=session_close)
    return {
        "last": last,
        "day_pct": day_pct,
        "versus_bench": versus,
        "move": move,
        "vwap": vwap,
        "vwap_side": side,
        "vwap_atr": distance,
        "rel_volume": rel,
        "atr": atr_now,
        "structure": states[-1] if states and states[-1] in ("UP", "DOWN", "MIXED") else (
            _structure_from_events(stock5, ctx) if stock5 else "MIXED"),
        "or_high": ctx.get("or_high"),
        "or_low": ctx.get("or_low"),
        "prior_high": prior.get("high"),
        "prior_low": prior.get("low"),
        "prior_close": prior.get("close"),
        "pre_high": ctx.get("pre_high"),
        "pre_low": ctx.get("pre_low"),
    }


def _structure_from_events(stock5, ctx):
    from money_machine.intraday.levels import structure_label
    return structure_label(ctx.get("pivots") or [], len(stock5) - 1)


def _in_session(bar, session_close):
    from money_machine.intraday.levels import _time
    clock = _time(bar["ts"])
    return dt.time(9, 30) <= clock < session_close
