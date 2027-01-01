#!/usr/bin/env python3
"""Arithmetic said out loud, worked out in code: "What is 2 plus 2?",
"15 percent of 80", "square root of 144", "add 2, 3 and 4".

answer(text) -> {"value", "speech"} or None. None unless the whole utterance
is a sum: one other word ("add milk to the list", "what is my LDL") and it is
not arithmetic, so the turn goes where it always went.
"""
import ast
import math
import operator
import re

_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
          "seven": 7, "eight": 8, "nine": 9}
_TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
          "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}
_SCALES = {"thousand": 10 ** 3, "million": 10 ** 6, "billion": 10 ** 9, "trillion": 10 ** 12}

# Words that can surround a sum without making it something else.
_FILLER = {"albert", "sir", "please", "hey", "ok", "okay", "so", "um", "uh", "well", "what",
           "what's", "whats", "is", "are", "does", "do", "how", "much", "equal", "equals",
           "make", "makes", "calculate", "compute", "solve", "tell", "me", "can", "could",
           "you", "the", "answer", "quick", "math", "exactly", "up", "together"}

_PHRASES = [  # longest first
    (("raised", "to", "the", "power", "of"), ("op", "**")),
    (("to", "the", "power", "of"), ("op", "**")),
    (("to", "the", "power"), ("op", "**")),
    (("raised", "to"), ("op", "**")),
    (("multiplied", "by"), ("op", "*")),
    (("divided", "by"), ("op", "/")),
    (("square", "root", "of"), ("fn", "sqrt")),
    (("square", "root"), ("fn", "sqrt")),
    (("per", "cent", "of"), ("op", "pct")),
    (("percent", "of"), ("op", "pct")),
    (("half", "of"), ("half", None)),
]
_SINGLE = {"plus": ("op", "+"), "minus": ("op", "-"), "times": ("op", "*"), "x": ("op", "*"),
           "over": ("op", "/"), "squared": ("post", 2), "cubed": ("post", 3),
           "negative": ("neg", None), "add": ("verb", "add"), "sum": ("verb", "add"),
           "subtract": ("verb", "sub"), "multiply": ("verb", "mul"), "divide": ("verb", "div"),
           "and": ("sep", "and"), "to": ("sep", "to"), "from": ("sep", "from"),
           "by": ("sep", "by"), "of": ("sep", "of")}
_PY = {"+": "+", "-": "-", "*": "*", "/": "/", "**": "**", "pct": "/100*"}
# A phone number, as Whisper or the digit cleanup writes one, is not a sum.
_PHONE = re.compile(r"(?<!\d)\d{3}-(?:\d{3}-)?\d{4}(?!\d)")
_SAID = {"+": "plus", "-": "minus", "*": "times", "/": "divided by", "**": "to the power of",
         "pct": "percent of"}


def _tokens(text):
    t = (text or "").lower().replace("\u2019", "'")
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)                     # 1,250 -> 1250
    t = re.sub(r"(?<=\d)\s*-\s*(?=\d)", " minus ", t)
    t = re.sub(r"(?<![\w.])-(?=\d)", " negative ", t)
    t = re.sub(r"(?<=\d)\s*x\s*(?=\d)", " times ", t)
    t = re.sub(r"(?<=\d)\s*/\s*(?=\d)", " divided by ", t)
    for sym, words in (("\u00d7", " times "), ("*", " times "), ("\u00f7", " divided by "),
                       ("+", " plus "), ("^", " to the power of "), ("%", " percent "),
                       ("=", " equals "), ("-", " ")):
        t = t.replace(sym, words)
    return re.findall(r"\d+(?:\.\d+)?|[a-z']+", t)


def _number_words(toks, i):
    """'one hundred and twenty', 'twenty five', 'three point five' -> (value, next i)."""
    total = current = 0
    j, last = i, None
    while j < len(toks):
        w = toks[j]
        nxt = toks[j + 1] if j + 1 < len(toks) else ""
        if w in _UNITS and last in (None, "tens", "hundred", "scale", "and"):
            current += _UNITS[w]; last = "unit"
        elif (w in _TEENS or w in _TENS) and last in (None, "hundred", "scale", "and"):
            current += _TEENS.get(w) or _TENS[w]; last = "tens" if w in _TENS else "teen"
        elif w == "hundred" and (last in ("unit", "teen", "a") or (last == "tens" and current < 100)):
            current = (current or 1) * 100; last = "hundred"
        elif w in _SCALES and (current or last == "a"):
            total += (current or 1) * _SCALES[w]; current = 0; last = "scale"
        elif w == "a" and last is None and (nxt == "hundred" or nxt in _SCALES):
            last = "a"
        elif w == "and" and last in ("hundred", "scale") and (nxt in _UNITS or nxt in _TEENS or nxt in _TENS):
            last = "and"
        elif w == "point" and last in (None, "unit", "teen", "tens", "hundred", "scale"):
            digits, k = "", j + 1
            while k < len(toks) and toks[k] in _UNITS:
                digits += str(_UNITS[toks[k]]); k += 1
            if not digits:
                break
            return total + current + float("0." + digits), k
        else:
            break
        j += 1
    if last in (None, "a", "and"):
        return None, i
    return total + current, j


def _number(toks, i):
    t = toks[i]
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        v, j = (float(t) if "." in t else int(t)), i + 1
        if j < len(toks) and toks[j] == "hundred":
            v, j = v * 100, j + 1
        if j < len(toks) and toks[j] in _SCALES:
            v, j = v * _SCALES[toks[j]], j + 1
        return v, j
    return _number_words(toks, i)


def _items(text):
    toks = _tokens(text)
    items, i = [], 0
    while i < len(toks):
        hit = next(((item, len(words)) for words, item in _PHRASES
                    if tuple(toks[i:i + len(words)]) == words), None)
        if hit:
            items.append(hit[0]); i += hit[1]
            continue
        v, j = _number(toks, i)
        if v is not None:
            items.append(("num", v)); i = j
            continue
        if toks[i] in _SINGLE:
            items.append(_SINGLE[toks[i]])
        elif toks[i] not in _FILLER:
            return None                                   # a word that is not arithmetic
        i += 1
    return items


def _verb_form(verb, items):
    """'add 2 and 3', 'subtract 3 from 10', 'multiply 6 by 7', 'divide 10 by 4' -> plain items."""
    items = [it for it in items if it != ("sep", "of")]  # "sum of 2 and 3"
    kinds = [k for k, _ in items]
    if verb == "add":
        out = []
        for it in items:
            if it[0] == "sep" and it[1] in ("and", "to"):
                it = ("op", "+")
            elif it[0] == "num" and out and out[-1][0] in ("num", "post"):
                out.append(("op", "+"))                   # "add 2, 3 and 4": the commas are gone
            out.append(it)
        return out if ("op", "+") in out else None
    if kinds == ["num", "sep", "num"]:
        a, (_, sep), b = items
        if verb == "sub" and sep == "from":
            return [b, ("op", "-"), a]
        if verb == "mul" and sep in ("by", "and"):
            return [a, ("op", "*"), b]
        if verb == "div" and sep == "by":
            return [a, ("op", "/"), b]
    if kinds == ["num", "op", "num"] and items[1][1] == {"mul": "*", "div": "/", "sub": "-"}.get(verb):
        return items
    return None


def _expression(items):
    """items -> (python expression, words said back) or None."""
    if items and items[0][0] == "verb":
        items = _verb_form(items[0][1], items[1:])
        if not items:
            return None
    py, said, i, did = [], [], 0, False
    while True:
        pre = []
        while i < len(items) and items[i][0] in ("neg", "fn", "half"):
            pre.append(items[i][0]); i += 1
        if i >= len(items) or items[i][0] != "num":
            return None
        term, words = repr(items[i][1]), _say(items[i][1])
        i += 1
        while i < len(items) and items[i][0] == "post":
            term, words = f"({term})**{items[i][1]}", words + (" squared" if items[i][1] == 2 else " cubed")
            i += 1; did = True
        for p in reversed(pre):                           # "square root of negative 4" is sqrt(-4)
            if p == "neg":
                term, words = f"(-{term})", "negative " + words
            elif p == "fn":
                term, words, did = f"sqrt({term})", "the square root of " + words, True
            else:
                term, words, did = f"({term})/2", "half of " + words, True
        py.append(term); said.append(words)
        if i == len(items):
            break
        if items[i][0] != "op":
            return None
        py.append(_PY[items[i][1]]); said.append(_SAID[items[i][1]])
        i += 1; did = True
    return (" ".join(py), " ".join(said)) if did else None


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(b) > 100 or abs(a) > 10 ** 6):
            raise OverflowError("too big to say")
        return _BINOPS[type(node.op)](a, b)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sqrt"
            and len(node.args) == 1):
        v = _eval(node.args[0])
        if v < 0:
            raise ValueError("square root of a negative number")
        return math.sqrt(v)
    raise ValueError("not arithmetic")


def _say(x):
    """A number as it should be spoken: commas from 10,000 up (a bare 5+ digit
    run is read digit by digit), 'negative' for minus."""
    if isinstance(x, float) and x.is_integer() and abs(x) < 1e15:
        x = int(x)
    if x < 0:
        return "negative " + _say(-x)
    if isinstance(x, int):
        return f"{x:,}" if x >= 10000 else str(x)
    s = f"{x:,.2f}" if x >= 10000 else f"{x:.2f}"
    s = s.rstrip("0").rstrip(".")
    return s if s not in ("0", "") else f"{x:.2g}"


def answer(text):
    """{"value": number or None, "speech": "2 plus 2 is 4."} or None (not arithmetic)."""
    if _PHONE.search(text or ""):
        return None
    items = _items(text)
    if not items:
        return None
    built = _expression(items)
    if not built:
        return None
    expr, said = built
    try:
        value = _eval(ast.parse(expr, mode="eval"))
    except ZeroDivisionError:
        return {"value": None, "speech": "Dividing by zero has no answer, sir."}
    except ValueError:
        return {"value": None, "speech": "That has no real answer, sir."}
    except (OverflowError, SyntaxError):
        return None
    if isinstance(value, complex) or math.isnan(value) or math.isinf(value):
        return {"value": None, "speech": "That has no real answer, sir."}
    exact = isinstance(value, int) or abs(round(value, 2) - value) < 1e-9 * max(1.0, abs(value))
    return {"value": value, "speech": f"{said} is {'' if exact else 'about '}{_say(value)}."}
