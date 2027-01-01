#!/usr/bin/env python3
"""list_learner.py -- the background shortcut learner for "List my <X>" (2026-12-05).

When Qwen maps an unknown word to a list (suppliers -> vendors), list_catalog
logs it to ~/voice/logs/list_synonyms.jsonl. This job reviews that log in quiet
time and, only if every rule below holds, saves the word as a synonym so Albert
resolves it instantly next time, without Qwen:

  1. used at least MIN_USES times (uses within 60 s of each other count once);
  2. every use mapped to the same list, with no extra filter word;
  3. the target is a source in the whitelist registry that the early resolver
     can use (not one an older command already owns);
  4. the user never corrected Albert: none of the next turns (within 60 s of a use,
     read from Albert's turn log) was "no / wrong / not that ..." or a request
     for a different list; at least MIN_USES uses were found in the turn log;
  5. the word collides with nothing: no registry name, note-title word,
     existing synonym, older command word (notes, labs, meds ...) or pager word;
  6. not blocked by `--undo`;
  7. then one short Qwen call (think off, temperature 0) must agree the word
     means that list. Rules 1-6 gate it; Qwen can only veto, never approve alone.
  Qwen's verdict is remembered, so a word is checked once.

It runs from list-learner.timer (every 30 min, plus 00:40) and skips the run
when Albert answered a question in the last 15 minutes.

    python list_learner.py --run           what the timer runs (quiet check first)
    python list_learner.py --dry-run       show what would be approved; saves nothing
    python list_learner.py --force         run now, ignoring the quiet check
    python list_catalog.py --suggestions   learned / pending / blocked, with reasons
    python list_catalog.py --undo <word>   remove a word and never learn it again
"""
import datetime
import json
import os
import re
import sys
import time

import list_catalog as lc

QUIET_MINUTES = 15
MIN_USES = 2
DEDUPE_S = 60            # uses closer than this count once (a repeat is not a second vote)
CORRECT_S = 60           # a correction must come this soon after the answer
TURN_TAIL_BYTES = 8_000_000
TURN_LOG = os.path.expanduser(os.environ.get("ALBERT_LOG", "~/voice/logs/turns.jsonl"))
AUTO_LOG = os.path.expanduser(os.environ.get("ALBERT_LIST_AUTO_LOG", "~/voice/logs/list_synonyms_auto.jsonl"))
STATE_FILE = os.path.expanduser(os.environ.get("ALBERT_LIST_STATE", "~/voice/logs/list_synonyms_state.json"))

_REJECT = re.compile(
    r"^\W*(?:(?:no|nope|nah|wrong|incorrect|negative)\b|not\s+that\b|not\s+what\s+i\b|"
    r"that(?:'s|\s+is|s)?\s+(?:not|wrong|incorrect)\b|never\s*mind\b|cancel\s+that\b|undo\s+that\b|"
    r"i\s+(?:said|meant|asked)\b)", re.I)
# Words that already mean something else to Albert: never learned as a list name.
_PAGER_WORDS = {"next", "previous", "prev", "back", "more", "stop", "done", "close", "last", "first",
                "yes", "no", "ok", "okay", "it", "that", "this", "them", "these", "those", "all",
                "everything", "anything", "something", "things", "stuff"}


# ------------------------------------------------------------------ files
def _now():
    return datetime.datetime.now()


def _ts(dt=None):
    return (dt or _now()).isoformat(timespec="seconds")


def read_jsonl(path, tail_bytes=None):
    """Rows of a JSONL file, tolerating NUL / binary garbage lines. [] if missing."""
    try:
        with open(path, "rb") as fh:
            if tail_bytes:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - tail_bytes))
                if size > tail_bytes:
                    fh.readline()                      # drop the partial first line
            raw = fh.read()
    except OSError:
        return []
    rows = []
    for line in raw.split(b"\n"):
        line = line.replace(b"\x00", b"").strip()
        if not line:
            continue
        try:
            r = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    return rows


def _parse_ts(v):
    try:
        return datetime.datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def append_jsonl(path, row):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(d):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


# ------------------------------------------------------------------ quiet check
def turn_rows(path=None):
    path = path or TURN_LOG
    rows = [r for r in read_jsonl(path, TURN_TAIL_BYTES) if r.get("event") == "turn"]
    for r in rows:
        r["_t"] = _parse_ts(r.get("ts"))
    rows = [r for r in rows if r["_t"]]
    rows.sort(key=lambda r: r["_t"])
    return rows


def minutes_since_last_turn(turns, now=None):
    """Minutes since Albert's last answered turn; None when there is none on record."""
    if not turns:
        return None
    return ((now or _now()) - turns[-1]["_t"]).total_seconds() / 60.0


# ------------------------------------------------------------------ evidence
def _is_qwen_page(t):
    names = [c.get("name") for c in (t.get("tools") or [])]
    return t.get("kind") == "list_page" and "list_catalog_qwen" in names


def classify_followups(word_norm, followups):
    """'reject' text, 'different' list request, or None, from the turns after an answer."""
    for t in followups:
        text = (t.get("text") or "").strip()
        if _REJECT.match(text):
            return "rejected: " + text[:40]
        other = lc.parse_list_request(text)
        if other and lc.norm_noun(other) != word_norm:
            return "different list request: " + text[:40]
    return None


def use_evidence(row, turns):
    """For one logged Qwen mapping: did the answer reach the user (turn found) and was it corrected?"""
    u = _parse_ts(row.get("ts"))
    word = lc.norm_noun(row.get("noun") or row.get("norm") or "")
    if not u:
        return {"found": False, "correction": None}
    for i, t in enumerate(turns):
        dt = (t["_t"] - u).total_seconds()
        if -3 <= dt <= 40 and _is_qwen_page(t):
            follow = [x for x in turns[i + 1:i + 4] if 0 <= (x["_t"] - t["_t"]).total_seconds() <= CORRECT_S]
            return {"found": True, "correction": classify_followups(word, follow)}
    return {"found": False, "correction": None}


def collapse_uses(rows):
    """Drop a use that repeats the same word within DEDUPE_S of the last one kept."""
    kept, last = [], {}
    for r in sorted(rows, key=lambda r: r.get("ts") or ""):
        t = _parse_ts(r.get("ts"))
        k = r.get("norm")
        if t and k in last and (t - last[k]).total_seconds() < DEDUPE_S:
            continue
        if t:
            last[k] = t
        kept.append(r)
    return kept


# ------------------------------------------------------------------ rules
def collision(word_norm, notes, synonyms):
    """Why this word may not become a synonym, or None."""
    if not word_norm:
        return "empty"
    if word_norm in _PAGER_WORDS or word_norm.split()[0] in _PAGER_WORDS:
        return "pager/command word"
    if word_norm.split()[0] in lc.OWNED_HEADS or word_norm.split()[0] in {lc.norm_noun(h) for h in lc.OWNED_HEADS}:
        return "an older command owns this word"
    if lc.resolve(word_norm, notes=notes, synonyms=synonyms, include_owned=True) is not None:
        return "already resolves (registry, note group or synonym)"
    if lc.fuzzy_notes(word_norm, notes):
        return "matches a note title"
    return None


def evaluate(rows, turns, notes, synonyms, blocked, state=None):
    """Judge every Qwen-mapped word in the suggestion log. No Qwen, no writes.

    Returns a list of dicts (sorted by uses): norm, noun, source, uses, verified,
    corrections, status ('ready' | 'pending' | 'learned' | 'blocked'), reason."""
    state = state or {}
    by = {}
    for r in rows:
        if r.get("via") == "qwen" and r.get("norm"):
            by.setdefault(r["norm"], []).append(r)
    blocked_n = {lc.norm_noun(b) for b in blocked}
    out = []
    for norm, rs in by.items():
        uses = collapse_uses(rs)
        sources = {(r.get("kind"), r.get("source")) for r in uses}
        contains = {r.get("contains") or "" for r in uses}
        ev = [use_evidence(r, turns) for r in uses]
        verified = sum(1 for e in ev if e["found"])
        corrections = [e["correction"] for e in ev if e["correction"]]
        first = sorted(sources, key=str)[0]
        item = {"norm": norm, "noun": uses[-1].get("noun") or norm, "source": first[1], "kind": first[0],
                "uses": len(uses), "verified": verified, "corrections": len(corrections),
                "correction_detail": corrections[:3], "last": uses[-1].get("ts"), "status": "pending",
                "reason": ""}
        if norm in blocked_n:
            item.update(status="blocked", reason="undone: never re-learned")
        elif synonyms.get(norm):
            item.update(status="learned", reason="already a synonym")
        elif len(sources) > 1:
            item["reason"] = "mapped to different lists: " + ", ".join(sorted(str(s[1]) for s in sources))
        elif contains != {""}:
            item["reason"] = "Qwen added a filter word; needs a person to approve"
        elif first[0] != "source" or first[1] not in lc.SOURCES:
            item["reason"] = "target is not a registry list (note group or fuzzy); needs a person to approve"
        elif lc.SOURCES[first[1]]["owned"]:
            item["reason"] = "target belongs to an older command (no effect); needs a person"
        elif item["uses"] < MIN_USES:
            item["reason"] = f"used {item['uses']} time(s); needs {MIN_USES}"
        elif corrections:
            item["reason"] = "the user corrected Albert: " + corrections[0]
        elif verified < MIN_USES:
            item["reason"] = f"only {verified} use(s) found in the turn log; needs {MIN_USES}"
        else:
            why = collision(norm, notes, synonyms)
            if why:
                item["reason"] = "collision: " + why
            else:
                v = state.get(norm) or {}
                if v.get("source") == item["source"] and v.get("qwen") is False:
                    item["reason"] = "Qwen sanity check said no"
                else:
                    item.update(status="ready", reason="passes all rules; Qwen sanity check next")
        out.append(item)
    out.sort(key=lambda i: (-i["uses"], i["norm"]))
    return out


# ------------------------------------------------------------------ Qwen sanity check
SANITY_SYSTEM = ("You check a voice-assistant shortcut. Reply with JSON only: {\"same\": true} or "
                 "{\"same\": false}. true only if the spoken word is a natural, unambiguous way to ask for "
                 "the described list. If it could reasonably mean something else, answer false.")


def qwen_sanity(noun, source, client=None, model=None):
    """True / False from one short Qwen call; None if Qwen could not answer."""
    if client is None:
        try:
            import ollama
            client = ollama.Client(host=lc.OLLAMA_HOST, timeout=lc.QWEN_TIMEOUT_S)
        except Exception:                                  # noqa: BLE001
            return None
    desc = lc.SOURCES[source]["desc"]
    try:
        resp = client.chat(model=model or os.environ.get("ALBERT_MODEL", "qwen3.6:35b"),
                           messages=[{"role": "system", "content": SANITY_SYSTEM},
                                     {"role": "user", "content": f'Spoken word: "{noun}"\nList: {source} -- {desc}'}],
                           format="json", think=False, options={"temperature": 0, "num_predict": 20})
        msg = resp["message"] if isinstance(resp, dict) else resp.message
        raw = msg["content"] if isinstance(msg, dict) else msg.content
        data = json.loads(raw)
    except Exception:                                      # noqa: BLE001
        return None
    return data.get("same") is True if isinstance(data, dict) and "same" in data else None


# ------------------------------------------------------------------ approve / undo
def _save_learned(word_norm, source, meta):
    data = lc.read_learned()
    data["synonyms"][word_norm] = source
    data["blocked"] = [b for b in data["blocked"] if lc.norm_noun(b) != word_norm]
    data["meta"][word_norm] = meta
    lc.write_learned(data)


def approve_manual(word, source):
    w = lc.norm_noun(word)
    if source not in lc.SOURCES or not w:
        print(f"unknown source {source!r}; choose from {', '.join(lc.SOURCES)}")
        return 2
    _save_learned(w, source, {"by": "manual", "at": _ts()})
    append_jsonl(AUTO_LOG, {"ts": _ts(), "action": "approve", "mode": "manual", "word": w, "target": source})
    print(f"approved: {w} -> {source}  (saved to {lc.LEARNED_FILE}; live without a restart)")
    return 0


def undo(word):
    w = lc.norm_noun(word)
    if not w:
        print("usage: python list_catalog.py --undo <word>")
        return 2
    data = lc.read_learned()
    was = data["synonyms"].pop(w, None)
    data["meta"].pop(w, None)
    if w not in {lc.norm_noun(b) for b in data["blocked"]}:
        data["blocked"].append(w)
    lc.write_learned(data)
    append_jsonl(AUTO_LOG, {"ts": _ts(), "action": "undo", "word": w, "was": was})
    st = read_state()
    st.pop(w, None)
    write_state(st)
    print(f"undone: {w}" + (f" (was -> {was})" if was else " (it was not learned)")
          + "; it will not be learned again. `--approve` can bring it back.")
    return 0


# ------------------------------------------------------------------ the run
def run(dry_run=False, force=False, now=None, client=None, notes=None, say=print):
    """One learning pass. Returns {'skipped': reason} or {'approved': [...], 'items': [...]}."""
    turns = turn_rows()
    idle = minutes_since_last_turn(turns, now)
    if not force and idle is not None and idle < QUIET_MINUTES:
        say(f"skip: Albert answered a question {idle:.0f} min ago (quiet means {QUIET_MINUTES}+ min)")
        return {"skipped": "busy"}
    rows = read_jsonl(lc.SUGGESTION_LOG)
    if not any(r.get("via") == "qwen" for r in rows):
        say("nothing to review: no Qwen-mapped words in the suggestion log")
        return {"approved": [], "items": []}
    learned = lc.read_learned()
    try:
        notes = lc.note_titles() if notes is None else notes
    except Exception as e:                                 # noqa: BLE001
        say(f"skip: could not read note titles ({e!r:.80})")
        return {"skipped": "db"}
    synonyms = lc.load_synonyms()
    state = read_state()
    items = evaluate(rows, turns, notes, synonyms, learned["blocked"], state)
    approved, dirty = [], False
    for it in items:
        if it["status"] != "ready":
            continue
        verdict = qwen_sanity(it["noun"], it["source"], client=client)
        if verdict is None:
            it.update(status="pending", reason="Qwen sanity check unavailable; will retry")
            continue
        if not dry_run:
            state[it["norm"]] = {"qwen": verdict, "source": it["source"], "at": _ts()}
            dirty = True
        if not verdict:
            it.update(status="pending", reason="Qwen sanity check said no")
            continue
        it.update(status="approved", reason="approved" if not dry_run else "would approve")
        approved.append(it)
        if not dry_run:
            _save_learned(it["norm"], it["source"], {"by": "auto", "at": _ts(), "uses": it["uses"]})
            append_jsonl(AUTO_LOG, {"ts": _ts(), "action": "approve", "mode": "auto", "word": it["norm"],
                                    "heard_as": it["noun"], "target": it["source"], "uses": it["uses"],
                                    "verified_in_turn_log": it["verified"], "corrections": it["corrections"],
                                    "qwen_sanity": True})
    if dirty:
        write_state(state)
    verb = "would approve" if dry_run else "approved"
    say(f"{verb}: " + (", ".join(f"{a['norm']} -> {a['source']} ({a['uses']} uses)" for a in approved) or "nothing"))
    for it in items:
        if it["status"] not in ("approved", "learned", "blocked"):
            say(f"  pending: {it['norm']} -> {it['source']}  [{it['uses']} use(s), {it['corrections']} correction(s)]  {it['reason']}")
    return {"approved": approved, "items": items}


def print_suggestions():
    learned = lc.read_learned()
    curated = lc._read_json(lc.SYNONYM_FILE).get("synonyms", {})
    rows = read_jsonl(lc.SUGGESTION_LOG)
    try:
        notes = lc.note_titles()
    except Exception:                                      # noqa: BLE001
        notes = []
    items = evaluate(rows, turn_rows(), notes, lc.load_synonyms(), learned["blocked"], read_state())
    print("LEARNED (live now):")
    shown = False
    for w, src in sorted(lc.load_synonyms().items()):
        by = "curated" if w in {lc.norm_noun(k) for k in curated} else (learned["meta"].get(w) or {}).get("by", "learned")
        print(f"  {w} -> {src}   [{by}]")
        shown = True
    print("  (none)" if not shown else "", end="" if shown else "\n")
    print("PENDING REVIEW:")
    pend = [i for i in items if i["status"] in ("pending", "ready")]
    for i in pend:
        print(f"  {i['norm']} -> {i['source']}   {i['uses']} use(s), {i['verified']} seen in turn log, "
              f"{i['corrections']} correction(s): {i['reason']}")
    if not pend:
        print("  (none)")
    print("BLOCKED (undone; never re-learned):")
    print("  " + (", ".join(sorted(learned["blocked"])) or "(none)"))
    print("Approve by hand: python list_catalog.py --approve <word> <source>   |   undo: --undo <word>")
    return 0


def main(argv):
    dry = "--dry-run" in argv
    force = "--force" in argv or dry
    if "--run" not in argv and not force:
        print(__doc__)
        return 0
    try:
        run(dry_run=dry, force=force)
    except Exception as e:                                 # noqa: BLE001 -- a timer job must never crash noisily
        print(f"list_learner error: {e!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
