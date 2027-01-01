"""Stop distance and share count. money_machine_turns_spec.md §8."""
import math
from decimal import Decimal


def _dec(value):
    return Decimal(str(value))


def distance_of(price, invalid):
    return abs(float(price) - float(invalid))


def chip_for(distance, atr):
    """'inside noise' under half an ATR, 'wide' over three."""
    if atr is None or atr <= 0 or distance is None:
        return None
    if distance < 0.5 * float(atr):
        return "inside noise"
    if distance > 3 * float(atr):
        return "wide"
    return None


def size_trade(price, invalid, risk_usd=None, max_position_usd=None, atr=None):
    """Shares, dollars, and the cap note. risk_usd None means the setting is empty."""
    price = float(price)
    invalid = float(invalid)
    dist = distance_of(price, invalid)
    chip = chip_for(dist, atr)
    pct = (dist / price) if price else None
    atr_units = (dist / float(atr)) if atr else None
    if risk_usd is None:
        return {
            "distance": dist, "pct": pct, "atr_units": atr_units, "chip": chip,
            "shares": None, "position": None, "risk_at_stop": None,
            "note": "set your risk", "capped": False,
        }
    if dist <= 0 or price <= 0:
        return {
            "distance": dist, "pct": pct, "atr_units": atr_units, "chip": chip,
            "shares": 0, "position": 0, "risk_at_stop": 0,
            "note": "stop is at the price", "capped": False,
        }
    shares = int(math.floor(_dec(risk_usd) / _dec(dist)))
    note = None
    capped = False
    if max_position_usd is not None and shares * price > float(max_position_usd):
        shares = int(math.floor(_dec(max_position_usd) / _dec(price)))
        capped = True
        risk_at = shares * dist
        note = f"capped by max position; risk at the stop is ${risk_at:,.2f}".replace(".00", "")
    return {
        "distance": dist, "pct": pct, "atr_units": atr_units, "chip": chip,
        "shares": shares, "position": shares * price,
        "risk_at_stop": shares * dist, "note": note, "capped": capped,
    }


def gap_line(bars):
    """Daily opens versus the prior close. bars are oldest first, with open and close."""
    gaps = []
    for prev, bar in zip(bars, bars[1:]):
        if not prev.get("close"):
            continue
        gaps.append(float(bar["open"]) / float(prev["close"]) - 1)
    gaps = gaps[-60:]
    if not gaps:
        return "No daily history yet."
    big = sum(1 for gap in gaps if abs(gap) >= 0.05)
    up = max(gaps)
    down = min(gaps)
    return (f"Opened 5% or more away from the prior close on {big} of the last {len(gaps)} sessions. "
            f"Largest: {up:+.0%} and {down:+.0%}.".replace("%", "%").replace("-", "−"))


ROBINHOOD_STOP = ("A Robinhood stop triggers only from 9:30 AM to 4:00 PM ET "
                  "and fills at the next available price.")
