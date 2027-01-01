"""Thresholds for the turn tests. Bump VERSION when any number changes.

The scoreboard never mixes versions. money_machine_turns_spec.md §5.
"""
import datetime as dt
from dataclasses import dataclass


VERSION = 1


@dataclass(frozen=True)
class Params:
    version: int = VERSION
    pivot_wing: int = 2
    pivot_min_atr: float = 0.5
    atr_bars: int = 14
    structure_lookback: int = 12
    vwap_below_bars: int = 6
    vwap_volume_multiple: float = 1.5
    volume_window: int = 12
    failed_break_span: int = 3          # bars from the first break through the reclaim, inclusive
    rs_confirm_bars: int = 6
    exhaustion_atr: float = 2.0
    exhaustion_move: float = 2.0
    exhaustion_volume: float = 3.0
    score_window: int = 6
    alert_score: int = 3
    alert_with_structure: int = 2
    no_alert_before: dt.time = dt.time(9, 45)
    no_alert_after: dt.time = dt.time(15, 50)
    rth_open: dt.time = dt.time(9, 30)
    rth_close: dt.time = dt.time(16, 0)
    premarket_open: dt.time = dt.time(8, 0)
    opening_range_minutes: int = 15
    rel_volume_min_sessions: int = 5
    baseline_count: int = 4
    baseline_start: dt.time = dt.time(9, 45)
    baseline_end: dt.time = dt.time(15, 0)


DEFAULT = Params()
