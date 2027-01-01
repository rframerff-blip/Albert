"""Albert's Money Machine commands. The screen and the voice use the same preview.

A call is never locked by the sentence that states it. Locking takes a separate
"confirm", or the Confirm button.
"""
import re

from blueprints.money.calls import (
    cancel_token, confirm_token, newest_voice_pending, preview_text)
from money_machine.db import connect_ui
import speech_normalize

_BEARISH = re.compile(r"\b(?:drop|falls?|falling|short)\b", re.I)
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
         "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
         "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

NAV_LINE = "Here's the Money Machine."
# Fast path for the common case. The listed phrases are whole utterances so a
# question that merely mentions a money machine is not a navigation.
# "money machine" as heard: Money Machine, money machines, moneymachine,
# money-machine, Mooney machine (2026-11-22).
_MM = r"(?:money|mooney|moneys)[\s-]*machines?"
# Ways to ask for a screen: go to / goto / pull up / open / show (me) / bring up /
# take me to / get / launch / switch to / navigate to / display.
_GO = (r"(?:go\s*(?:to|2|too)|goto|open(?:\s+up)?|show(?:\s+me)?|pull[\s-]*up|bring[\s-]*up|take\s+me\s+to"
       r"|get|launch|switch\s+to|navigate\s+to|display)")
NAV_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:"
    r"(?:" + _GO + r"\s+)?(?:the\s+|my\s+)?" + _MM + r"(?:\s+(?:screen|page))?"
    r"|" + _GO + r"\s+(?:the\s+|my\s+)?money\s+(?:screen|page)"
    r"|how\s+are\s+my\s+calls\s+doing"
    r"|show\s+me\s+today'?s\s+brief"
    r"|what\s+did\s+the\s+machine\s+say(?:\s+this\s+morning)?"
    r")"
    r"(?:\s+(?:for\s+me|please))*[\s,.!?]*$",
    re.I)
# The spec's instant pattern, also used inside a sentence that is otherwise just the command.
FAST_RE = re.compile(r"\b" + _MM + r"\b|\bmoney\s+screen\b", re.I)
LOG_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:please\s+)?"
    r"(?:log|enter|record)\s+(?:a\s+)?call\s*[:,]?\s*(?P<rest>.+?)\s*$",
    re.I)
CALLISH_RE = re.compile(
    r"\b(?:5|20)d?\s+(?:up|down|long|short|u|d)\s+(?:\d|\.\d)",
    re.I)
CONFIRM_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:please\s+)?"
    r"confirm(?:\s+(?:it|the\s+call|that|this))?(?:\s+please)?[\s,.!?]*$",
    re.I)
CANCEL_RE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:please\s+)?"
    r"(?:cancel(?:\s+(?:it|the\s+call|that|this))?|never\s*mind|forget\s+it)"
    r"(?:\s+please)?[\s,.!?]*$",
    re.I)


def _words(n):
    n = int(n)
    if n < 20:
        return _ONES[n]
    if n == 100:
        return "one hundred"
    if n < 100:
        ten, one = divmod(n, 10)
        return _TENS[ten] + ("" if one == 0 else "-" + _ONES[one])
    return str(n)


def readback(preview, rationale):
    """Direction is its own phrase. Speech-to-text mixes up up and down."""
    direction = "up" if int(preview["direction"]) == 1 else "down"
    horizon = "five" if int(preview["horizon"]) == 5 else "twenty"
    pct = _words(round(float(preview["confidence"]) * 100))
    line = (f"{preview['name']} — {direction} — {horizon} trading days, {pct} percent. "
            f"Locks for {preview['weekday']}'s open. Say confirm to lock it, or cancel.")
    if int(preview["direction"]) == 1 and _BEARISH.search(rationale or ""):
        line += " Your reason sounds bearish. Still up?"
    return line


def locked_line(result):
    direction = "up" if int(result["direction"]) == 1 else "down"
    return (f"Locked. {result['symbol']} {direction}, {result['horizon']} days, "
            f"for {result['weekday']}'s open.")


def navigate_url(pending_token=None):
    if pending_token:
        return f"/money?pending={pending_token}&return_to=albert"
    return "/money?return_to=albert"


def _finish_preview(conn, result, rationale):
    if not result.get("ok"):
        if result.get("duplicate"):
            ex = result["existing"]
            direction = "up" if int(ex["direction"]) == 1 else "down"
            line = (f"You already locked {ex['symbol']} {direction}, {ex['horizon']} days, "
                    f"for {ex['entry_label']}.")
            return {"line": line, "kind": "money_duplicate"}
        line = " ".join(result.get("errors") or ["I couldn't read that call."])
        return {"line": line, "kind": "money_parse_error"}
    conn.commit()
    line = readback(result, rationale)
    return {"line": line, "kind": "money_preview", "navigate": navigate_url(result["token"]),
            "token": result["token"]}


def draft_line(text, report_errors=True):
    """Parse a typed or spoken call line and leave it waiting for confirm."""
    try:
        with connect_ui() as conn:
            result = preview_text(conn, text, "voice")
            return _finish_preview(conn, result, text)
    except Exception as err:                                  # noqa: BLE001
        if not report_errors:
            return None
        return {"line": f"I couldn't log that. {err}", "kind": "money_error"}


def draft_fields(symbol_or_name, days, direction, confidence, rationale):
    """The tool form: the same parser sees one line built from the fields."""
    line = f"{symbol_or_name} {days} {direction} {confidence} {rationale or ''}".strip()
    return draft_line(line)


def confirm_voice():
    try:
        with connect_ui() as conn:
            token = newest_voice_pending(conn)
            if token is None:
                return None
            result = confirm_token(conn, token)
            if result.get("ok") or result.get("error") == "deadline":
                conn.commit()
            if result.get("ok"):
                return {"line": locked_line(result), "kind": "money_locked"}
            if result.get("error") == "deadline":
                line = readback(result, result.get("rationale") or "")
                line = "The open passed. " + line
                return {"line": line, "kind": "money_deadline",
                        "navigate": navigate_url(result.get("token"))}
            if result.get("duplicate"):
                return {"line": result.get("message") or "That call is already locked.",
                        "kind": "money_duplicate"}
            return {"line": "That preview isn't waiting any more.", "kind": "money_error"}
    except Exception:                                         # noqa: BLE001
        return None                                           # no list, or the tables aren't there


def cancel_voice():
    try:
        with connect_ui() as conn:
            token = newest_voice_pending(conn)
            if token is None:
                return None
            cancel_token(conn, token)
            conn.commit()
        return {"line": "Cancelled.", "kind": "money_cancelled"}
    except Exception:                                         # noqa: BLE001
        return None


def interpret(text, note_open=False, answer_pending=False):
    """A voice turn dict, or None when this isn't a Money Machine command.

    A note being dictated is never this. Confirm and cancel also stay out of
    the way while another question of ours is waiting for an answer.
    """
    if note_open or not (text or "").strip():
        return None
    # Keyword matching only: keep `text` for a log-call argument.
    folded = speech_normalize.fold_command_punct(text)
    if NAV_RE.match(folded) or (FAST_RE.search(folded) and _bare_nav(folded)):
        return {"line": NAV_LINE, "kind": "money_nav", "navigate": navigate_url(),
                "tool": "open_screen"}
    if answer_pending:
        return None
    if CONFIRM_RE.match(text):
        found = confirm_voice()
        if found:
            found["tool"] = "confirm_call"
        return found
    if CANCEL_RE.match(text):
        found = cancel_voice()
        if found:
            found["tool"] = "cancel_call"
        return found
    logged = LOG_RE.match(text)
    if logged:
        found = draft_line(logged.group("rest"))
        found["tool"] = "draft_call"
        return found
    if CALLISH_RE.search(text):
        found = draft_line(text.strip(), report_errors=False)
        if not found or (found.get("kind") == "money_parse_error"
                         and found["line"].startswith("Unknown symbol")):
            return None
        found["tool"] = "draft_call"
        return found
    return None


def _bare_nav(text):
    """The fast regex hit, and the utterance isn't a longer question."""
    stripped = FAST_RE.sub(" ", text)
    words = re.findall(r"[A-Za-z']+", stripped)
    filler = {"hey", "hi", "ok", "okay", "albert", "please", "the", "my", "a",
              "go", "to", "open", "show", "me", "pull", "up", "can", "you", "could", "would",
              "goto", "bring", "take", "get", "launch", "switch", "navigate", "display",
              "screen", "page", "for", "now"}
    return not any(w.lower() not in filler for w in words)
