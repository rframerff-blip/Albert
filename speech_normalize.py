#!/usr/bin/env python3
"""speech_normalize.py -- text <-> speech, both directions (voice_spec.md Step 3a).

OUTPUT  normalize(text)      written -> spoken, applied to every sentence just
                             before TTS. display_text is never normalized.
        split_sentences(t)   sentence splitter that respects decimals and "Dr."

INPUT   normalize_input(t)   spoken -> written, applied to every transcript
                             before routing. Turns "two two two, two two two,
                             one one one two" into 222-222-1112 so a dictated
                             phone number is stored as a number, not prose.
                             Nothing else is touched.

Pure functions, no I/O. Tested from /tmp during the build; the table in
voice_spec.md 3a is the contract.
"""
import re

# ----------------------------------------------------------------- output
_DIGIT_WORDS = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
                "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine"}

_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]

# Acronyms spelled letter by letter. Word-bounded, case-sensitive: "LDL" yes,
# "ldl" (rare) also handled below; a word like "Alt" (title case) is left alone.
_ACRONYMS = ["LDL", "HDL", "VLDL", "A1C", "HBA1C", "RBC", "WBC", "TSH", "PSA",
             "BUN", "ALT", "AST", "GGT", "ALP", "CRP", "EGFR", "GFR", "MCV",
             "MCH", "MCHC", "RDW", "MPV", "PCSK9", "SGPT", "SGOT", "LH", "FSH",
             "SHBG", "DHEA", "IGF", "CBC", "CMP", "BMI", "BP", "IU", "ID"]

_UNITS = [
    (r"mg/dL", "milligrams per deciliter"),
    (r"mmol/L", "millimoles per liter"),
    (r"umol/L|µmol/L|μmol/L", "micromoles per liter"),
    (r"nmol/L", "nanomoles per liter"),
    (r"pmol/L", "picomoles per liter"),
    (r"ng/mL", "nanograms per milliliter"),
    (r"ng/dL", "nanograms per deciliter"),
    (r"pg/mL", "picograms per milliliter"),
    (r"mIU/mL|mIU/L", "milli international units per milliliter"),
    (r"uIU/mL|µIU/mL|μIU/mL", "micro international units per milliliter"),
    (r"IU/L", "international units per liter"),
    (r"U/L", "units per liter"),
    (r"g/dL", "grams per deciliter"),
    (r"g/L", "grams per liter"),
    (r"mg", "milligrams"),
    (r"mcg|µg|μg", "micrograms"),
    (r"mL", "milliliters"),
    (r"10\^3/uL|K/uL|x10\^3/uL", "thousand per microliter"),
    (r"10\^6/uL|M/uL|x10\^6/uL", "million per microliter"),
]

PHONE = re.compile(r"\(?\b(\d{3})\)?[-.\s]?(\d{3})[-.\s]?(\d{4})\b")
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
DASHED_DATE = re.compile(r"\b(\d{2})-(\d{2})-(\d{4})\b")            # 09-18-2026
TIME_AMPM = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\b", re.I)
_DIGIT_RUN = re.compile(r"\b\d{5,}\b")                             # long codes: spell out


def _spell_digits(s):
    return " ".join(_DIGIT_WORDS[c] for c in s)


def _say_phone(m):
    return ", ".join(_spell_digits(g) for g in m.groups())


def _ordinal(n):
    n = int(n)
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _say_date(y, mo, d):
    try:
        y, mo, d = int(y), int(mo), int(d)
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            return None
    except ValueError:
        return None
    return f"{_MONTHS[mo - 1]} {_ordinal(d)}, {y}"


def _iso(m):
    return _say_date(m.group(1), m.group(2), m.group(3)) or m.group(0)


def _us(m):
    return _say_date(m.group(3), m.group(1), m.group(2)) or m.group(0)


def _time(m):
    h, mi, ap = m.group(1), m.group(2), m.group(3).lower()
    out = h if not mi or mi == "00" else f"{h}:{mi}"
    return f"{out} {ap}.m."


def normalize(text):
    """Written -> spoken. Order matters: phones before generic digits, dates
    before phones would misread 2026-09-02 as a phone (it can't -- 4-2-2 --
    but ISO dates go first anyway), units before acronyms (mg/dL contains
    none, but U/L would otherwise be spelled 'U L')."""
    t = text or ""
    t = ISO_DATE.sub(_iso, t)
    t = US_DATE.sub(_us, t)
    t = DASHED_DATE.sub(_us, t)
    t = PHONE.sub(_say_phone, t)
    t = TIME_AMPM.sub(_time, t)
    # Dosage shorthand: "1/2 pill", "1/4 tablet", "2x day".
    t = re.sub(r"(?<![\d/])1/2(?![\d/])", "half", t)
    t = re.sub(r"(?<![\d/])1/4(?![\d/])", "a quarter", t)
    t = re.sub(r"(?<![\d/])3/4(?![\d/])", "three quarters", t)
    t = re.sub(r"\b(\d+)\s?x\b(?!\d)", r"\1 times", t)
    for pat, spoken in _UNITS:
        t = re.sub(rf"(?<![A-Za-z]){pat}(?![A-Za-z])", spoken, t)
    t = re.sub(r"(\d)(milli|micro|nano|pico|grams|thousand|million|units)", r"\1 \2", t)  # "250mg" -> "250 milligrams"
    for a in _ACRONYMS:
        letters = " ".join(a)                          # "A1C" -> "A 1 C"
        t = re.sub(rf"\b{a}\b", letters, t)
        t = re.sub(rf"\b{a.lower()}\b", letters, t)
    t = _DIGIT_RUN.sub(lambda m: _spell_digits(m.group(0)), t)
    t = t.replace("&", " and ").replace("%", " percent")
    t = re.sub(r"(?<=\s)<\s*(?=\d)", "less than ", t)
    t = re.sub(r"(?<=\s)>\s*(?=\d)", "greater than ", t)
    t = re.sub(r"^<\s*(?=\d)", "less than ", t)
    t = re.sub(r"^>\s*(?=\d)", "greater than ", t)
    t = re.sub(r"(?<=\d)\s*-\s*(?=\d)", " to ", t)          # 21-72 -> 21 to 72
    t = re.sub(r"[*_`#|]+", "", t)                          # stray markdown
    t = re.sub(r"\.m\.\.", ".m.", t)                        # "9 a.m.." -> "9 a.m."
    t = re.sub(r"\s+", " ", t).strip()
    return t


_ABBREV = ("Dr.", "Mr.", "Mrs.", "Ms.", "St.", "vs.", "etc.", "a.m.", "p.m.", "e.g.", "i.e.")


def split_sentences(text):
    """Split on . ? ! followed by whitespace and a capital/digit/quote; never
    inside decimals (98.2) or after the abbreviations above."""
    t = (text or "").strip()
    if not t:
        return []
    for a in _ABBREV:
        t = t.replace(a, a.replace(".", "\u2024"))          # protect
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", t)
    return [p.replace("\u2024", ".").strip() for p in parts if p.strip()]


def ensure_phrase(text):
    """Kokoro distorts a lone word ("Push?" came out "Pushee"). A spoken line
    needs at least two words. A token with a digit is data and stays exact."""
    words = re.findall(r"[A-Za-z0-9']+", text or "")
    if len(words) != 1 or any(c.isdigit() for c in words[0]):
        return text
    m = re.search(r"([.?!])\s*$", (text or "").strip())
    end = m.group(1) if m else "."
    bare = re.sub(r"[.?!]+$", "", (text or "").strip())
    return f"{bare}, sir{end}"


def spoken_chunks(text):
    """Pieces to speak separately. A new piece starts at a semicolon, a dash
    (em dash, en dash, or a spaced hyphen — not a hyphen inside a word, and
    not a number range), or where a word ends a line and more than one space
    follows (a blank line, or spaces around the line break).

    A quote credited on its own line, "... - Seneca" then a new line, speaks
    the name by itself. Otherwise Seneca is heard as the first word of the
    next line."""
    t = text or ""
    t = re.sub(r"(?<=\d)\s*-\s*(?=\d)", " to ", t)          # 21-72 stays one phrase
    credited = re.split(r"\s*[—–]\s*|\s+-\s+", t)
    blocks = []
    name = re.compile(
        r"^([A-Z][\w.'’-]{0,40}(?:\s+[A-Z][\w.'’-]{0,40}){0,3})"
        r"(?:\s*\n+\s*|\s+(?=[\"“«]))(?=\S)")
    for i, part in enumerate(credited):
        if i:
            m = name.match(part)
            if m:
                blocks.append(m.group(1))
                part = part[m.end():]
        blocks.append(part)
    def line_gap(m):
        gap = m.group(0)
        spaces = gap.count(" ") + gap.count("\t")
        if gap.count("\n") >= 2 or spaces > 1:
            return "\u241e"
        return " "
    out = []
    for block in blocks:
        block = re.sub(r"(?<=\w)[ \t]*\n+[ \t]*", line_gap, block)
        block = re.sub(r"\s*;\s*", "\u241e", block)
        for piece in block.split("\u241e"):
            for sentence in split_sentences(piece):
                n = normalize(sentence)
                if not n:
                    continue
                if not re.search(r"[.?!][\"'”»]?\s*$", n):
                    n += "."
                out.append(ensure_phrase(n))
    return out


# ----------------------------------------------------------------- input
_WORD_DIGITS = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "to": "2",
                "too": "2", "three": "3", "four": "4", "for": "4", "five": "5",
                "six": "6", "seven": "7", "eight": "8", "ate": "8", "nine": "9"}
_STRICT_DIGITS = {k: v for k, v in _WORD_DIGITS.items() if k not in ("to", "too", "for", "ate", "o")}
_DIGIT_TOKEN = re.compile(r"[a-z]+|\d|[,.\-]|\s+", re.I)


# Things Whisper reliably mishears in this vocabulary. Measured on the TTS ->
# STT loopback (2026-09-22); extend from the turn log, not from imagination.
_STT_FIXUPS = [
    (re.compile(r"\b(albert)[,.]?\s+watts\b", re.I), r"\1, what's"),
    (re.compile(r"\b(albert)[,.]?\s+wats\b", re.I), r"\1, what's"),
    (re.compile(r"\bask\s+(?:grok|grock|groc|grog|crock|croc|rock|brock|rocky|grawk)[\s\-]+slacks?\b", re.I), "ask Grok Slack"),
    (re.compile(r"\bask\s+slack[\s\-]+(?:grok|grock|groc|grog)\b", re.I), "ask Grok Slack"),
    (re.compile(r"\bask\s+(?:grock|groc|grog|crock|croc|rock|brock|rocky|grawk)(?:\s+with\s+a\s+g)?\b", re.I), "ask Grok"),
    (re.compile(r"\bask\s+grok\s+with\s+a\s+g\b", re.I), "ask Grok"),
    (re.compile(r"\bask\s+(?:clod|clawed|cloud|claud|klaud|clawd)\b", re.I), "ask Claude"),
    (re.compile(r"(\d)([A-Za-z]{2,})"), r"\1 \2"),          # "5LDL" -> "5 LDL"
]


def _stt_fixups(t):
    for pat, rep in _STT_FIXUPS:
        t = pat.sub(rep, t)
    return t


def normalize_input(text, stt_fixups=True, digit_runs=True):
    """Spoken -> written for digit runs. A run is 3+ consecutive digit words
    (or digits), allowing commas/dashes/'dash' between them. Homophones
    ('to', 'for') count only BETWEEN real digits, and a run needs three real
    ones, so 'I want to go for a walk', 'add 2 to 3' and '1 to 2 tablets' are
    untouched. 10-digit runs are written as a phone number; 7-digit runs as
    ddd-dddd; others as plain digits ("my pin is one two three four" -> 1234).

    `stt_fixups` False keeps the words as spoken (the digit runs are still
    written out): dictation is nobody's command, so "ask Rocky for the quote"
    must not become "ask Grok" in a note body. `digit_runs` False leaves the
    numbers as said too: arithmetic, where "1, 2, 3 and 4" is four numbers."""
    t = _stt_fixups(text or "") if stt_fixups else (text or "")
    if not digit_runs:
        return re.sub(r"[ \t]{2,}", " ", t).strip()
    tokens = re.findall(r"[A-Za-z]+|\d+|[^\sA-Za-z\d]+|\s+", t)
    out, i = [], 0
    while i < len(tokens):
        j, digits, started, kind, groups = i, [], False, None, 0
        real, keep = 0, (i, 0)            # real digits; where the run stood after the last one
        while j < len(tokens):
            tok = tokens[j]
            low = tok.lower()
            if tok.isspace() or tok in (",", "-"):
                j += 1
                continue
            if low == "dash" and started:
                j += 1
                continue
            if tok.isdigit() and len(tok) > 1:
                # Whisper often writes groups itself: "222, 222, 1112". Groups
                # only join other groups -- "125, six reps" is not 1256.
                if kind == "words":
                    break
                kind = "groups"; groups += 1
                got = list(tok)
            elif kind == "groups":
                break
            elif tok.isdigit():
                kind = "words"; got = [tok]
            elif low in _STRICT_DIGITS:
                kind = "words"; got = [_STRICT_DIGITS[low]]
            elif started and low in _WORD_DIGITS:
                digits.append(_WORD_DIGITS[low]); j += 1
                continue
            else:
                break
            digits.extend(got); real += len(got); started = True; j += 1
            keep = (j, len(digits))
        # A homophone that ended the run was the word: "...three four for the gate".
        j, digits = keep[0], digits[:keep[1]]
        if kind == "groups" and (groups < 2 or len(digits) not in (7, 10, 11)):
            digits = []                            # "125" or "100, 120, 125" are numbers, not a phone
        if len(digits) >= 3 and real >= 3:
            s = "".join(digits)
            if len(s) == 10:
                s = f"{s[:3]}-{s[3:6]}-{s[6:]}"
            elif len(s) == 11 and s[0] == "1":
                s = f"{s[1:4]}-{s[4:7]}-{s[7:]}"
            elif len(s) == 7:
                s = f"{s[:3]}-{s[3:]}"
            # keep one space of separation
            if out and not out[-1].endswith((" ", "\n")):
                out.append(" ")
            out.append(s)
            # carry on just after the last real digit
            i = j
            # re-insert a single space if the next token is a word
            if i < len(tokens) and re.match(r"[A-Za-z\d]", tokens[i]):
                out.append(" ")
            continue
        out.append(tokens[i])
        i += 1
    return re.sub(r"[ \t]{2,}", " ", "".join(out)).strip()



def fold_command_punct(text):
    """For command keyword matching only: punctuation between words becomes a
    space, and whitespace is collapsed. Voice dictation often inserts commas,
    dashes, and periods ('Play, Playlist', 'Go- To'). Apostrophes in
    contractions are kept. Do not use this on note or email bodies.
    """
    t = (text or "").replace("‘", "'").replace("’", "'")
    t = re.sub(r"(?<=\w)[^\w']+(?=\w)", " ", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip()


def command_span(original, folded_start, folded_end):
    """Slice of original corresponding to fold_command_punct(original)[start:end].

    Used to recover a regex group (a song or playlist name) from the original
    utterance after matching on the folded form, so hyphens in 'lo-fi' stay.
    """
    raw = original or ""
    folded = fold_command_punct(raw)
    before = folded[:folded_start]
    piece = folded[folded_start:folded_end]
    n_before = len(re.findall(r"\w+", before, flags=re.UNICODE))
    n_piece = len(re.findall(r"\w+", piece, flags=re.UNICODE))
    if n_piece == 0:
        return ""
    words = list(re.finditer(r"\w+", raw, flags=re.UNICODE))
    if n_before + n_piece > len(words):
        return command_remainder(original, folded_start)
    first = words[n_before]
    last = words[n_before + n_piece - 1]
    return raw[first.start():last.end()]


def command_remainder(original, folded_end):
    """Original text after a regex match that was run on fold_command_punct(original).

    Word tokens stay aligned; punctuation inside the remaining free-text
    argument (a question, a note body) is preserved.
    """
    raw = original or ""
    prefix = fold_command_punct(raw)[:folded_end]
    n = len(re.findall(r"\w+", prefix, flags=re.UNICODE))
    if not n:
        return raw.lstrip(" \t,.;:!?-–—")
    seen = 0
    last = None
    for last in re.finditer(r"\w+", raw, flags=re.UNICODE):
        seen += 1
        if seen == n:
            break
    if last is None or seen < n:
        return ""
    return raw[last.end():].lstrip(" \t,.;:!?-–—")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--in":
        print(normalize_input(" ".join(sys.argv[2:])))
    else:
        for s in split_sentences(" ".join(sys.argv[1:])):
            print(normalize(s))
