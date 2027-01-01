"""One line in, one call out. money_machine_ui_spec.md §5.

SYMBOL  DAYS  up/down  CONFIDENCE  why, and what would prove you wrong

The first tokens are the fields. A company name of two or three words
("rocket lab", "the market") is accepted when it is an alias or a stored name.
Everything after the confidence is the rationale.
"""
import difflib
import re
from dataclasses import dataclass
from decimal import Decimal

_FALSIFIER = re.compile(r"\b(?:wrong\s+if|wrong\s+when|invalid\s+if|fails\s+if)\b", re.I)
_DAYS = re.compile(r"^(5|20)d?$", re.I)
_CONF_TOKEN = re.compile(r"^(\d*\.\d+|\d+)%?$")
_DIRECTIONS = {"up": 1, "u": 1, "long": 1, "down": -1, "d": -1, "short": -1}

ERR_DAYS = "Days must be 5 or 20."
ERR_DIRECTION = "Direction must be up or down."
ERR_CONFIDENCE = "Confidence must be between 0.50 and 1.00 (or 50–100)."
ERR_RATIONALE = "Add a reason (at least 10 characters)."
WARN_FALSIFIER = ("No \"wrong if\" in this call. You can still lock it, "
                  "but you'll learn less from it.")


class ParseError(Exception):
    def __init__(self, errors, suggestions=None):
        self.errors = list(errors)
        self.suggestions = list(suggestions or [])
        super().__init__("; ".join(self.errors))


@dataclass
class ParsedCall:
    symbol: str
    name: str
    horizon: int
    direction: int          # +1 up, -1 down
    confidence: Decimal
    rationale: str
    warning: str | None


class Catalog:
    """Symbols, display names, and lower-case aliases. Built from mm or a test fixture."""

    def __init__(self, symbols, aliases=None):
        """symbols: {SYMBOL: name}. aliases: {lower-case alias: SYMBOL}."""
        self.symbols = {str(k).upper(): v for k, v in (symbols or {}).items()}
        self.aliases = {str(k).lower(): str(v).upper() for k, v in (aliases or {}).items()}

    def resolve(self, text):
        """(symbol, name) or None."""
        key = " ".join((text or "").split()).lower()
        if not key:
            return None
        for symbol, name in self.symbols.items():
            if symbol.lower() == key:
                return symbol, name
        symbol = self.aliases.get(key)
        if symbol in self.symbols:
            return symbol, self.symbols[symbol]
        matches = [s for s, name in self.symbols.items() if name.lower() == key]
        if len(matches) == 1:
            return matches[0], self.symbols[matches[0]]
        return None

    def suggestions(self, text, n=3):
        """Up to n symbols close to what was typed. Best first."""
        key = " ".join((text or "").split()).lower()
        if not key:
            return []
        scored = []
        seen_label = set()
        pool = [(s.lower(), s) for s in self.symbols]
        pool += [(name.lower(), s) for s, name in self.symbols.items()]
        pool += list(self.aliases.items())
        for label, symbol in pool:
            if (label, symbol) in seen_label:
                continue
            seen_label.add((label, symbol))
            ratio = difflib.SequenceMatcher(None, key, label).ratio()
            scored.append((ratio, symbol))
        scored.sort(key=lambda row: (-row[0], row[1]))
        out = []
        for ratio, symbol in scored:
            if symbol in out:
                continue
            if ratio < 0.45 and out:
                break
            if ratio < 0.34:
                break
            out.append(symbol)
            if len(out) >= n:
                break
        return out


def _field(token):
    return token.strip().strip(",.;:!")


def _confidence(token):
    """Decimal in [0.50, 1], or None when the token is not a confidence."""
    match = _CONF_TOKEN.match(token or "")
    if not match:
        return None
    number = Decimal(match.group(1))
    if number > 1:
        number = number / Decimal(100)
    if number < Decimal("0.50") or number > 1:
        return None
    return number


def _unknown(catalog, token):
    shown = token.strip().upper()
    ideas = catalog.suggestions(token)
    message = f"Unknown symbol {shown}."
    if ideas:
        message += " Did you mean: " + ", ".join(ideas)
    return ParseError([message], ideas)


def parse_call(text, catalog):
    """ParsedCall, or ParseError. The first broken field wins, so the message is one line."""
    tokens = [t for t in (text or "").split() if t]
    if not tokens:
        raise _unknown(catalog, "")

    symbol = name = None
    head = 1
    for width in (3, 2, 1):
        if len(tokens) < width:
            continue
        found = catalog.resolve(" ".join(_field(t) for t in tokens[:width]))
        if found:
            symbol, name = found
            head = width
            break
    if symbol is None:
        raise _unknown(catalog, _field(tokens[0]))

    rest = tokens[head:]
    if not rest or _DAYS.match(_field(rest[0])) is None:
        raise ParseError([ERR_DAYS])
    horizon = int(_DAYS.match(_field(rest[0])).group(1))

    if len(rest) < 2 or _field(rest[1]).lower() not in _DIRECTIONS:
        raise ParseError([ERR_DIRECTION])
    direction = _DIRECTIONS[_field(rest[1]).lower()]

    if len(rest) < 3 or _confidence(_field(rest[2])) is None:
        raise ParseError([ERR_CONFIDENCE])
    confidence = _confidence(_field(rest[2]))

    rationale = " ".join(rest[3:]).strip()
    if len(rationale) < 10:
        raise ParseError([ERR_RATIONALE])

    warning = None if _FALSIFIER.search(rationale) else WARN_FALSIFIER
    return ParsedCall(symbol, name, horizon, direction, confidence, rationale, warning)
