"""Sample standard deviation of daily excess returns.

Shared by event_drift and the turn board's "move versus normal". Fewer than
20 observations is not a normal yet.
"""
import math


def excess_stdev(values):
    nums = [float(v) for v in values if v is not None]
    if len(nums) < 20:
        return None
    mean = sum(nums) / len(nums)
    var = sum((x - mean) ** 2 for x in nums) / (len(nums) - 1)
    if var <= 0:
        return None
    return math.sqrt(var)


def move_multiple(stock_close, stock_prev, bench_close, bench_prev, stdev):
    """How many normal days this move is. None when the scale is unknown."""
    if not stock_close or not stock_prev or not bench_close or not bench_prev:
        return None
    if not stdev:
        return None
    excess = (float(stock_close) / float(stock_prev) - 1) - (float(bench_close) / float(bench_prev) - 1)
    return excess / float(stdev)


def format_move(multiple):
    """'−2.6× a normal day'."""
    if multiple is None:
        return "—"
    text = f"{multiple:+.1f}× a normal day"
    return text.replace("-", "−")
