"""The five turn tests. Bars in, events out. money_machine_turns_spec.md §5.

Down is the mirror of up: high and low swap, above and below swap, lower and higher swap.
"""
import datetime as dt

from money_machine.intraday.levels import bar_end, median, structure_label
from money_machine.intraday.params import DEFAULT

ORDER = ("structure", "vwap", "failed_break", "rs_turn", "exhaustion")


def _known(pivots, kind, upto):
    rows = [p for p in pivots if p["kind"] == kind and p["confirmed_index"] <= upto]
    if len(rows) < 2:
        return None
    return rows[-2], rows[-1]


def _span_reclaim(bars, i, beyond, back_inside):
    """First bar of the current excursion, if the reclaim is within the span limit.

    beyond(bar) is true when that bar traded through the level.
    back_inside(bar) is true when that bar closed back on the far side.
    Returns (first_index, invalid_price) or None.
    """
    if not back_inside(bars[i]) or i < 0:
        return None
    first = None
    lows_or_highs = []
    j = i
    while j >= 0:
        if j < i and back_inside(bars[j]):
            break
        if beyond(bars[j]):
            first = j
        j -= 1
    if first is None or i - first + 1 > DEFAULT.failed_break_span:
        return None
    return first


def evaluate(stock, bench, ctx, params=None):
    """Events for one session of closed 5-minute bars.

    stock and bench are parallel in time but may each omit a bar the other has.
    ctx carries vwap, atr, and bench_atr lists aligned to those bars, plus the
    reference prices and the move-versus-normal at each stock bar.
    """
    params = params or DEFAULT
    vwap = ctx.get("vwap") or []
    atr = ctx.get("atr") or []
    bench_atr = ctx.get("bench_atr") or []
    moves = ctx.get("moves") or []
    stock_pivots = ctx.get("pivots")
    if stock_pivots is None:
        stock_pivots = []
    bench_pivots = ctx.get("bench_pivots") or []
    labels = [structure_label(stock_pivots, i) for i in range(len(stock))]
    events = []
    used_levels = {"up": set(), "down": set()}
    alert_at = {1: [], -1: []}

    def volume_ok(i, multiple):
        if i < params.volume_window:
            return False
        base = median(stock[j]["volume"] for j in range(i - params.volume_window, i))
        return base is not None and stock[i]["volume"] >= multiple * base

    def remember(event):
        events.append(event)

    for i, bar in enumerate(stock):
        end = bar_end(bar)
        fresh = []
        label = labels[i]
        pair_h = _known(stock_pivots, "high", i)
        pair_l = _known(stock_pivots, "low", i)

        # structure up: was DOWN recently, higher low, fresh close above H2
        if pair_h and pair_l and pair_l[1]["price"] > pair_l[0]["price"]:
            look = labels[max(0, i - params.structure_lookback + 1):i + 1]
            prev_close = stock[i - 1]["close"] if i else None
            if "DOWN" in look and bar["close"] > pair_h[1]["price"] and (prev_close is None or prev_close <= pair_h[1]["price"]):
                fresh.append(_event(bar, 1, "structure", pair_l[1]["price"], i))
        # structure down
        if pair_h and pair_l and pair_h[1]["price"] < pair_h[0]["price"]:
            look = labels[max(0, i - params.structure_lookback + 1):i + 1]
            prev_close = stock[i - 1]["close"] if i else None
            if "UP" in look and bar["close"] < pair_l[1]["price"] and (prev_close is None or prev_close >= pair_l[1]["price"]):
                fresh.append(_event(bar, -1, "structure", pair_h[1]["price"], i))

        this_vwap = vwap[i] if i < len(vwap) else None
        if this_vwap is not None and i >= params.vwap_below_bars and volume_ok(i, params.vwap_volume_multiple):
            window = stock[i - params.vwap_below_bars:i]
            if bar["close"] > this_vwap and all(b["close"] < this_vwap for b in window):
                last6 = stock[i - params.vwap_below_bars + 1:i + 1]
                # "the last 6 bars" is the reclaim bar plus the five before it when the
                # below-window is 6. Spec: previous 6 closed below, invalid is the last 6.
                last6 = stock[max(0, i - 5):i + 1]
                fresh.append(_event(bar, 1, "vwap", min(b["low"] for b in last6), i))
            if bar["close"] < this_vwap and all(b["close"] > this_vwap for b in window):
                last6 = stock[max(0, i - 5):i + 1]
                fresh.append(_event(bar, -1, "vwap", max(b["high"] for b in last6), i))

        fresh.extend(_failed(stock, i, ctx, end, used_levels))
        fresh.extend(_rs(stock, bench, i, end, stock_pivots, bench_pivots, params))
        fresh.extend(_exhaustion(stock, i, bar, this_vwap, atr[i] if i < len(atr) else None,
                                 moves[i] if i < len(moves) else None, params))

        for event in fresh:
            remember(event)

        for direction in (1, -1):
            window_events = [e for e in events
                             if e["direction"] == direction and e["detector"] != "alert"
                             and e["bar_index"] >= i - params.score_window + 1]
            names = []
            invalids = {}
            for event in window_events:
                if event["detector"] not in names:
                    names.append(event["detector"])
                invalids[event["detector"]] = event["invalid_price"]
            score = len(names)
            structure_in = "structure" in names
            armed = score >= params.alert_score or (structure_in and score >= params.alert_with_structure)
            recent = any(n >= i - params.score_window + 1 and n < i for n in alert_at[direction])
            in_hours = params.no_alert_before <= end.time() <= params.no_alert_after
            if not (armed and not recent and in_hours):
                continue
            if structure_in:
                invalid = invalids["structure"]
            elif direction == 1:
                invalid = min(invalids.values())
            else:
                invalid = max(invalids.values())
            alert = _event(bar, direction, "alert", invalid, i, score=score,
                           detail={"tests": [name for name in ORDER if name in names], "score": score})
            remember(alert)
            alert_at[direction].append(i)
            fresh.append(alert)

        # state is computed by the engine from the full event list; nothing else here
    return events, labels


def _event(bar, direction, detector, invalid, index, score=None, detail=None):
    return {
        "fired_at": bar_end(bar),
        "direction": direction,
        "detector": detector,
        "price": float(bar["close"]),
        "invalid_price": None if invalid is None else float(invalid),
        "score": score,
        "detail": detail or {},
        "bar_index": index,
        "bar_ts": bar["ts"],
    }


def _levels_ready(ctx, end):
    rows = []
    if ctx.get("prior_low") is not None:
        rows.append(("prior_low", ctx["prior_low"], "up"))
    if ctx.get("prior_high") is not None:
        rows.append(("prior_high", ctx["prior_high"], "down"))
    if ctx.get("pre_low") is not None:
        rows.append(("pre_low", ctx["pre_low"], "up"))
    if ctx.get("pre_high") is not None:
        rows.append(("pre_high", ctx["pre_high"], "down"))
    # Opening range is not defined before 9:45, the moment its last bar closes.
    if end.time() >= dt.time(9, 45):
        if ctx.get("or_low") is not None:
            rows.append(("or_low", ctx["or_low"], "up"))
        if ctx.get("or_high") is not None:
            rows.append(("or_high", ctx["or_high"], "down"))
    return rows


def _failed(stock, i, ctx, end, used):
    out = []
    bar = stock[i]
    for name, level, side in _levels_ready(ctx, end):
        if name in used[side]:
            continue
        if side == "up":
            hit = _span_reclaim(
                stock, i,
                beyond=lambda b, level=level: b["low"] < level,
                back_inside=lambda b, level=level: b["close"] > level,
            )
            if hit is None or bar["close"] <= level:
                continue
            if not any(stock[k]["low"] < level for k in range(hit, i + 1)):
                continue
            invalid = min(stock[k]["low"] for k in range(hit, i + 1))
            direction = 1
        else:
            hit = _span_reclaim(
                stock, i,
                beyond=lambda b, level=level: b["high"] > level,
                back_inside=lambda b, level=level: b["close"] < level,
            )
            if hit is None or bar["close"] >= level:
                continue
            invalid = max(stock[k]["high"] for k in range(hit, i + 1))
            direction = -1
        used[side].add(name)
        out.append(_event(bar, direction, "failed_break", invalid, i, detail={"level": name}))
    return out


def _rs(stock, bench, i, end, stock_pivots, bench_pivots, params):
    out = []
    if not bench:
        return out
    # Bench bars known by this stock bar's close.
    bench_index = None
    for j, other in enumerate(bench):
        if bar_end(other) <= end:
            bench_index = j
    if bench_index is None:
        return out
    stock_lows = _known(stock_pivots, "low", i)
    bench_lows = _known(bench_pivots, "low", bench_index)
    if stock_lows and bench_lows and stock_lows[1]["price"] > stock_lows[0]["price"] and bench_lows[1]["price"] < bench_lows[0]["price"]:
        if _confirmed_recently(stock, i, stock_lows[1], params) and _confirmed_recently(bench, bench_index, bench_lows[1], params):
            later = max(bar_end(stock[stock_lows[1]["confirmed_index"]]),
                        bar_end(bench[bench_lows[1]["confirmed_index"]]))
            if later == end:
                out.append(_event(stock[i], 1, "rs_turn", stock_lows[1]["price"], i))
    stock_highs = _known(stock_pivots, "high", i)
    bench_highs = _known(bench_pivots, "high", bench_index)
    if stock_highs and bench_highs and stock_highs[1]["price"] < stock_highs[0]["price"] and bench_highs[1]["price"] > bench_highs[0]["price"]:
        if _confirmed_recently(stock, i, stock_highs[1], params) and _confirmed_recently(bench, bench_index, bench_highs[1], params):
            later = max(bar_end(stock[stock_highs[1]["confirmed_index"]]),
                        bar_end(bench[bench_highs[1]["confirmed_index"]]))
            if later == end:
                out.append(_event(stock[i], -1, "rs_turn", stock_highs[1]["price"], i))
    return out


def _confirmed_recently(bars, index, pivot, params):
    confirmed = pivot["confirmed_index"]
    return confirmed >= index - params.rs_confirm_bars + 1 and confirmed <= index


def _exhaustion(stock, i, bar, vwap, atr, move, params):
    if i < params.volume_window:
        return []
    base = median(stock[j]["volume"] for j in range(i - params.volume_window, i))
    if base is None or bar["volume"] < params.exhaustion_volume * base:
        return []
    mid = (bar["high"] + bar["low"]) / 2
    out = []
    stretched_down = (atr is not None and vwap is not None and bar["low"] <= vwap - params.exhaustion_atr * atr)
    stretched_down = stretched_down or (move is not None and move <= -params.exhaustion_move)
    if stretched_down and bar["close"] >= mid:
        out.append(_event(bar, 1, "exhaustion", bar["low"], i))
    stretched_up = (atr is not None and vwap is not None and bar["high"] >= vwap + params.exhaustion_atr * atr)
    stretched_up = stretched_up or (move is not None and move >= params.exhaustion_move)
    if stretched_up and bar["close"] <= mid:
        out.append(_event(bar, -1, "exhaustion", bar["high"], i))
    return out
