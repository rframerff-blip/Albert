#!/usr/bin/env python3
"""Blueprint: voice -- Albert's ears and mouth on the server side.
Mounted at /voice (the browser client) and /api/voice/* (every client).

    POST /api/voice/turn         {session_id, text}            -> answer (text + speech)
    POST /api/voice/audio_turn   multipart audio (WAV) + fields -> answer + spoken WAV
    GET  /voice                  tap-to-talk page (PWA; Android, iPhone, Mac, anything)
    GET  /api/voice/health       what is up: Ollama, STT, TTS, headless

Per turn (voice_spec.md Step 2a):
    1. speech_normalize.normalize_input   spoken digits -> numerals
    2. ask_headless.route                  who answers: albert | claude | grok | grokslack
       + the sticky follow-up rule per session
    3. cloud route  -> Headless.ask_cloud
       grokslack    -> post to Slack, wait for that thread, speak the reply
       local route  -> plain question: Headless.albert directly (fast path);
                       nothing found -> "Push it, sir?" (yes -> Grok on the xAI API, no -> "OK.")
                       note command:   Qwen tool loop (create/update/search/ask)
    4. speech_normalize.normalize on every spoken sentence; display_text untouched

Rules honoured here: code routes, Qwen never picks the brain; a tool that
returns `speech` is spoken verbatim and ends the loop (tools return facts,
Qwen only repeats them -- so we do not even ask it to); private notes are
never spoken; audio is never logged; every /api/voice/* call needs the token.
"""
import asyncio
import base64
import datetime
import gzip
import io
from zoneinfo import ZoneInfo
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import difflib
import threading
import time
import wave

import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, Response, jsonify, render_template_string, request, send_file, url_for

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import albert_runtime                    # noqa: E402
import albert_settings                   # noqa: E402
import ask_headless                      # noqa: E402
import note_store                        # noqa: E402
import patient_store                     # noqa: E402
import speaker_id                        # noqa: E402  (the user's voice only)
import speech_normalize                  # noqa: E402
import spoken_math                       # noqa: E402
import lab_months                        # noqa: E402  (labs in the last N months)
import lab_test_period                   # noqa: E402  (one lab test over a period)
import tts_pace                          # noqa: E402  (trim Kokoro's silent edges)
import workout_store                     # noqa: E402

voice_bp = Blueprint("voice", __name__)

# ------------------------------------------------------------------ config
CFG = {
    "db": albert_settings.hippo_db(),
    "token": os.environ.get("ALBERT_TOKEN", ""),
    "ollama": os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"),
    "model": os.environ.get("ALBERT_MODEL", "qwen3.6:35b"),
    "stt": (os.environ.get("ALBERT_STT_HOST", "127.0.0.1"), int(os.environ.get("ALBERT_STT_PORT", "10300"))),
    "tts": (os.environ.get("ALBERT_TTS_HOST", "127.0.0.1"), int(os.environ.get("ALBERT_TTS_PORT", "10200"))),
    # The "do it" spotter: small fast Whisper (voice/systemd/albert-stt-fast.service).
    "stt_fast": (os.environ.get("ALBERT_STT_FAST_HOST", "127.0.0.1"), int(os.environ.get("ALBERT_STT_FAST_PORT", "10301"))),
    "tts_voice": os.environ.get("ALBERT_VOICE", "bm_george"),
    "log": os.path.expanduser(os.environ.get("ALBERT_LOG", "~/voice/logs/turns.jsonl")),
    "fast_path": os.environ.get("ALBERT_FAST_PATH", "1") != "0",
    "session_ttl": 300,        # seconds idle before a session forgets
    "history": 10,             # messages kept per session
    "sticky_s": 30,            # an unnamed turn continues the last route only this soon after it
}
NAME = ask_headless.ASSISTANT_NAME
MANILA = ZoneInfo("Asia/Manila")
# personality_spec.md: 0.6 so small talk varies. ALBERT_TEMPERATURE=0.4 if a
# tool-call regression shows up. The system prompt stays free of per-turn data
# so Ollama can reuse it (prompt_eval_count on the next turn should be small).
VOICE_TEMPERATURE = float(os.environ.get("ALBERT_TEMPERATURE", "0.6"))
_PERSONA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "persona")
_PERSONA_CORE = os.path.join(_PERSONA_DIR, "albert_core.md")
_PERSONA_LEARNED = str(albert_runtime.data_root() / "persona" / "albert_learned.md")

# Session mode (2026-09-22): the button is a toggle. One tap opens a session --
# Albert greets ONCE, then listens turn after turn through any pause -- and it
# ends on the next tap, on a goodbye phrase, or after IDLE_S with no question.
# No cue after individual answers; the greeting is the whole ceremony.
GREETING = os.environ.get("ALBERT_GREETING", "Yes sir, how can I help you?")
FAREWELL = "Goodbye sir, it's been a pleasure."
IDLE_S = int(os.environ.get("ALBERT_IDLE_S", "120"))
# End of speech = this much silence after the last word. 1.1 s cut questions
# off mid-sentence ("Albert, what was my last…"); a person pauses longer than
# that to find a word. 2 s costs a second of latency and gets whole questions.
# 2026-11-22: 2.3 s -- the user still got cut off at a thinking pause ("You know, ...").
SILENCE_MS = int(os.environ.get("ALBERT_SILENCE_MS", "2300"))
_BYE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)?[\s,]*albert[,.]?\s*)?"
    r"(?:that'?s all|that (?:will|'ll) be all|that'?s it|goodbye|good bye|bye(?:[\s-]*bye)?|"
    r"see (?:you|ya) later|adios|adiós|"
    r"end (?:the |this )?session|stop listening|go to sleep|"
    r"thank you[,.]? (?:albert|that'?s all)|thanks[,.]? (?:albert|that'?s all))"
    r"(?:[,.]?\s*(?:albert|sir|please|for now))?[.!]?\s*$", re.I)
# "Albert end" is a whole utterance. Bare "end" is not: it shows up inside answers.
_ALBERT_END = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?albert[,.]?\s*end[.!]?\s*$", re.I)
# One word, the whole utterance: "quit" or "end" (or "Albert, quit"). A longer
# sentence ("end of the workout") does not match.
_QUIT = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?(?:quit|end|stop)[.!]?\s*$", re.I)
# "this is personal" / a trailing "personal" keeps the miss on the box.
# "personal best" does not: a word follows "personal".
_KEEP_PERSONAL = re.compile(
    r"\b(?:this (?:one |request )?is personal|that(?:'s| is) personal|"
    r"keep (?:this |it )?personal|personal request|the request is personal|request is personal)\b"
    r"(?!\s*\?)"
    r"|(?<!\bis it )(?<!\bis that )(?<!\bis this )\bpersonal[.!]?\s*$", re.I)

_HEADLESS = None
_HL_LOCK = threading.Lock()


def headless():
    global _HEADLESS
    with _HL_LOCK:
        if _HEADLESS is None:
            _HEADLESS = ask_headless.Headless()
        return _HEADLESS


def warm():
    """Call once at app start (a thread is fine): loads MiniLM, the schema
    hash and the notes model so the first spoken question is not the slow one."""
    t = time.perf_counter()
    try:
        for phrase in (GREETING, FAREWELL, PUSH_PROMPT, PUSH_NO_LINE, LOCAL_FAILED):   # so the first tap answers at once
            phrase = speech_normalize.ensure_phrase(phrase)
            _opus_cached(phrase, _tts_cached(phrase))
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "warm_tts_skipped", "error": str(e)})   # TTS not up yet: cached on first use
    # QUEUE-FLOW (disabled 2026-09-25): background inbox poller. It only existed
    # to announce answers that arrived while Albert kept talking. Sync asks wait
    # in the turn; nothing is left waiting for a poller.
    # try:
    #     import slack_inbox
    #     slack_inbox.ensure_poller()                          # picks up questions still waiting from before
    # except Exception as e:                                   # noqa: BLE001
    #     _log({"event": "inbox_poller_failed", "error": str(e)})
    try:
        speaker_id.warm()                                    # voiceprint model, only if one is enrolled
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "speaker_warm_failed", "error": str(e)})
    try:
        headless().warm()
        note_store.load_model()
        system_prompt()                                       # persona files, before the first turn
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "warm_failed", "error": str(e)})
        return
    try:
        _ensure_persona_db()
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "persona_db_failed", "error": str(e)})
    _log({"event": "warm", "ms": round((time.perf_counter() - t) * 1000)})
    _prime_qwen()


def _prime_qwen():
    """One throwaway chat so Qwen is in memory with the system prompt and
    tools already evaluated; the first real turn then reuses that prefix."""
    t = time.perf_counter()
    try:
        _ollama().chat(model=CFG["model"], think=False, tools=TOOLS,
                       messages=[{"role": "system", "content": system_prompt()},
                                 {"role": "user", "content": "Hello."}],
                       options={"temperature": VOICE_TEMPERATURE, "num_predict": 1})
        _log({"event": "qwen_primed", "ms": round((time.perf_counter() - t) * 1000)})
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "qwen_prime_failed", "error": str(e)})


_TTS_CACHE = {}
_TTS_CACHE_MAX = 64


def _tts_cached(text):
    """WAV for a short fixed phrase, synthesized once per process. Greeting,
    farewell, 'Yes.', 'I didn't catch that.' -- the things said every day."""
    key = (text, CFG["tts_voice"])
    wav = _TTS_CACHE.get(key)
    if wav is None:
        wav = synthesize([text])
        if len(wav) > 44 + 24000:                 # real audio, not the silent WAV a TTS outage yields
            if len(_TTS_CACHE) >= _TTS_CACHE_MAX:
                _TTS_CACHE.pop(next(iter(_TTS_CACHE)))
            _TTS_CACHE[key] = wav
    return wav


_OPUS_CACHE = {}


def wav_to_opus(wav):
    """WAV -> Ogg Opus, about a tenth the size. Over the Tailscale relay a WAV
    sentence took 40-110 s to reach the phone. None if soundfile is missing."""
    try:
        import numpy as np
        import soundfile as sf
    except ImportError:
        return None
    with wave.open(io.BytesIO(wav)) as w:
        rate, width, n = w.getframerate(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if width != 2 or not n:
        return None
    buf = io.BytesIO()
    sf.write(buf, np.frombuffer(raw, dtype=np.int16), rate, format="OGG", subtype="OPUS")
    return buf.getvalue()


def _opus_cached(text, wav):
    ogg = _OPUS_CACHE.get(text)
    if ogg is None:
        ogg = wav_to_opus(wav)
        if ogg and (text, CFG["tts_voice"]) in _TTS_CACHE:
            if len(_OPUS_CACHE) >= _TTS_CACHE_MAX:
                _OPUS_CACHE.pop(next(iter(_OPUS_CACHE)))
            _OPUS_CACHE[text] = ogg
    return ogg


def connect():
    return psycopg.connect(dbname=CFG["db"], row_factory=dict_row)


# ------------------------------------------------------------------ auth
def _authorized():
    # The box itself is trusted, token or not -- the same footing as every other
    # Hippocampus screen. The token is for the phone and the Mac over Tailscale.
    if request.remote_addr in ("127.0.0.1", "::1"):
        return True
    tok = CFG["token"]
    if not tok:
        return False                         # no token configured: loopback only
    given = request.headers.get("X-Albert-Token") or request.args.get("token") \
        or (request.form.get("token") if request.form else None)
    return given == tok


def _deny():
    return jsonify({"error": "unauthorized", "hint": "send X-Albert-Token"}), 401


# ------------------------------------------------------------------ log
_LOG_LOCK = threading.Lock()


def _log(rec):
    """One JSON line per event. Transcripts and tool args, never audio."""
    rec = dict(rec)
    rec.setdefault("ts", datetime.datetime.now().isoformat(timespec="seconds"))
    try:
        os.makedirs(os.path.dirname(CFG["log"]), exist_ok=True)
        with _LOG_LOCK, open(CFG["log"], "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ sessions
_SESSIONS = {}
_S_LOCK = threading.Lock()


MUSIC_KEEP_S = 24 * 3600     # a playing / paused player outlives the 5-minute idle forget


def _session(sid):
    """Idle sessions forget after session_ttl. A session whose music is playing or
    paused keeps only the player (2026-11-22: a 5-minute song used to end with the
    session, so the playlist's next song found nothing and the page said it was over)."""
    now = time.time()
    with _S_LOCK:
        for k, v in list(_SESSIONS.items()):
            if now - v["last"] <= CFG["session_ttl"] or v.get("_kept"):
                mk = (v.get("music") or {}).get("status") in ("playing", "paused")
                if v.get("_kept") and (now - v["last"] > MUSIC_KEEP_S or not mk):
                    del _SESSIONS[k]
                continue
            mu = v.get("music")
            if mu and mu.get("status") in ("playing", "paused") and now - v["last"] <= MUSIC_KEEP_S:
                _SESSIONS[k] = {"route": "albert", "messages": [], "pending": None, "last": v["last"],
                                "answered": 0.0, "music": mu, "_kept": True}
            else:
                del _SESSIONS[k]
        s = _SESSIONS.get(sid)
        if s is None:
            s = {"route": "albert", "messages": [], "pending": None, "last": now, "answered": 0.0}
            _SESSIONS[sid] = s
        s["last"] = now
        s.pop("_kept", None)
        return s


def _remember(s, role, content):
    s["messages"].append({"role": role, "content": content})
    s["messages"] = s["messages"][-CFG["history"]:]


# The session of the turn being processed, so tools can stash state
# (a set waiting for its routine, the last exercise named) without Qwen
# having to carry it.
_CTX = threading.local()


def _cur_session():
    return getattr(_CTX, "session", None) or {}


# ------------------------------------------------------------------ tools
def tool_create_note(title="", body="", note_date=None):
    """Save a note. On a title collision report it instead of failing; the
    brain asks replace / add / keep and then calls update_note."""
    title = (title or "").strip()
    body = (body or "").strip()
    if not title:
        return {"error": "title is required"}
    with connect() as conn, conn.cursor() as cur:
        hit = note_store.find_by_name(cur, title)       # its title or an alternate title
        if hit:
            return {"exists": True, "note_id": hit["note_id"], "title": hit["title"],
                    "body": "(private)" if ask_headless.PRIVATE_TITLE.search(hit["title"]) else hit["body"],
                    "new_body": body}
        nid = note_store.add_note(cur, title, body, note_date or None, model=headless().eng._model)
        conn.commit()
    if ask_headless.PRIVATE_TITLE.search(title):
        speech = f"Saved a private note titled {title}. I won't read it aloud."
    elif body:
        speech = f"Saved. {title}: {body.rstrip('.')}."
    else:
        speech = f"Saved a note titled {title}."
    return {"saved": True, "note_id": nid, "title": title, "body": body, "speech": [speech]}


def tool_update_note(note_id=None, body="", mode="replace", title=None):
    """replace | append the body of an existing note (found by id or title)."""
    body = (body or "").strip()
    with connect() as conn, conn.cursor() as cur:
        if note_id is None and title:
            r = note_store.find_by_name(cur, title)      # title or alternate title
            note_id = r["note_id"] if r else None
        if note_id is None:
            return {"error": "no such note"}
        n = note_store.get_note(cur, int(note_id))
        if not n:
            return {"error": "no such note"}
        old = (n["body"] or "").strip()
        if mode == "append" and old and old not in body:
            new_body = (old + "\n" + body).strip()
        else:
            new_body = body         # replace, or the model already merged old + new
        note_store.update_note(cur, n["note_id"], n["title"], new_body, n.get("note_date"),
                               model=headless().eng._model)
        conn.commit()
    verb = "Added to" if mode == "append" else "Replaced"
    if ask_headless.PRIVATE_TITLE.search(n["title"]):
        speech = f"{verb} the private note {n['title']}. I won't read it aloud."
    else:
        speech = f"{verb} {n['title']}. It now says: {new_body.rstrip('.')}."
    return {"updated": True, "note_id": n["note_id"], "title": n["title"], "body": new_body, "speech": [speech]}


def tool_search_notes(query=""):
    with connect() as conn:
        hits = note_store.search_notes(conn, query or "", k=3, min_sim=0.25,
                                       model=headless().eng._model)
    out = []
    for h in hits:
        private = bool(ask_headless.PRIVATE_TITLE.search(h["title"] or ""))
        out.append({"title": h["title"], "body": "(private)" if private else (h["body"] or ""),
                    "note_date": str(h["note_date"]) if h.get("note_date") else None,
                    "match": "fuzzy" if h.get("fuzzy") else "word" if h.get("word_match") else "meaning",
                    "private": private})
    return {"notes": out, "count": len(out)}


def tool_ask_albert(question=""):
    r = headless().albert(question or "")
    return {"kind": r["kind"], "verified": r["verified"], "display_text": r["display_text"],
            "speech": r["speech"]}


# ------------------------------------------------------------------ workout tools
def _unit_word(u, n=None):
    return ("kilos" if u == "kg" else "pounds")


def _say_set(exercise_name, row):
    w = workout_store.fmt_weight(row["weight"])
    parts = [f"{exercise_name}, set {row['set_no']}:"]
    if w is not None:
        parts.append(f"{w} {_unit_word(row['weight_unit'])}")
    if row.get("reps") is not None:
        parts.append(("" if w is None else ", ") + f"{row['reps']} reps")
    return " ".join(parts).replace(" ,", ",") + "."


def _routine_question(cur):
    names = [r["name"] for r in workout_store.list_routines(cur)]
    if not names:
        return None, "You have no routines yet. Add one on the Workouts screen first."
    if len(names) == 1:
        q = f"Which routine? You have one: {names[0]}."
    else:
        q = "Which routine: " + ", ".join(names[:-1]) + f", or {names[-1]}?"
    return names, q


def _log_set_now(cur, log, exercise, weight, reps, unit):
    entry_id = workout_store.find_or_create_entry(cur, log["log_id"], exercise["exercise_id"])
    row = workout_store.add_set(cur, entry_id, weight, reps, unit)
    return row


def tool_log_set(exercise=None, weight=None, reps=None, unit="lb"):
    """One set. No exercise named -> the last one used in this session.
    No workout today -> park the set and ask which routine."""
    s = _cur_session()
    today = datetime.date.today()
    with connect() as conn, conn.cursor() as cur:
        name = (exercise or "").strip() or s.get("last_exercise") or ""
        if not name:
            return {"error": "which exercise?", "speech": ["Which exercise is that set for?"]}
        x = workout_store.fuzzy_exercise(cur, name)
        if x is None:
            s["pending_set"] = {"exercise": name, "weight": weight, "reps": reps, "unit": unit}
            s["pending"] = "add_exercise"
            return {"unknown_exercise": name,
                    "speech": [f"I don't have an exercise called {name}. Say add exercise {name} to create it, or name another."]}
        s["last_exercise"] = x["name"]
        pid = patient_store.default_patient_id(cur)
        log = workout_store.find_log(cur, pid, today)
        if log is None:
            names, q = _routine_question(cur)
            if names is None:
                return {"error": "no routines", "speech": [q]}
            s["pending_set"] = {"exercise": x["name"], "weight": weight, "reps": reps, "unit": unit}
            s["pending"] = "routine"
            return {"needs_routine": True, "routines": names,
                    "speech": ["No workout started today. " + q]}
        row = _log_set_now(cur, log, x, weight, reps, unit)
        conn.commit()
    return {"logged": True, "exercise": x["name"], "set_no": row["set_no"], "weight": row["weight"],
            "reps": row["reps"], "unit": row["weight_unit"], "speech": [_say_set(x["name"], row)]}


def tool_start_workout(routine=""):
    """Create today's session for the named routine; log any parked set."""
    s = _cur_session()
    today = datetime.date.today()
    with connect() as conn, conn.cursor() as cur:
        pid = patient_store.default_patient_id(cur)
        existing = workout_store.find_log(cur, pid, today)
        if existing:
            return {"already": True, "routine": existing["routine_name"],
                    "speech": [f"Today's workout is already {existing['routine_name']}."]}
        r = workout_store.fuzzy_routine(cur, routine)
        if r is None:
            names, q = _routine_question(cur)
            return {"unknown_routine": routine, "routines": names or [],
                    "speech": [f"I don't have a routine called {routine}. " + q]}
        log_id = workout_store.start_log(cur, pid, r["routine_id"], today)
        speech = [f"Started {r['name']}."]
        parked = s.pop("pending_set", None)
        if parked and parked.get("exercise"):
            x = workout_store.fuzzy_exercise(cur, parked["exercise"])
            if x:
                row = _log_set_now(cur, {"log_id": log_id}, x, parked["weight"], parked["reps"], parked.get("unit") or "lb")
                s["last_exercise"] = x["name"]
                speech.append(_say_set(x["name"], row))
        conn.commit()
    s["pending"] = None
    return {"started": True, "routine": r["name"], "log_id": log_id, "speech": speech}


def tool_add_exercise(name=""):
    """Create an exercise on the masterlist; log any parked set for it."""
    s = _cur_session()
    name = (name or "").strip()
    if not name:
        return {"error": "name is required"}
    with connect() as conn, conn.cursor() as cur:
        x = workout_store.fuzzy_exercise(cur, name, min_sim=0.7)
        if x is None:
            xid = workout_store.add_exercise(cur, name.title() if name.islower() else name, None, None, None, None)
            x = {"exercise_id": xid, "name": workout_store.get_exercise(cur, xid)["name"]}
            speech = [f"Added exercise {x['name']}."]
        else:
            speech = [f"{x['name']} already exists."]
        s["last_exercise"] = x["name"]
        parked = s.pop("pending_set", None)
        conn.commit()
    s["pending"] = None
    out = {"exercise": x["name"], "exercise_id": x["exercise_id"], "speech": speech}
    if parked:
        r = tool_log_set(x["name"], parked["weight"], parked["reps"], parked.get("unit") or "lb")
        out["speech"] = speech + r.get("speech", [])
        out.update({k: v for k, v in r.items() if k != "speech"})
    return out


def tool_undo_last_set():
    with connect() as conn, conn.cursor() as cur:
        pid = patient_store.default_patient_id(cur)
        log = workout_store.find_log(cur, pid, datetime.date.today())
        if log is None:
            return {"nothing": True, "speech": ["There's no workout today to undo."]}
        row = workout_store.delete_last_set(cur, log["log_id"])
        conn.commit()
    if row is None:
        return {"nothing": True, "speech": ["No sets logged today yet."]}
    return {"removed": True, "exercise": row["exercise_name"], "set_no": row["set_no"],
            "speech": ["Removed " + _say_set(row["exercise_name"], row).rstrip(".") + "."]}


def tool_workout_today():
    with connect() as conn, conn.cursor() as cur:
        pid = patient_store.default_patient_id(cur)
        log = workout_store.find_log(cur, pid, datetime.date.today())
        if log is None:
            return {"nothing": True, "speech": ["No workout logged today."]}
        summary = workout_store.log_summary(cur, log["log_id"])
    lines = [f"Today is {log['routine_name']}."]
    total = 0
    for e in summary:
        if not e["sets"]:
            continue
        total += len(e["sets"])
        parts = []
        for st in e["sets"]:
            w = workout_store.fmt_weight(st["weight"])
            parts.append((f"{w} {_unit_word(st['weight_unit'])}" if w else "") +
                         (f" for {st['reps']}" if st["reps"] is not None else ""))
        n = len(e["sets"])
        lines.append(f"{e['exercise_name']}: {n} set{'' if n == 1 else 's'}, " + ", then ".join(p.strip() for p in parts) + ".")
    if total == 0:
        lines.append("No sets logged yet.")
    return {"routine": log["routine_name"], "sets": total, "speech": lines,
            "display_text": "\n".join(lines)}


TOOLS = [
    {"type": "function", "function": {
        "name": "log_set",
        "description": "Log one set of an exercise in today's workout ('save exercise bench press, 100 pounds, "
                       "5 reps', 'new set, 120 pounds, 8 reps'). Omit exercise for 'new set' / 'another set' -- "
                       "the last exercise is used. If it reports needs_routine, ASK the user which routine, "
                       "then call start_workout with their answer.",
        "parameters": {"type": "object", "properties": {
            "exercise": {"type": "string", "description": "Exercise name as spoken; omit to reuse the last one"},
            "weight": {"type": "number", "description": "Weight lifted; omit for bodyweight"},
            "reps": {"type": "integer"},
            "unit": {"type": "string", "enum": ["lb", "kg"], "description": "default lb"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "start_workout",
        "description": "Start today's workout session for a routine ('start workout Routine 1', or the answer to "
                       "'which routine?'). Logs any set that was waiting.",
        "parameters": {"type": "object", "properties": {"routine": {"type": "string"}}, "required": ["routine"]}}},
    {"type": "function", "function": {
        "name": "add_exercise",
        "description": "Add a new exercise to the masterlist ('add exercise bench press'). Logs any set that was waiting for it.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "undo_last_set",
        "description": "Remove the most recently logged set today ('undo that', 'undo last set', 'scratch that set').",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "workout_today",
        "description": "Summarize today's workout so far ('what did I do today', 'how many sets').",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "create_note",
        "description": "Save a new note the user dictates ('make a note', 'take a note', "
                       "'remember that', 'note that'). If the title already exists the result "
                       "says exists=true; then ASK the user whether to replace, add to, or keep it.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "Short title, e.g. \"Robby's phone number\""},
            "body": {"type": "string", "description": "The content exactly as dictated"},
            "note_date": {"type": "string", "description": "YYYY-MM-DD the note is about, if the user gave a date; else omit"}},
            "required": ["title", "body"]}}},
    {"type": "function", "function": {
        "name": "update_note",
        "description": "Change an existing note after the user chose to replace or add to it.",
        "parameters": {"type": "object", "properties": {
            "note_id": {"type": "integer"},
            "title": {"type": "string", "description": "Title, when note_id is unknown"},
            "body": {"type": "string", "description": "New text (replace) or text to add (append)"},
            "mode": {"type": "string", "enum": ["replace", "append"]}},
            "required": ["body", "mode"]}}},
    {"type": "function", "function": {
        "name": "search_notes",
        "description": "Check whether a note about something exists ('do I have a note about X').",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "ask_albert",
        "description": "Answer any question about the user's own information: notes, phone numbers, "
                       "names, appointments, lab results, drugs, anything personal. Read its speech back verbatim.",
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string", "description": "The question, self-contained"}},
            "required": ["question"]}}},
]
DISPATCH = {"create_note": tool_create_note, "update_note": tool_update_note,
            "search_notes": tool_search_notes, "ask_albert": tool_ask_albert,
            "log_set": tool_log_set, "start_workout": tool_start_workout,
            "add_exercise": tool_add_exercise, "undo_last_set": tool_undo_last_set,
            "workout_today": tool_workout_today}

# personality_spec.md §4.1. Static: timestamps and recent lines go in the user
# message, never here, or Ollama re-processes the whole prompt every turn.
# The tool is ask_albert (voice_spec.md); the spec's "ask_hippocampus" is that call.
RULES = """Rules:
- Everything you write is spoken aloud. Plain sentences only: no markdown, lists, symbols, or emoji.
- Small talk: one short sentence. Data answers: as short as the data allows.
- Data is exact. Numbers, dates, names, note titles, and note bodies are repeated exactly
  as the tool returned them. Personality goes around data, never inside it.
- After create_note, confirm by reading back the title and body. Vary the lead-in.
- For questions about saved notes, call search_notes and answer "<title> is <body>",
  optionally with a brief lead-in. If none match, say you have no note about it.
- For lab results, health, finance, or other personal records, call ask_albert
  and read its answer back without changing any numbers or dates.
- Never state a number, date, or value that did not come from a tool result.
  The one exception: the local time, day, and date given at the start of the user's message.
- Do not offer to push queries to Slack. The system asks that question itself.
- Never read back a note marked private.
- If create_note reports the title exists, ask whether to replace it, add to it, or keep it,
  and wait for the answer before calling update_note.
- If the user just says yes, replace, add, append, or keep, they are answering your question
  about an existing note: call update_note (replace or append) or say the note was kept.
- Workouts: "save exercise X, W pounds, R reps" / "log set" -> log_set. "new set, W pounds, R reps"
  -> log_set without exercise. "undo that" -> undo_last_set. If log_set says needs_routine, the user's
  next words name the routine: call start_workout with them. If it says unknown_exercise and the user
  says "add it" or "add exercise X", call add_exercise. Weights are pounds unless they say kilos.
- Money Machine: "go to money machine" / "money machine" / "money screen" -> open_screen
  with screen money_machine. A spoken call -> draft_call. Read its speech back verbatim,
  including the direction. Call confirm_call only when the user said "confirm". "cancel" -> cancel_call.
  Never lock a call in the same turn that drafted it."""

_SYSTEM_LOCK = threading.Lock()
_SYSTEM = {"text": None, "stamp": None}


def _persona_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _persona_stamp():
    stamps = []
    for path in (_PERSONA_CORE, _PERSONA_LEARNED):
        try:
            stamps.append(os.stat(path).st_mtime_ns)
        except OSError:
            stamps.append(0)
    return tuple(stamps)


def system_prompt(force=False):
    """albert_core.md + albert_learned.md + RULES. Rebuilt only when a persona
    file changes or /api/voice/reload_persona is called."""
    stamp = _persona_stamp()
    with _SYSTEM_LOCK:
        if not force and _SYSTEM["text"] is not None and _SYSTEM["stamp"] == stamp:
            return _SYSTEM["text"]
        core = albert_settings.persona_text(_persona_text(_PERSONA_CORE))
        learned = _persona_text(_PERSONA_LEARNED)
        text = f"{core}\n\n{learned}\n\n{RULES}".strip() + "\n"
        _SYSTEM["text"] = text
        _SYSTEM["stamp"] = stamp
        return text


def reload_persona():
    return system_prompt(force=True)

# Note-writing commands go through Qwen; everything else is a question for
# headless Ask (deterministic, ~50 ms). Code decides *when*.
_NOTE_CMD = re.compile(
    r"^\s*(?:please\s+)?(?:(?:make|take|create|add|save|write|start|jot)\s+(?:down\s+)?(?:a\s+|me\s+a\s+|new\s+|quick\s+)?note|"
    r"new\s+note|note\s*:|remember\b|note\s+that|jot\s+(?:this\s+)?down|write\s+(?:this\s+)?down|"
    r"(?:update|change|edit|append\s+to|add\s+to|replace)\s+(?:the\s+|my\s+)?note|"
    r"do\s+i\s+have\s+a\s+note|is\s+there\s+a\s+note|"
    # workouts
    r"(?:save|log|record)\s+(?:an?\s+|the\s+|this\s+)?(?:exercise|set|lift)|(?:new|next|another|same|second|third|last)\s+set|"
    r"set\s+(?:two|three|four|five|\d)\b|start(?:ing)?\s+(?:a\s+|my\s+|the\s+|today'?s\s+)?workout|"
    r"undo\s+(?:that|the\s+last|my\s+last|last)|scratch\s+that|add\s+(?:an?\s+)?(?:new\s+)?exercise|"
    r"what\s+did\s+i\s+(?:do|lift)\s+today|today'?s\s+workout|how\s+many\s+sets)\b", re.I)
_PENDING_ANSWER = re.compile(r"^\s*(yes|no|replace|add|append|keep|both|cancel|never\s*mind)\b", re.I)
_YES = re.compile(r"^\s*(?:yes|yeah|yep|sure|ok|okay|add\s+it|do\s+it|please|go\s+ahead|create\s+it)\b", re.I)
_CANCEL = re.compile(r"^\s*(?:no|nope|cancel|never\s*mind|forget\s+it|stop|skip\s+it)\b", re.I)
_WORKOUT_CMD = re.compile(r"\b(?:set|exercise|workout|lift|reps?)\b", re.I)
# "add a drug", "add a new medication", or "add X to the masterlist".
# Not "add a note about my drug schedule": the drug word must follow the verb.
_ADD_DRUG = re.compile(
    r"^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?(?:add|create|enter)\s+"
    r"(?:(?:a|an|another|new|one\s+more)\s+)*(?:drug|medication|medicine)s?\b"
    r"(?:\s+(?:to|on|into)\s+(?:the\s+|my\s+)?(?:drug\s+)?master\s*list)?[.!]?\s*$"
    r"|\b(?:add|put|enter)\s+.+?\s+(?:to|on|into)\s+(?:the\s+|my\s+)?(?:drug\s+)?master\s*list\b",
    re.I)
_DRUG_CANCEL = re.compile(r"^\s*(?:cancel|never\s*mind|forget\s+it|stop adding)\b", re.I)
_DRUG_SKIP = re.compile(r"^\s*(?:skip|none|nothing|blank|no|nope|leave it blank|no comments?)\b", re.I)
_DRUG_STEPS = (
    ("classification", "What classification? Prescription, non-prescription, steroid, peptide, or vitamin or mineral. Say skip to leave it blank."),
    ("recommended_dosages", "What are the recommended dosages? Say skip to leave it blank."),
    ("description", "Give a short description. Say skip to leave it blank."),
    ("comments", "Any comments? Say skip to leave it blank."),
)
_CLASS_ALIASES = (
    ("Non-Prescription", re.compile(r"non[-\s]?prescription|over the counter|\botc\b", re.I)),
    ("Vitamin/Mineral", re.compile(r"vitamin|mineral", re.I)),
    ("Prescription", re.compile(r"prescription|\brx\b", re.I)),
    ("Steroid", re.compile(r"steroid", re.I)),
    ("Peptide", re.compile(r"peptide", re.I)),
)


def _drug_name_in(question):
    """A name already spoken in 'add metformin to the masterlist'. Empty when
    they only said 'add a drug'."""
    m = re.search(
        r"\b(?:add|create|put|enter)\s+(?:a\s+|an\s+)?(?:new\s+)?(?:drug\s+|medication\s+|medicine\s+)?"
        r"(?P<name>.+?)\s+(?:to|on|into)\s+(?:the\s+|my\s+)?(?:drug\s+)?master\s*list\b",
        question, re.I)
    if not m:
        return ""
    name = re.sub(r"^(?:a|an|the|new)\s+", "", m.group("name").strip(" .,"), flags=re.I).strip()
    if not name or re.fullmatch(r"(?:drug|medication|medicine)s?", name, re.I):
        return ""
    return name


# "Update a note": name -> close matches -> which one -> add only, to the end.
_UPDATE_NOTE = re.compile(
    r"^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
    r"(?:update|add\s+to|append\s+to|edit)\s+(?:a|the|my)?\s*note(?:\s+(?:called|named|titled)?\s*(?P<name>.+?))?[.!?]?\s*$",
    re.I)
_NOTE_CANCEL = re.compile(r"^\s*(?:cancel|never\s*mind|forget\s+it|stop)\b", re.I)
_ORDINALS = {"first": 1, "one": 1, "1": 1, "second": 2, "two": 2, "2": 2, "third": 3, "three": 3, "3": 3,
             "fourth": 4, "four": 4, "4": 4, "fifth": 5, "five": 5, "5": 5}


def _note_candidates(name):
    """Notes whose title or an alternate title (notes.aliases) is close to
    what was said, best first (up to 5). Each row carries `names` (title +
    aliases) so the pick can match on any of them."""
    q = (name or "").strip(" .,!?")
    if not q:
        return []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT note_id, title, aliases, max(sim) AS sim, bool_or(exact) AS exact
                 FROM (SELECT n.note_id, n.title, n.aliases, nm,
                              lower(nm) = lower(%s) AS exact,
                              greatest(similarity(lower(nm), lower(%s)),
                                       word_similarity(lower(%s), lower(nm))) AS sim
                         FROM notes n
                         CROSS JOIN LATERAL unnest(array_prepend(n.title, n.aliases)) AS nm
                        WHERE nm ILIKE '%%' || %s || '%%'
                           OR similarity(lower(nm), lower(%s)) > 0.2
                           OR word_similarity(lower(%s), lower(nm)) > 0.45) m
                GROUP BY note_id, title, aliases
                ORDER BY exact DESC, sim DESC, lower(title)
                LIMIT 5""", (q, q, q, q, q, q))
        rows = [dict(r) for r in cur.fetchall()]
    if not rows:
        with connect() as conn:                     # nothing by title: try note words
            rows = note_store.search_notes(conn, q, k=5, min_sim=0.35, model=headless().eng._model)
    return [{"note_id": h["note_id"], "title": h["title"], "sim": h.get("sim", 0),
             "names": note_store.note_names(h)} for h in rows]


def _cand_score(c, spoken):
    """How well `spoken` names candidate `c`: its best title or alias."""
    return max(_spoken_title_score(nm, spoken) for nm in (c.get("names") or [c["title"]]))


def _start_note_update(s, name=None):
    s["note_draft"] = {}
    if name and name.strip():
        return _note_update_answer(s, name, step="name")
    s["pending"] = "note_name"
    return {"needs_note": True, "speech": ["Name of note?"]}


def _auto_pick(cands, spoken, decisive):
    """The note named without ambiguity: its title word for word, or -- when
    the name was spoken as part of the command rather than in answer to "Name
    of note?" -- one clear match. Otherwise the caller asks which note."""
    for c in cands:
        if any(_norm_title(nm) == _norm_title(spoken) for nm in (c.get("names") or [c["title"]])):
            return c
    if decisive and cands:
        top = _cand_score(cands[0], spoken)
        if top >= 0.75 or (len(cands) == 1 and top >= 0.6):
            return cands[0]
    return None


def _note_picked(s, draft, pick):
    """A note is chosen: add what was already dictated, or ask for it."""
    draft["note_id"], draft["title"] = pick["note_id"], pick["title"]
    if draft.get("alias"):                          # "add an alternate title" (2026-11-25)
        waiting = (draft.pop("pending_alias", "") or "").strip()
        if waiting:
            return _save_alias(s, draft, waiting)
        s["pending"] = "note_alias"
        return {"needs_note": True, "speech": [f"{pick['title']}. Alternate title?"]}
    s["pending"] = "note_add"
    waiting = (draft.pop("pending_add", "") or "").strip()
    if waiting:
        return _note_update_answer(s, waiting, step="note_add")
    return {"needs_note": True, "speech": [f"{pick['title']}. Add only. What to add?"]}


def _note_update_answer(s, answer, step=None):
    """One step of the update-a-note exchange. Returns a tool-style result."""
    step = step or s.get("pending")
    draft = s.setdefault("note_draft", {})
    text = (answer or "").strip()
    if step == "note_name" or step == "name":
        # "confirm": "add milk to my grocery list" named no title closely, so
        # the first round asks even when one note is near. A name given after
        # that is an answer, and is taken.
        confirm = draft.pop("confirm", False)
        cands = _note_candidates(text)
        if not cands:
            s["pending"] = "note_name"
            return {"needs_note": True, "speech": [f"No note close to {text.strip(' .')}. Name of note?"]}
        draft["cands"] = [{"note_id": c["note_id"], "title": c["title"],
                           "names": c.get("names") or [c["title"]]} for c in cands]
        s["pending"] = "note_pick"
        decisive = bool(draft.get("pending_add") or draft.get("named")) and not confirm
        pick = _auto_pick(draft["cands"], text, decisive)
        if pick:
            return _note_picked(s, draft, pick)
        titles = [c["title"] for c in draft["cands"]]
        if len(titles) == 1:
            listing = f"One close match: {titles[0]}."
        else:
            listing = "Close matches: " + "; ".join(titles) + "."
        return {"needs_note": True, "speech": [listing, "Which note?"]}
    if step == "note_pick":
        cands = draft.get("cands") or []
        pick = None
        low = text.lower().strip(" .!?")
        if len(cands) == 1 and re.match(r"^(?:yes|yeah|yep|that one|that's it|correct|ok|okay)\b", low):
            pick = cands[0]
        if pick is None:
            m = re.search(r"\b(first|second|third|fourth|fifth|one|two|three|four|five|[1-5])\b", low)
            if m and len(low.split()) <= 4:
                i = _ORDINALS[m.group(1)] - 1
                if 0 <= i < len(cands):
                    pick = cands[i]
        if pick is None:
            import difflib
            best, score = None, 0.0
            for c in cands:
                for t in (nm.lower() for nm in (c.get("names") or [c["title"]])):
                    r = 1.0 if t == low else difflib.SequenceMatcher(None, t, low).ratio()
                    if low and (low in t or t in low):
                        r = max(r, 0.85)
                    if r > score:
                        best, score = c, r
            if best and score >= 0.6:
                pick = best
        if pick is None:
            titles = "; ".join(c["title"] for c in cands)
            return {"needs_note": True, "speech": [f"Which note? {titles}."]}
        return _note_picked(s, draft, pick)
    if step == "note_add":
        m = _END_NOTE.search(text)
        if m:
            text = text[:m.start()].strip(" ,.;:")
        if not text:
            if m:                                   # "end note" and nothing else: leave it alone
                s["pending"] = None
                s.pop("note_draft", None)
                return {"speech": [f"Nothing added to {draft.get('title') or 'the note'}."]}
            return {"needs_note": True, "speech": ["What to add?"]}
        with connect() as conn, conn.cursor() as cur:
            n = note_store.get_note(cur, int(draft["note_id"]))
            if not n:
                s["pending"] = None
                s.pop("note_draft", None)
                return {"speech": ["That note is gone. Nothing added."]}
            old = (n["body"] or "").rstrip()
            new_body = (old + "\n" + text).strip() if old else text
            note_store.update_note(cur, n["note_id"], n["title"], new_body, n.get("note_date"),
                                   model=headless().eng._model)
            conn.commit()
        s["pending"] = None
        s.pop("note_draft", None)
        said = text.rstrip(" .!?")
        if ask_headless.PRIVATE_TITLE.search(n["title"]) or len(said) > 60:
            speech = f"Added to {n['title']}."
        else:
            speech = f"Added {said} to {n['title']}."
        return {"updated": True, "note_id": n["note_id"], "title": n["title"], "body": new_body,
                "note_date": str(n["note_date"]) if n.get("note_date") else None,
                "speech": [speech]}
    s["pending"] = None
    return {"speech": ["Okay."]}


# ------------------------------------------------------------------ dictated notes
# "Take a note" opens a draft and Albert takes it the way a person would: the
# TITLE first ("title / heading / subject ..."), then -- after you pause -- the
# BODY, until "end note" or the next pause. A pause IS the delimiter: it ends
# the spoken segment, so each segment is one field. While a draft is open the
# clients shorten their end-of-speech silence to NOTE_SILENCE_MS (1.5 s) so
# those pauses are short enough to dictate through.
NOTE_SILENCE_MS = int(os.environ.get("ALBERT_NOTE_SILENCE_MS", "1500"))

_TAKE_NOTE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
    # "add ... note" only reaches this after _ADD_TO_NOTE has had its look.
    r"(?:(?:take|make|create|start|begin|write|jot|add)\s+(?:down\s+)?(?:me\s+)?"
    r"(?:a\s+|an\s+|the\s+)?(?:new\s+|quick\s+)?notes?|new\s+notes?)\b"
    # "take notes ON the roof repair" -- the preposition belongs to the command,
    # not to the title.
    r"(?:\s+(?:on|about|regarding|called|named|titled|entitled|that\s+says|saying))?"
    r"\s*(?:[:;,.\-]+\s*)?(?P<rest>.*)$", re.I)
# The word that introduces the title. Optional -- in the title step whatever
# you say IS the title -- but it is what the user is told to say. A preposition
# after it means it was never a marker ("Name of the dentist" is a title).
_TITLE_WORD = re.compile(
    r"^\s*(?:the\s+|its\s+|it'?s\s+)?(?:title[ds]?|heading|headline|subject|names?|named|called)"
    r"(?:\s+(?:is|of\s+it\s+is|for\s+it\s+is))?"
    r"(?:\s*[:;,.\-]+\s*|\s+(?!of\b|for\b|on\b|in\b|at\b|to\b|about\b))", re.I)
# The word that starts the body inside one breath ("title X, body Y"). "body"
# and "contents" are ordinary words ("my body fat"), so they are only the
# marker when something sets them off: the comma before them mid-utterance, or
# a colon or "is" after them at the start of a segment.
_BODY_WORD = re.compile(
    r"^\s*[,;.]?\s*(?:and\s+)?(?:the\s+)?(?:"
    r"(?:body|contents?)(?:\s+is\b|\s*[:;,.\-]+)"
    r"|(?:note\s+says|it\s+says)(?:\s*[:;,.\-]+)?"
    r")\s*", re.I)
# "with the body" / "with body" said in one breath ("Create a note titled X
# with the body Y", 2026-12-19) is the same marker.
_BODY_WORD_IN = re.compile(
    r"(?:[,;.]\s*(?:and\s+)?|\s+(?:and|with)\s+)(?:the\s+)?"
    r"(?:body|contents?|note\s+says|it\s+says)(?:\s+is\b)?\s*(?:[:;,.\-]+\s*|\s+)", re.I)
_END_NOTE = re.compile(
    r"[,;.]?\s*\b(?:end\s+(?:of\s+)?(?:the\s+|this\s+)?note|note\s+end|"
    r"stop\s+(?:the\s+)?note|close\s+(?:the\s+)?note)\b[.!]?\s*$", re.I)
# "Add to note: <name>, <what to add>" -- the one-breath append.
_ADD_TO_NOTE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
    r"(?:add|append)\s+(?:this\s+|that\s+|it\s+)?(?:to|onto)\s+(?:the\s+|my\s+|a\s+|an\s+)?notes?\b"
    r"(?:\s+(?:called|named|titled|for))?\s*(?:[:;,.\-]+\s*|\s+)?(?P<rest>.*)$", re.I)
# Dropping a draft takes the whole utterance: a body may well begin "Stop by
# the cleaners", and that is dictation, not a command.
_NOTE_DROP = re.compile(
    r"^\s*(?:cancel|never\s*mind|nevermind|forget\s+it|stop|scrap\s+(?:it|that))"
    r"(?:\s+(?:the|that|this)?\s*note)?[.!]?\s*$", re.I)
_NOTE_REPLACE = re.compile(r"^\s*(?:replace|overwrite|start\s+over|new\s+one)\b", re.I)
_NOTE_APPEND = re.compile(r"^\s*(?:add|append|both|yes|yeah|yep|add\s+to\s+it)\b", re.I)
_NOTE_KEEP = re.compile(r"^\s*(?:keep|leave|no|nope|cancel|never\s*mind|forget\s+it)\b", re.I)


def _norm_title(text):
    """A title reduced to its words, so 'Weekly ToDo List' and what Whisper
    heard ('weekly to do list.') compare on equal terms."""
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _title_score(title, spoken):
    """How well a spoken phrase names this note. 1.0 is word for word. The
    containment bonus is scaled by how much of the title the phrase covers, so
    'weekly' does not beat 'weekly to do list' on "Weekly ToDo List"."""
    import difflib
    a, b = _norm_title(title), _norm_title(spoken)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    if b in a:
        r = max(r, 0.6 + 0.4 * len(b) / len(a))
    elif a in b:
        r = max(r, 0.6 + 0.4 * len(a) / len(b))
    return r


def _all_titles():
    """(note_id, name) for every note title AND alternate title, so "add milk
    to <alias>" names the note as well as its title does."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT note_id, title, aliases FROM notes")
        return [(r["note_id"], nm) for r in cur.fetchall() for nm in note_store.note_names(r) if nm]


def _split_note_target(rest):
    """"Weekly to do list, pick up at cleaners" -> ("Weekly to do list",
    "pick up at cleaners"): the leading words that best name a note, then what
    to add to it. Nothing is named well enough -> the whole thing is the name
    and the caller asks which note."""
    text = (rest or "").strip(" .,;:!?")
    if not text:
        return "", ""
    try:
        titles = _all_titles()
    except Exception:                                    # noqa: BLE001 -- db down; ask instead
        return text, ""
    if not titles:
        return text, ""
    words = text.split()
    best = (max(_title_score(t, text) for _, t in titles), text, "")
    for i in range(1, len(words)):
        name = " ".join(words[:i]).strip(" .,;:")
        if not name:
            continue
        score = max(_title_score(t, name) for _, t in titles)
        if score > best[0] + 1e-9:
            best = (score, name, " ".join(words[i:]).strip(" .,;:"))
    if best[2] and best[0] >= 0.6:
        return best[1], best[2]
    return text, ""


def _start_new_note(s, rest):
    """"Take a note": open a draft and take whatever came in the same breath."""
    s["note_new"] = {"title": "", "body": ""}
    s["pending"] = "note_title"
    return _note_dictation(s, rest)


def _note_dictation(s, text):
    """One dictated segment. Everything is the title until the segment ends;
    everything after that is the body; "end note" -- or the pause that ended
    the body's segment -- saves it."""
    draft = s.setdefault("note_new", {"title": "", "body": ""})
    text = (text or "").strip()
    m = _END_NOTE.search(text)
    closing = bool(m)
    if m:
        text = text[:m.start()].strip(" ,.;:")
    if _NOTE_DROP.match(text):
        s["pending"] = None
        s.pop("note_new", None)
        return {"cancelled": True, "kind": "note_cancelled", "speech": ["Okay, no note."]}
    title_part = body_part = ""
    if not draft["title"]:
        head = _TITLE_WORD.sub("", text, count=1)
        mb = _BODY_WORD_IN.search(head)
        # A marker with nothing after it ("stretches with the body") is part of
        # the title, not the start of an empty body.
        if mb and not head[mb.end():].strip(" ,.;:"):
            mb = None
        if mb:
            title_part, body_part = head[:mb.start()], head[mb.end():]
        else:
            # No "body" word: a sentence break is the written form of the pause
            # that separates title from body ("Title, groceries. Eggs and milk").
            parts = speech_normalize.split_sentences(head)
            title_part = parts[0] if parts else head
            body_part = " ".join(parts[1:])
    else:
        mb = _BODY_WORD.match(text)
        body_part = text[mb.end():] if mb else text
    # A title loses its trailing stop ("Title, groceries." -> Groceries); a body
    # keeps its punctuation, which is part of what was dictated.
    title_part, body_part = title_part.strip(" ,.;:"), body_part.strip(" ,;:")
    if title_part:
        draft["title"] = title_part
    if body_part:
        draft["body"] = (draft["body"] + "\n" + body_part).strip() if draft["body"] else body_part
    if not draft["title"]:
        if closing:
            # "End note" before a title -- said, or sent by a client whose
            # session is ending. There is nothing to save, and nothing may be
            # left open: _save_dictated_note clears the draft and says so.
            return _save_dictated_note(s)
        s["pending"] = "note_title"
        return {"note_draft": True, "speech": ["Title?"]}
    if not (closing or draft["body"]):
        s["pending"] = "note_body"
        return {"note_draft": True, "speech": [f"{draft['title']}. Go ahead."]}
    return _save_dictated_note(s)


def _save_dictated_note(s):
    """The draft is complete: save it, or ask what to do about a title that is
    already on file (titles are unique -- never raise UniqueViolation at him)."""
    draft = s.get("note_new") or {}
    title, body = draft.get("title", ""), draft.get("body", "")
    s["pending"] = None
    s.pop("note_new", None)
    if not title:
        return {"cancelled": True, "kind": "note_cancelled",
                "speech": ["I didn't get a title, so I saved nothing."]}
    out = tool_create_note(title=title, body=body)
    if out.get("exists"):
        s["note_new"] = {"title": out["title"], "body": body, "note_id": out["note_id"]}
        s["pending"] = "note_collide"
        return {"note_draft": True, "note_id": out["note_id"], "title": out["title"],
                "speech": [f"You already have a note titled {out['title']}.",
                           "Replace it, add to it, or keep the old one?"]}
    return out


def _note_collision_answer(s, answer):
    """replace / add / keep, for a dictated note whose title already exists."""
    draft = s.get("note_new") or {}
    s["pending"] = None
    s.pop("note_new", None)
    if _NOTE_REPLACE.match(answer or ""):
        return tool_update_note(note_id=draft.get("note_id"), body=draft.get("body", ""), mode="replace")
    if _NOTE_APPEND.match(answer or "") or _END_NOTE.search(answer or ""):
        # "End note" -- said, or sent by a client whose session is ending.
        # Adding keeps both, so it is the answer that throws nothing away.
        return tool_update_note(note_id=draft.get("note_id"), body=draft.get("body", ""), mode="append")
    if _NOTE_KEEP.match(answer or "") or draft.get("asked"):
        # Asked twice and still not one of the three: keep the old note and let
        # the session go on. Nothing traps the next question in this state.
        return {"kept": True, "kind": "note_kept", "note_id": draft.get("note_id"),
                "title": draft.get("title"),
                "speech": [f"Kept the old {draft.get('title')}. Nothing changed."]}
    draft["asked"] = True
    s["note_new"] = draft
    s["pending"] = "note_collide"
    return {"note_draft": True, "speech": ["Replace it, add to it, or keep the old one?"]}


def _start_note_append(s, rest):
    """"Add to note <name>[, <what to add>]". The name is resolved here; a
    name that matches several notes falls into the which-note exchange."""
    rest = (rest or "").strip()
    m = _END_NOTE.search(rest)
    if m:
        rest = rest[:m.start()].strip(" ,.;:")
    if not rest:
        return _start_note_update(s, None)                # "Add to note" alone: "Name of note?"
    name, content = _split_note_target(rest)
    s["note_draft"] = {"named": True, "pending_add": content}
    return _note_update_answer(s, name, step="name")


# "Add toilet tissue to my weekly to-do list", "Put eggs on the grocery list":
# the item first, then the note. Looked at after "Add to note" and "Take a
# note" have had theirs, and never for the drug masterlist.
_ADD_ITEM = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
    r"(?:add|put|append)\s+(?P<rest>.+?)[\s.!?]*$", re.I)
_ITEM_TO = re.compile(r"\s(?:to|onto|on|into)\s", re.I)
# A target that calls itself a note or a list is one even when no title is
# close: he asks which note rather than hand it to Qwen.
_NOTE_WORDS = re.compile(r"\b(?:notes?|lists?|checklists?|to-?dos?|to\s+dos?)\b", re.I)
ITEM_SURE = 0.8                     # a title this close is taken without asking


def _spoken_title_score(title, spoken):
    """_title_score, and again with the spaces taken out: Whisper writes
    'to do' and 'to-do' where the title says 'ToDo'."""
    def squash(x):
        return _norm_title(x).replace(" ", "")
    return max(_title_score(title, spoken), _title_score(squash(title), squash(spoken)))


def _as_line(item):
    """'toilet tissue' -> 'Toilet tissue', the way the lines of a list start.
    'iPhone charger' stays as it was said."""
    if item[:1].islower() and not item[1:2].isupper():
        return item[:1].upper() + item[1:]
    return item


def _add_item_target(text):
    """"Add toilet tissue to my weekly to-do list" -> ("Toilet tissue",
    "weekly to-do list", ask). Of several "to"s, the one whose far side best
    names a note is the split: "add talk to Bob to my to-do list" adds "Talk to
    Bob", and "add milk to things to buy" goes to "Things to buy". `ask`: no
    title is close enough to take without asking. None when the target neither
    names a note nor sounds like one ("add bench press to my workout")."""
    m = _ADD_ITEM.match(text or "")
    if not m or _ADD_DRUG.search(text):
        return None
    rest = m.group("rest")
    splits = []
    for sep in _ITEM_TO.finditer(rest):
        item = rest[:sep.start()].strip(" ,;:\"'")
        target = re.sub(r"^(?:the|my|our)\s+", "", rest[sep.end():].strip(" ,;:\"'"), flags=re.I)
        if item and target:
            splits.append((item, target))
    if not splits:
        return None
    try:
        titles = [t for _, t in _all_titles()]
    except Exception:                                    # noqa: BLE001 -- db down; not a note command then
        return None
    best = None
    for item, target in splits:                          # a tie goes to the later "to"
        score = max((_spoken_title_score(t, target) for t in titles), default=0.0)
        if best is None or score >= best[0]:
            best = (score, item, target)
    score, item, target = best
    if score < ITEM_SURE and not _NOTE_WORDS.search(target):
        return None
    return _as_line(item), target, score < ITEM_SURE


# "Add an alternate title US Market Hours to Market Hours": a note's extra
# title (notes.aliases), said in one breath or asked for ("Add an alternate
# title to my market note" -> "Market Hours. Alternate title?"). Whisper's alternate/alternative.
_ADD_ALIAS = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
    r"(?:add|give|set|make|create|put|save)\s+(?:it\s+|the\s+note\s+)?(?:an?\s+|another\s+|the\s+|one\s+more\s+)?"
    r"(?:(?:alternate|alternative|alternat|alternet|additional)\s+(?:title|name)s?"
    r"|alias(?:es)?|aka|a\.k\.a\.?|also\s+known\s+as)"
    r"(?P<rest>(?:[\s,:]+.*?)?)[\s.!?]*$", re.I)
_ALIAS_TO = re.compile(r"\s(?:to|for|on|onto)\s+(?:the\s+|my\s+)?(?:note\s+(?:called\s+|named\s+|titled\s+)?)?", re.I)
_ALIAS_LEAD = re.compile(r"^(?:to|for|on|onto)\s+(?:the\s+|my\s+)?(?:note\s+(?:called\s+|named\s+|titled\s+)?)?(?P<note>.+)$", re.I)
_ALIAS_FILLER = re.compile(r"^(?:of|called|named|as|is)\s+", re.I)


def _alias_target(rest):
    """(alias, note name, ask) from what followed "add an alternate title".
    Either may be "" (asked for). Of several "to"/"for"s the split whose far
    side best names a note wins; `ask`: no note name is close enough to take."""
    rest = (rest or "").strip(" ,:;\"'")
    if not rest:
        return "", "", True
    m = _ALIAS_LEAD.match(rest)
    if m:                                               # "... to my stock market note"
        return "", m.group("note").strip(" ,.;:\"'"), False
    try:
        names = [t for _, t in _all_titles()]
    except Exception:                                    # noqa: BLE001 -- db down: ask which note
        names = []
    best = None
    for sep in _ALIAS_TO.finditer(" " + rest):
        alias = _ALIAS_FILLER.sub("", (" " + rest)[:sep.start()].strip(" ,;:\"'"))
        target = (" " + rest)[sep.end():].strip(" ,.;:\"'")
        if not alias or not target:
            continue
        score = max((_spoken_title_score(t, target) for t in names), default=0.0)
        if best is None or score >= best[0]:
            best = (score, alias, target)
    if best is None:
        return _ALIAS_FILLER.sub("", rest).strip(" .,"), "", True
    return best[1].strip(" .,"), best[2], best[0] < ITEM_SURE


def _start_alias(s, rest):
    alias, target, ask = _alias_target(rest)
    # A name given in answer to "Which note gets ..." is taken when it is
    # close; one said in the command with a doubtful split is confirmed first.
    s["note_draft"] = {"alias": True, "named": True, "pending_alias": alias, "confirm": ask and bool(target)}
    if not target:
        s["pending"] = "note_name"
        return {"needs_note": True, "speech": ["Which note gets the alternate title?"]}
    return _note_update_answer(s, target, step="name")


def _save_alias(s, draft, text):
    """Add `text` as an alternate title of the picked note."""
    alias = _ALIAS_FILLER.sub("", (text or "").strip(" ,.;:!?\"'")).strip(" ,.")
    if not alias:
        s["pending"] = "note_alias"
        return {"needs_note": True, "speech": ["Alternate title?"]}
    s["pending"] = None
    s.pop("note_draft", None)
    try:
        with connect() as conn, conn.cursor() as cur:
            added = note_store.add_alias(cur, int(draft["note_id"]), _as_line(alias),
                                         model=headless().eng._model)
            conn.commit()
    except ValueError as e:
        msg = str(e).replace("“", "").replace("”", "")
        return {"kind": "note_alias", "speech": [f"I can't use that. {msg[:1].upper() + msg[1:]}."]}
    title = draft.get("title") or "The note"
    if added is None:
        return {"kind": "note_alias", "note_id": draft["note_id"], "title": title,
                "speech": [f"{title} already goes by {alias}."]}
    return {"updated": True, "kind": "note_alias", "note_id": draft["note_id"], "title": title,
            "aliases_added": [added], "speech": [f"Done. {title} is also known as {added}."]}


def _start_item_append(s, item, target, ask):
    """"Add <item> to <note>": the which-note exchange with the item already
    in hand, so a clear title adds it at once."""
    s["note_draft"] = {"named": True, "pending_add": item, "confirm": ask}
    return _note_update_answer(s, target, step="name")


def _is_note_command(text):
    """Albert's whatever came before it: not a follow-up to Grok, and not an
    answer to "Push it, sir?"."""
    return bool(_ADD_TO_NOTE.match(text) or _TAKE_NOTE.match(text) or _add_item_target(text))


# ---------------------------------------------------------------- list notes
# "List notes" / "List my notes" (and mishearings: least notes, list nodes,
# show my notes). Ten titles at a time, most recently edited first (the Notes
# screen's default order). While the list is showing, "next" / "list next 10"
# pages on, "previous" pages back, "stop" / "done" closes it.
NOTES_PAGE = 10
NOTES_LIST_TTL_S = 600
_LIST_NOTES = re.compile(
    r"^\s*(?:(?:hey|ok|okay)\s+)?(?:albert[\s,.:!?]*)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:list|least|lists|liszt|show|show\s+me|read|give\s+me)\s+(?:all\s+)?(?:of\s+)?(?:my|mine|by|buy|bye|mai|me|the|me\s+my)?\s*"
    r"(?:notes?|nodes?|knots?|nots)"
    r"(?:\s+(?:please|for\s+me))?[\s,.!?]*(?:please[\s.!?]*)?$", re.I)
_NOTES_NEXT = re.compile(
    r"^\s*(?:albert[\s,.:!?]*)?(?:please\s+)?(?:(?:list|show|least|give\s+me)\s+(?:the\s+)?)?"
    r"(?:next|more)(?:\s+(?:10|ten|page|one|ones|notes?|nodes?))?(?:\s+(?:notes?|nodes?))?(?:\s+please)?[\s,.!?]*$", re.I)
_NOTES_PREV = re.compile(
    r"^\s*(?:albert[\s,.:!?]*)?(?:please\s+)?(?:(?:list|show|go)\s+(?:the\s+)?)?(?:previous|prev|back|last)"
    r"(?:\s+(?:10|ten|page|notes?))?(?:\s+please)?[\s,.!?]*$", re.I)
_NOTES_STOP = re.compile(
    r"^\s*(?:albert[\s,.:!?]*)?(?:ok(?:ay)?[\s,]*)?(?:stop(?:\s+(?:listing|the\s+list|list|it|that|showing))?(?:\s+notes?)?|done|i'?m\s+done|that'?s\s+(?:enough|all)|close(?:\s+(?:the\s+)?(?:list|notes))?)"
    r"(?:\s+please)?[\s,.!?]*$", re.I)


def is_list_notes(text):
    return bool(_LIST_NOTES.match(command_form(text)))


def notes_page(offset=0, limit=NOTES_PAGE):
    """One page of note titles, newest edit first. Returns dict with notes/total/offset."""
    offset = max(0, int(offset or 0))
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM notes")
        total = cur.fetchone()["n"]
        if total and offset >= total:
            offset = ((total - 1) // limit) * limit
        cur.execute("SELECT note_id, title, note_date, updated_at FROM notes "
                    "ORDER BY updated_at DESC NULLS LAST, note_id DESC LIMIT %s OFFSET %s", (limit, offset))
        rows = cur.fetchall()
    notes = [{"note_id": r["note_id"], "title": r["title"],
              "note_date": str(r["note_date"]) if r["note_date"] else ""} for r in rows]
    return {"notes": notes, "total": total, "offset": offset, "limit": limit,
            "has_next": offset + len(notes) < total, "has_prev": offset > 0,
            "order": "most recently edited first"}


def notes_page_line(p):
    if not p["total"]:
        return "You have no notes yet."
    a, b = p["offset"] + 1, p["offset"] + len(p["notes"])
    if p["offset"] == 0:
        return f"Here are your notes, {a} to {b} of {p['total']}."
    return f"Notes {a} to {b} of {p['total']}."


def _notes_list_turn(s, text, tools_called, timings, t0, raw_text):
    """Handle list-notes and its paging/stop while the list is showing. None: not ours."""
    if _note_open(s):
        return None
    active = s.get("notes_list") and time.time() - s["notes_list"].get("at", 0) <= NOTES_LIST_TTL_S
    if _LIST_NOTES.match(speech_normalize.fold_command_punct(text)):
        offset = 0
        s.pop("email", None)
        s.pop("news", None)
        s.pop("labs_list", None)
    elif active and _NOTES_STOP.match(text):
        s.pop("notes_list", None)
        tools_called.append({"name": "list_notes_stop", "args": {}})
        rec = _reply("OK", ["OK"], "albert", True, tools_called, timings, t0, s, raw_text, kind="notes_stop")
        rec["notes_page"] = {"closed": True}
        return rec
    elif active and _NOTES_NEXT.match(text):
        offset = s["notes_list"]["offset"] + NOTES_PAGE
        if offset >= s["notes_list"].get("total", 0):
            s["notes_list"]["at"] = time.time()
            return _reply("That's all of them.", ["That's all of them."], "albert", True,
                          tools_called, timings, t0, s, raw_text, kind="notes_end")
    elif active and _NOTES_PREV.match(text):
        offset = max(0, s["notes_list"]["offset"] - NOTES_PAGE)
    else:
        return None
    _clear_push(s)
    p = notes_page(offset)
    s["notes_list"] = {"offset": p["offset"], "total": p["total"], "at": time.time()} if p["total"] else None
    line = notes_page_line(p)
    tools_called.append({"name": "list_notes", "args": {"offset": p["offset"]}, "result": {"total": p["total"]}})
    rec = _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text, kind="notes_page")
    rec["notes_page"] = p
    return rec


# ---------------------------------------------------------------- list lab reports (2026-11-08)
# "List my lab reports" (and list my labs, least my lab reports, show my lab
# records): ten at a time, newest test date first, with the id, facility, panel,
# test date, ordering physician and summary. While the list is up, next /
# previous / stop page it like List notes. "Edit id number 79" (or a tap on the
# id) opens the Lab record editor, whose Exit comes back to Albert; "print id
# number 79" shows the whole report read-only until Exit. Only the ten ids on
# screen count. The page sends them with every turn (_sync_labs_screen): a
# session forgets after five idle minutes, and the list can stay up longer.
LABS_PAGE = 10
_LAB_PRE = r"^\s*(?:(?:hey|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
_LAB_POST = r"(?:\s+(?:please|now|for\s+me))?[\s,.!?]*(?:please[\s.!?]*)?$"
_LIST_LABS = re.compile(
    _LAB_PRE + r"(?:list|least|lists|liszt|show|show\s+me|give\s+me)\s+(?:all\s+)?(?:of\s+)?"
    r"(?:my|mine|by|buy|bye|mai|me|the|me\s+my)?\s*"
    r"(?:(?:lab|labs|lab's|lap|laps|laboratory)\s+(?:reports?|records?)|labs)" + _LAB_POST, re.I)
_LAB_ID_WORD = r"(?:i\.?\s?d\.?|i'd|idea|eye\s*dee)"
_LAB_CMD = re.compile(
    _LAB_PRE + r"(?P<verb>edit|edits|print(?:\s+out)?|prints|show(?:\s+me)?|view|display)\s+(?:the\s+)?"
    r"(?:(?:lab\s+)?(?:report|record)\s+)?(?P<idw>" + _LAB_ID_WORD + r"\s*)?(?:(?:number|no\.?|#)\s*)?"
    r"(?P<n>\d{1,6}|[a-z]+(?:[\s-]+[a-z]+){0,4}?)" + _LAB_POST, re.I)
_LAB_VIEW_CLOSE = re.compile(
    _LAB_PRE + r"(?:exit|close|done|i'?m\s+done|stop|back|go\s+back|back\s+to\s+(?:the\s+)?list)"
    r"(?:\s+(?:the\s+|this\s+)?(?:report|view|it|that))?" + _LAB_POST, re.I)
_LAB_FIELDS = (("facility", "Facility"), ("panel_category", "Panel category"), ("test_date", "Test date"),
               ("report_date", "Report date"), ("sample_id", "Sample ID"),
               ("ordering_physician", "Ordering physician"), ("summary", "Summary"), ("narrative", "Narrative"))


def is_list_labs(text):
    return bool(_LIST_LABS.match(command_form(text)))


def _spoken_int(s):
    """'79', 'seventy nine', 'seventy-nine' -> 79; None if it isn't a whole number."""
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    toks = spoken_math._tokens(s)
    val, j = spoken_math._number_words(toks, 0)
    if val is None or j != len(toks) or val != int(val):
        return None
    return int(val)


def lab_command(text):
    """("edit" | "print", id) for "edit id number 79" / "print id number 79", else None.
    Show / view / display need the word id, so "show me number 2" still opens a card."""
    m = _LAB_CMD.match(split_do_it(text or "")[0])
    if not m:
        return None
    verb = m.group("verb").lower()
    if verb.startswith(("show", "view", "display")) and not m.group("idw"):
        return None
    n = _spoken_int(m.group("n"))
    if n is None:
        return None
    return ("edit" if verb.startswith("edit") else "print"), n


def _lab_edit_url(rep_id):
    """The Lab record editor for one report; back=albert sends its Exit back here."""
    try:
        return url_for("labs.edit", rep_id=rep_id, back="albert")
    except Exception:                                             # noqa: BLE001 -- no request context
        return f"/labs/report/{rep_id}?back=albert"


def labs_page(offset=0, limit=LABS_PAGE):
    """One page of lab reports, newest test date first. Returns dict with reports/total/offset."""
    offset = max(0, int(offset or 0))
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM lab_reports")
        total = cur.fetchone()["n"]
        if total and offset >= total:
            offset = ((total - 1) // limit) * limit
        cur.execute("SELECT id, facility, panel_category, test_date, ordering_physician, summary FROM lab_reports "
                    "ORDER BY test_date DESC NULLS LAST, id DESC LIMIT %s OFFSET %s", (limit, offset))
        rows = cur.fetchall()
    reports = [{"id": r["id"], "facility": r["facility"] or "", "panel_category": r["panel_category"] or "",
                "test_date": str(r["test_date"]) if r["test_date"] else "",
                "ordering_physician": r["ordering_physician"] or "", "summary": r["summary"] or "",
                "url": _lab_edit_url(r["id"])} for r in rows]
    return {"reports": reports, "total": total, "offset": offset, "limit": limit,
            "has_next": offset + len(reports) < total, "has_prev": offset > 0,
            "order": "newest test date first"}


def labs_page_line(p):
    if not p["total"]:
        return "You have no lab reports yet."
    a, b = p["offset"] + 1, p["offset"] + len(p["reports"])
    if p["offset"] == 0:
        return f"Here are your lab reports, {a} to {b} of {p['total']}."
    return f"Lab reports {a} to {b} of {p['total']}."


def lab_report(rep_id):
    """One whole report for the read-only view: every filled-in field and every
    result row. None if there is no such report."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, " + ", ".join(k for k, _ in _LAB_FIELDS) + " FROM lab_reports WHERE id = %s",
                    (rep_id,))
        rep = cur.fetchone()
        if rep is None:
            return None
        cur.execute("SELECT test_name, value_text, unit, ref_range, flag FROM lab_results "
                    "WHERE report_id = %s ORDER BY id", (rep_id,))
        results = [{k: "" if v is None else str(v) for k, v in r.items()} for r in cur.fetchall()]
    return {"id": rep["id"], "results": results,
            "fields": [{"label": label, "value": str(rep[k])} for k, label in _LAB_FIELDS
                       if rep[k] is not None and str(rep[k]).strip()],
            "title": " · ".join(str(rep[k]) for k in ("panel_category", "facility", "test_date") if rep[k])}


def _sync_labs_screen(s, data):
    """What the page shows decides which ids edit / print may use. It sends
    lab_ids (empty when no list is up), lab_offset, lab_total and lab_view with
    every turn; requests without lab_ids (voice_client, tests) keep the session's."""
    if not data or "lab_ids" not in data:
        return
    raw = data.get("lab_ids")
    ids = [int(x) for x in (raw if isinstance(raw, list) else str(raw or "").split(",")) if str(x).strip().isdigit()]
    if not ids:
        s.pop("labs_list", None)
        return

    def num(k):
        try:
            return max(0, int(data.get(k) or 0))
        except (TypeError, ValueError):
            return 0
    view = num("lab_view")
    s["labs_list"] = {"offset": num("lab_offset"), "total": num("lab_total"), "ids": ids,
                      "view": view if view in ids else None}


def _labs_show(s, offset, line=None):
    """A page for the screen; the session keeps its ids for edit / print."""
    p = labs_page(offset)
    s["labs_list"] = ({"offset": p["offset"], "total": p["total"], "ids": [r["id"] for r in p["reports"]],
                       "view": None} if p["total"] else None)
    p["display_text"] = line or labs_page_line(p)
    return p



def _lab_records_turn(s, text, tools_called, timings, t0, raw_text):
    """"List my last five lab records." (lab_records, 2026-12-19): any count,
    word or digit, or "all"; newest first. Before the saved-query cache, which
    answered these with only the newest report, and before "Push it?"."""
    import lab_records                   # noqa: E402  (last N lab records)
    if _note_open(s):
        return None
    want = lab_records.parse(text)
    if want is None:
        return None
    _clear_push(s)
    try:
        display, speech, rows = lab_records.answer(connect, want)
    except Exception as err:                                      # noqa: BLE001 -- database trouble
        _log({"event": "lab_records_error", "error": str(err)[:300]})
        line = "I couldn't read the lab records just now."
        return _reply(line, [line], "albert", False, tools_called, timings, t0, s, raw_text,
                      kind="lab_records_error")
    tools_called.append({"name": "lab_records_last", "args": {"count": want},
                         "result": {"count": len(rows)}})
    return _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                  kind="lab_records")


def _labs_turn(s, text, tools_called, timings, t0, raw_text):
    """List lab reports and, while the list is up, next / previous / stop, and edit
    or print a report whose id is on screen. None: not ours."""
    if _note_open(s):
        return None
    # "Which labs do I have in the last six months?" (lab_months, 2026-12-19):
    # any month count, word or digit. Answered from lab_reports before the list
    # commands and the saved-query cache, which misread some of these.
    months = lab_months.months_back(text)
    if months is not None:
        _clear_push(s)
        try:
            display, speech, rows = lab_months.answer(connect, months)
        except Exception as err:                                  # noqa: BLE001 -- database trouble
            _log({"event": "lab_months_error", "error": str(err)[:300]})
            line = "I couldn't read the lab reports just now."
            return _reply(line, [line], "albert", False, tools_called, timings, t0, s, raw_text,
                          kind="lab_months_error")
        tools_called.append({"name": "lab_reports_months", "args": {"months": months},
                             "result": {"count": len(rows)}})
        return _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="lab_months")
    # One lab test over a period (lab_test_period, 2026-12-19): "List my LDL for
    # the last 6 months", "what was my blood sugar in October". Any stored test
    # name, months back or a named month. After lab_months, which answers the
    # report list "Which labs do I have in the last six months".
    try:
        tq = lab_test_period.parse(connect, text)
    except Exception as err:                                      # noqa: BLE001 -- database trouble
        _log({"event": "lab_test_period_parse_error", "error": str(err)[:300]})
        tq = None
    if tq is not None:
        _clear_push(s)
        try:
            display, speech, rows = lab_test_period.answer(connect, tq)
        except Exception as err:                                  # noqa: BLE001 -- database trouble
            _log({"event": "lab_test_period_error", "error": str(err)[:300]})
            line = "I couldn't read the lab results just now."
            return _reply(line, [line], "albert", False, tools_called, timings, t0, s, raw_text,
                          kind="lab_test_period_error")
        tools_called.append({"name": "lab_test_period", "args": {"test": tq["phrase"], "period": tq["label"]},
                             "result": {"count": len(rows)}})
        return _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="lab_test_period")
    lst = s.get("labs_list")
    cmd = lab_command(text)

    def reply(line, speech, kind, **extra):
        _clear_push(s)
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        rec.update(extra)
        return rec

    def show(offset, line=None, speech=None, kind="lab_page"):
        p = _labs_show(s, offset, line)
        tools_called.append({"name": "list_lab_reports", "args": {"offset": p["offset"]},
                             "result": {"total": p["total"]}})
        return reply(p["display_text"], speech or [p["display_text"]], kind, lab_page=p)

    if _LIST_LABS.match(speech_normalize.fold_command_punct(text)):
        for k in ("notes_list", "email", "news"):
            s.pop(k, None)
        return show(0)
    if cmd:
        what, n = cmd
        if not lst:
            return reply("Say \u201cList my lab reports\u201d first.", ["Say list my lab reports first."],
                         "lab_no_list")
        if n not in lst["ids"]:
            return show(lst["offset"], f"Report {n} isn't on this page. Say next or previous to find it.",
                        kind="lab_not_on_page")
        if what == "edit":
            s.pop("labs_list", None)             # the editor takes the screen; its Exit reloads Albert
            tools_called.append({"name": "lab_edit", "args": {"id": n}})
            line = f"Opening report {n} for editing."
            return reply(line, [line], "lab_open", lab_open={"id": n, "url": _lab_edit_url(n)})
        rep = lab_report(n)
        if rep is None:                          # deleted since the page was shown
            return show(lst["offset"], f"Report {n} isn't there any more.", kind="lab_not_on_page")
        lst["view"] = n
        tools_called.append({"name": "lab_view", "args": {"id": n}})
        return reply(f"Report {n}: {rep['title']}", [f"Here is report {n}."], "lab_view", lab_view=rep)
    if not lst:
        return None
    if lst.get("view") and _LAB_VIEW_CLOSE.match(text):
        return show(lst["offset"], speech=["OK"])
    if _NOTES_STOP.match(text):
        s.pop("labs_list", None)
        tools_called.append({"name": "list_lab_reports_stop", "args": {}})
        return reply("OK", ["OK"], "lab_stop", lab_page={"closed": True})
    if _NOTES_NEXT.match(text):
        if lst["offset"] + LABS_PAGE >= lst["total"]:
            return show(lst["offset"], "That's all of them.", kind="lab_end")
        return show(lst["offset"] + LABS_PAGE)
    if _NOTES_PREV.match(text):
        return show(max(0, lst["offset"] - LABS_PAGE))
    return None


# ------------------------------------------------------------------ email (read-only Gmail, 2026-10-20)
# "List my email" (unread inbox, last 3 days) and "List my daily mail updates"
# (from me to me, last 7 days): ten rows at a time like List notes. Tap a row
# or say "start first message" / "next" / "repeat" / "stop" to hear them.
# gmail_reader opens the mailbox read-only and peeks, so nothing is marked read.
import gmail_reader                      # noqa: E402

EMAIL_PAGE = 10
EMAIL_TTL_S = 900
_EMAIL_WORD = r"(?:e[\s-]?mails?|emails?|males?|mails?|inbox|gmail)"
_PRE = r"^\s*(?:albert[\s,.:!?]*)?(?:(?:please|can\s+you|could\s+you)\s+)?"
_POST = r"(?:\s+(?:please|now))?[\s,.!?]*$"
_LIST_DAILY = re.compile(
    _PRE + r"(?:(?:list|least|show|check|read|get|give\s+me)\s+(?:me\s+)?(?:all\s+)?(?:my|by|mine|the)?\s*)?"
    r"daily\s+(?:(?:" + _EMAIL_WORD + r")(?:\s+updates?)?|updates?)" + _POST, re.I)
_LIST_EMAIL = re.compile(
    _PRE + r"(?:list|least|lest|show|check|read)\s+(?:me\s+)?(?:all\s+)?(?:my|by|mine|the)?\s*(?:new\s+|unread\s+)?"
    + _EMAIL_WORD + _POST, re.I)
_EMAIL_START = re.compile(
    _PRE + r"(?:start|read|play)\s+(?:the\s+)?(?:first|1st)(?:\s+(?:message|email|e-mail|mail|one))?" + _POST + r""
    r"|" + _PRE + r"start\s+reading(?:\s+(?:my\s+)?(?:messages|emails|mail|them))?" + _POST, re.I)
_EMAIL_NEXT_MSG = re.compile(_PRE + r"(?:next|read\s+(?:the\s+)?next)\s+(?:message|email|e-mail|mail|one)" + _POST, re.I)
_EMAIL_REPEAT = re.compile(_PRE + r"(?:repeat(?:\s+(?:that|it|the\s+message|message))?|say\s+(?:that|it)\s+again|read\s+(?:it|that)\s+again)" + _POST, re.I)
_EMAIL_NUM = re.compile(_PRE + r"(?:read|open|play)\s+(?:message|email|number|mail)\s+(?:number\s+)?(\d{1,3})" + _POST, re.I)
_EMAIL_STOP = re.compile(_PRE + r"(?:ok(?:ay)?[\s,]*)?stop\s+reading" + _POST, re.I)


def email_trigger(text):
    """'unread' / 'daily' / 'start' / None for a whole utterance."""
    t = split_do_it(text or "")[0]
    if _LIST_DAILY.match(t):
        return "daily"
    if _LIST_EMAIL.match(t):
        return "unread"
    if _EMAIL_START.match(t):
        return "start"
    return None


def email_page(items, offset, group):
    total = len(items)
    offset = max(0, int(offset or 0))
    if total and offset >= total:
        offset = ((total - 1) // EMAIL_PAGE) * EMAIL_PAGE
    rows = [{"index": i, "from": x["from"], "subject": x["subject"], "date": x["date"]}
            for i, x in enumerate(items[offset:offset + EMAIL_PAGE], start=offset)]
    return {"group": group, "items": rows, "total": total, "offset": offset, "limit": EMAIL_PAGE,
            "has_next": offset + len(rows) < total, "has_prev": offset > 0,
            "order": "newest first", "label": gmail_reader.GROUPS[group][2]}


def email_page_line(p):
    n, g = p["total"], p["group"]
    if g == "unread":
        line = (f"You have {n} unread email{'s' if n != 1 else ''} from the last 3 days."
                if n else "You have no unread emails from the last 3 days.")
    else:
        line = (f"You have {n} daily mail update{'s' if n != 1 else ''} from the last 7 days."
                if n else "You have no daily mail updates from the last 7 days.")
    if n and p["offset"]:
        line = f"Emails {p['offset'] + 1} to {p['offset'] + len(p['items'])} of {n}."
    return line


def _email_active(s):
    e = s.get("email")
    return e if e and time.time() - e.get("at", 0) <= EMAIL_TTL_S else None


def email_load(s, group):
    """Fetch the group fresh and hold it in the session (indices stay stable)."""
    items = gmail_reader.list_messages(group)
    s.pop("notes_list", None)
    s.pop("news", None)
    s.pop("labs_list", None)
    s["email"] = {"group": group, "items": items, "offset": 0, "cur": None, "at": time.time()}
    return s["email"]


def email_read(s, index):
    """The message at index as a dict for the screen plus its speech."""
    e = s["email"]
    x = e["items"][index]
    if "body" not in x:
        x["body"] = gmail_reader.fetch_body(x["uid"])
    e["cur"], e["at"] = index, time.time()
    e["offset"] = (index // EMAIL_PAGE) * EMAIL_PAGE
    speech = [f"From {x['from']}.", f"Subject: {x['subject']}."] + gmail_reader.sentence_chunks(x["body"] or "No text.")
    msg = {"index": index, "number": index + 1, "total": len(e["items"]), "from": x["from"],
           "subject": x["subject"], "date": x["date"], "body": x["body"],
           "is_last": index + 1 >= len(e["items"])}
    return msg, speech


EMAIL_OFF = "Email isn't connected yet."


def _email_turn(s, text, tools_called, timings, t0, raw_text):
    """List / read / next / repeat / stop for email. None: not ours."""
    if _note_open(s):
        return None
    e = _email_active(s)
    trig = email_trigger(text)

    def reply(line, speech, kind, **extra):
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        rec.update(extra)
        return rec

    try:
        if trig in ("unread", "daily"):
            _clear_push(s)
            e = email_load(s, trig)
            p = email_page(e["items"], 0, trig)
            line = email_page_line(p)
            tools_called.append({"name": "list_email", "args": {"group": trig}, "result": {"total": p["total"]}})
            if not p["total"]:
                s.pop("email", None)
            return reply(line, [line], "email_page", email_page=p)
        if not e and trig != "start":
            return None
        if e and (_EMAIL_STOP.match(text) or _NOTES_STOP.match(text)):
            s.pop("email", None)
            tools_called.append({"name": "email_stop", "args": {}})
            return reply("OK", ["OK"], "email_stop", email_page={"closed": True})
        idx = None
        if trig == "start":
            _clear_push(s)
            if not e:
                e = email_load(s, "daily")
            idx = 0
        elif _EMAIL_NUM.match(text):
            idx = int(_EMAIL_NUM.match(text).group(1)) - 1
            if not 0 <= idx < len(e["items"]):
                e["at"] = time.time()
                return reply(f"There are only {len(e['items'])}.", [f"There are only {len(e['items'])}."], "email_end")
        elif _EMAIL_REPEAT.match(text) and e["cur"] is not None:
            idx = e["cur"]
        elif _EMAIL_NEXT_MSG.match(text) or (e["cur"] is not None and _NOTES_NEXT.match(text)):
            idx = 0 if e["cur"] is None else e["cur"] + 1
            if idx >= len(e["items"]):
                e["at"] = time.time()
                return reply("That was the last message.", ["That was the last message."], "email_end")
        elif e["cur"] is not None and _NOTES_PREV.match(text):
            idx = max(0, e["cur"] - 1)
        elif _NOTES_NEXT.match(text) or _NOTES_PREV.match(text):
            off = e["offset"] + (EMAIL_PAGE if _NOTES_NEXT.match(text) else -EMAIL_PAGE)
            if off >= len(e["items"]):
                e["at"] = time.time()
                return reply("That's all of them.", ["That's all of them."], "email_end")
            p = email_page(e["items"], max(0, off), e["group"])
            e["offset"], e["at"] = p["offset"], time.time()
            line = email_page_line(p)
            return reply(line, [line], "email_page", email_page=p)
        else:
            return None
        if not e["items"]:
            s.pop("email", None)
            line = "There are no daily mail updates from the last 7 days." if e["group"] == "daily" else "There are no unread emails."
            return reply(line, [line], "email_end")
        msg, speech = email_read(s, idx)
        tools_called.append({"name": "read_email", "args": {"index": idx}})
        if msg["is_last"] and len(e["items"]) > 1:
            speech.append("That was the last message.")
        p = email_page(e["items"], e["offset"], e["group"])
        return reply(f"Message {msg['number']} of {msg['total']}: {msg['subject']}", speech, "email_msg",
                     email_msg=msg, email_page=p)
    except gmail_reader.NotConnected as err:
        _log({"event": "email_off", "error": str(err)})
        s.pop("email", None)
        return reply(EMAIL_OFF, [EMAIL_OFF], "email_off")
    except Exception as err:                                      # noqa: BLE001  (network, IMAP)
        _log({"event": "email_error", "error": str(err)})
        return reply("I couldn't reach your email just now.", ["I couldn't reach your email just now."], "email_error")


# ------------------------------------------------------------------ mail writes: send, trash, rules (2026-10-20)
# Every write waits for an explicit yes: "yes, send it" / "yes, delete it" or the
# Send / Delete button. Anything else said, silence past MAIL_CONFIRM_TTL_S, or
# Cancel = nothing happens. Delete = move to Gmail Trash (recoverable).
import gmail_actions                     # noqa: E402

MAIL_CONFIRM_TTL_S = 120
_SEND = re.compile(
    _PRE + r"(?:send|write|compose)\s+(?:an?\s+)?(?:new\s+)?(?:e[\s-]?mail|mail|message|note)?\s*to\s+(?P<to>.+?)"
    r"(?:[,.;]?\s+(?:with\s+)?(?:the\s+)?subject(?:\s+line)?(?:\s+is)?[,:]?\s+(?P<subj>.+?))?"
    r"(?:[,.;]?\s+(?:saying|that\s+says|and\s+say|says|body|message|with\s+(?:the\s+)?(?:message|body))[,:]?\s+(?P<body>.+?))?"
    + _POST, re.I | re.S)
_REPLY = re.compile(
    _PRE + r"reply(?:\s+to\s+(?:this|it|that|him|her|them)(?:\s+(?:message|email|e-mail))?)?[,:]?\s+"
    r"(?:(?:saying|with|that)[,:]?\s+)?(?P<body>.+?)" + _POST, re.I | re.S)
_DELETE_THIS = re.compile(
    _PRE + r"(?:delete|trash|remove)\s+(?:(?:this|that|the|it)(?:\s+(?:message|email|e-mail|one))?|it|message\s+(?:number\s+)?(?P<n>\d{1,3}))" + _POST, re.I)
_RUN_RULE = re.compile(_PRE + r"run\s+(?:the\s+)?(?:mail\s+|email\s+)?rule\s+(?P<name>.+?)" + _POST, re.I)
_RUN_ALL = re.compile(_PRE + r"run\s+(?:all\s+)?(?:of\s+)?my\s+(?:mail\s+|email\s+|e-mail\s+)?rules" + _POST, re.I)
_YES_SEND = re.compile(
    r"^\s*(?:albert[\s,.:!?]*)?(?:(?:yes|yeah|yep|ok(?:ay)?|sure)[\s,.!]*)?(?:please\s+)?send(?:\s+(?:it|that|this|the\s+e-?mail))?(?:\s+now)?(?:\s+please)?[\s,.!?]*$", re.I)
_YES_DELETE = re.compile(
    r"^\s*(?:albert[\s,.:!?]*)?(?:(?:yes|yeah|yep|ok(?:ay)?|sure)[\s,.!]*)?(?:please\s+)?(?:delete|trash|move)(?:\s+(?:it|them|that|those|this|all(?:\s+of\s+them)?))?"
    r"(?:\s+to\s+(?:the\s+)?trash)?(?:\s+now)?(?:\s+please)?[\s,.!?]*$", re.I)
_ORD = {"first": 1, "one": 1, "second": 2, "two": 2, "third": 3, "three": 3, "fourth": 4, "four": 4, "fifth": 5, "five": 5,
        "six": 6, "sixth": 6, "seven": 7, "seventh": 7, "eight": 8, "eighth": 8, "nine": 9, "ninth": 9, "ten": 10, "tenth": 10}


def _mail_pending(s):
    p = s.get("mail_pending")
    if p and time.time() - p["at"] > MAIL_CONFIRM_TTL_S:
        s.pop("mail_pending", None)
        return None
    return p


def _confirm_payload(p):
    keys = ("kind", "token", "to", "subject", "body", "count", "items", "capped", "rule", "choices", "draft")
    return {k: p[k] for k in keys if k in p}


def _resolve_to(spoken):
    """(address, None) | (None, choices) | (None, []) for no match."""
    t = spoken.strip().strip(".,")
    a = gmail_actions.spoken_address(t) or (t.lower() if gmail_actions.ADDR_RE.match(t) else None)
    if a:
        return a, None
    found = gmail_reader.addresses_for(t)
    if len(found) == 1:
        return found[0][1], None
    return None, [{"name": d, "address": x} for d, x in found[:6]]


def _draft_speech(p):
    return (["Here's the draft.", f"To {p['to']}.", f"Subject: {p['subject']}."]
            + gmail_reader.sentence_chunks(p["body"] or "No text.")
            + ["Say yes, send it, to send. Anything else cancels."])


def _new_draft(s, to, subject, body, in_reply_to="", references=""):
    p = {"kind": "send", "token": os.urandom(6).hex(), "at": time.time(), "to": to,
         "subject": subject or "(no subject)", "body": body or "", "in_reply_to": in_reply_to,
         "references": references}
    s["mail_pending"] = p
    return p


def _new_trash(s, items, why, rule=None, capped=False):
    p = {"kind": "trash", "token": os.urandom(6).hex(), "at": time.time(), "why": why, "rule": rule,
         "uids": [x["uid"] for x in items], "count": len(items), "capped": capped,
         "items": [{"from": x["from"], "subject": x["subject"], "date": x["date"]} for x in items[:10]]}
    s["mail_pending"] = p
    return p


def _trash_line(p):
    n = p["count"]
    if not n:
        return "Nothing matches."
    what = f"rule {p['rule']}" if p.get("rule") else "this"
    line = (f"Move this message to Trash? From {p['items'][0]['from']}, subject {p['items'][0]['subject']}."
            if n == 1 and not p.get("rule") else f"{n} message{'s' if n != 1 else ''} match {what}.")
    if p.get("capped"):
        line += f" That's capped at {gmail_actions.BATCH_CAP} per batch; run it again for the rest."
    return line


def mail_execute(s, token, yes):
    """Carry out (yes) or drop the pending send / trash. Returns (line, kind)."""
    p = _mail_pending(s)
    if not p or (token and p["token"] != token):
        return "That request expired. Nothing was done.", "mail_expired"
    s.pop("mail_pending", None)
    if not yes:
        _log({"event": "mail_cancel", "kind": p["kind"]})
        return ("Cancelled. Nothing was sent." if p["kind"] == "send" else
                "Cancelled. Nothing was deleted."), "mail_cancel"
    if p["kind"] == "send":
        gmail_actions.send(p["to"], p["subject"], p["body"], p.get("in_reply_to", ""), p.get("references", ""))
        _log({"event": "mail_sent", "to": p["to"]})
        return f"Sent to {p['to']}.", "mail_sent"
    if p["kind"] == "trash":
        n = gmail_actions.trash(p["uids"], why=p.get("rule") or p.get("why", ""), meta=p["items"])
        e = s.get("email")
        if e:
            gone = set(p["uids"])
            e["items"] = [x for x in e["items"] if x["uid"] not in gone]
            e["cur"] = None
            e["offset"] = min(e["offset"], max(0, ((len(e["items"]) - 1) // EMAIL_PAGE) * EMAIL_PAGE))
        _log({"event": "mail_trashed", "count": n})
        return f"Moved {n} message{'s' if n != 1 else ''} to Trash.", "mail_trashed"
    return "Nothing was done.", "mail_cancel"


def _rule_batch(names=None):
    """Union of matches of the named (or all enabled) rules."""
    rules = [r for r in gmail_actions.load_rules() if r.get("enabled")] if names is None else names
    seen, items, capped = set(), [], False
    for r in rules:
        got, c = gmail_actions.preview(r)
        capped = capped or c
        for x in got:
            if x["uid"] not in seen:
                seen.add(x["uid"])
                items.append(x)
    items.sort(key=lambda x: x["ts"], reverse=True)
    if len(items) > gmail_actions.BATCH_CAP:
        items, capped = items[:gmail_actions.BATCH_CAP], True
    return items, capped, rules


def _mail_turn(s, text, tools_called, timings, t0, raw_text):
    """Send / reply / delete / rules and their confirmations. None: not ours."""
    def reply(line, speech, kind, p=None):
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        if p is not None:
            rec["mail_confirm"] = _confirm_payload(p)
        return rec

    if s.get("mail_pending") and not _mail_pending(s):
        pass                                                      # expired: dropped, fall through
    p = _mail_pending(s)
    try:
        if p:
            if p["kind"] == "choose_to":
                t = text.strip().lower().strip(".!?")
                m = re.search(r"\b(\d)\b", t) or re.search(r"\b(" + "|".join(_ORD) + r")\b", t)
                pick = None
                if m:
                    i = int(m.group(1)) if m.group(1).isdigit() else _ORD[m.group(1)]
                    if 1 <= i <= len(p["choices"]):
                        pick = p["choices"][i - 1]
                else:
                    hits = [c for c in p["choices"] if t and (t in c["address"].lower() or t in (c["name"] or "").lower())]
                    pick = hits[0] if len(hits) == 1 else None
                s.pop("mail_pending", None)
                if not pick:
                    return reply("Cancelled. Nothing was sent.", ["Cancelled. Nothing was sent."], "mail_cancel")
                d = p["draft"]
                p = _new_draft(s, pick["address"], d["subject"], d["body"])
                return reply(f"To {p['to']}: {p['subject']}", _draft_speech(p), "mail_confirm", p)
            yes = bool((_YES_SEND if p["kind"] == "send" else _YES_DELETE).match(text))
            line, kind = mail_execute(s, p["token"], yes)
            tools_called.append({"name": kind, "args": {}})
            rec = reply(line, [line], kind)
            e = _email_active(s)
            if kind == "mail_trashed" and e:
                rec["email_page"] = email_page(e["items"], e["offset"], e["group"])
            return rec
        m = _SEND.match(text)
        if m and m.group("to"):
            _clear_push(s)
            to, choices = _resolve_to(m.group("to"))
            subj = (m.group("subj") or "").strip()
            body = (m.group("body") or "").strip()
            if not to and not choices:
                line = f"I couldn't find {m.group('to').strip()} in your mail. Say the full address."
                return reply(line, [line], "mail_unknown")
            if choices:
                p = {"kind": "choose_to", "token": os.urandom(6).hex(), "at": time.time(), "choices": choices,
                     "draft": {"subject": subj, "body": body}}
                s["mail_pending"] = p
                said = [f"Number {i}, {c['name'] or c['address']}, {c['address']}." for i, c in enumerate(choices, 1)]
                return reply("Which one?", ["Which one?"] + said + ["Say the number, or anything else to cancel."],
                             "mail_choose", p)
            p = _new_draft(s, to, subj, body)
            return reply(f"To {p['to']}: {p['subject']}", _draft_speech(p), "mail_confirm", p)
        e = _email_active(s)
        m = _REPLY.match(text)
        if m and e and e.get("cur") is not None:
            _clear_push(s)
            x = e["items"][e["cur"]]
            h = gmail_reader.fetch_reply_headers(x["uid"])
            subj = h["subject"] or x["subject"]
            subj = subj if subj.lower().startswith("re:") else "Re: " + subj
            p = _new_draft(s, h["to"], subj, m.group("body").strip(), h["message_id"], h["references"])
            return reply(f"Reply to {p['to']}: {p['subject']}", _draft_speech(p), "mail_confirm", p)
        m = _DELETE_THIS.match(text)
        if m and e:
            idx = int(m.group("n")) - 1 if m.group("n") else e.get("cur")
            if idx is None or not 0 <= idx < len(e["items"]):
                return reply("Open a message first, or say delete message and its number.",
                             ["Open a message first, or say delete message and its number."], "mail_none")
            p = _new_trash(s, [e["items"][idx]], "delete this message")
            line = _trash_line(p)
            return reply(line, [line, "Say yes, delete it. Anything else cancels."], "mail_confirm", p)
        m_all, m_one = _RUN_ALL.match(text), _RUN_RULE.match(text)
        if m_all or m_one:
            _clear_push(s)
            if m_one:
                found = gmail_actions.find_rule(m_one.group("name"))
                if len(found) != 1:
                    line = (f"I don't have a rule called {m_one.group('name')}." if not found else
                            "Which rule? " + ", ".join(r["name"] for r in found) + ".")
                    return reply(line, [line], "mail_none")
                items, capped, rules = _rule_batch(found)
                label = found[0]["name"]
            else:
                items, capped, rules = _rule_batch()
                if not rules:
                    return reply("You have no enabled mail rules.", ["You have no enabled mail rules."], "mail_none")
                label = "your mail rules"
            p = _new_trash(s, items, "rule", rule=label, capped=capped)
            line = _trash_line(p)
            if not items:
                s.pop("mail_pending", None)
                return reply(line, [line], "mail_none")
            return reply(line, [line, "Say yes, delete them. Anything else cancels."], "mail_confirm", p)
        return None
    except gmail_reader.NotConnected as err:
        s.pop("mail_pending", None)
        _log({"event": "email_off", "error": str(err)})
        return reply(EMAIL_OFF, [EMAIL_OFF], "email_off")
    except Exception as err:                                      # noqa: BLE001
        s.pop("mail_pending", None)
        _log({"event": "mail_error", "error": str(err)})
        line = "That didn't work: nothing was sent or deleted."
        return reply(line, [line], "mail_error")


# The states where the next thing said goes verbatim into a note. The clients
# shorten their end-of-speech silence to NOTE_SILENCE_MS in these, so dictating
# feels continuous and the pause that ends a field is short.
NOTE_DICTATION_STATES = ("note_title", "note_body", "note_add")
# Plus the collision question: a draft is still held there, so the clients have
# to be told, or they end their session without closing it.
NOTE_DRAFT_STATES = NOTE_DICTATION_STATES + ("note_collide",)


def _note_open(s):
    return s.get("pending") in NOTE_DRAFT_STATES


def _note_kind(out):
    if out.get("kind"):
        return out["kind"]
    for key, kind in (("saved", "note_saved"), ("updated", "note_updated")):
        if out.get(key):
            return kind
    return "note_dictation"


def _note_refs(out):
    """[{note_id, title, ...}] for a result that named notes, so a client can
    offer to open one for editing. Empty when no note was involved."""
    if not isinstance(out, dict):
        return None
    if out.get("notes"):
        return [n for n in out["notes"] if n.get("note_id")]
    if not out.get("note_id"):
        return None
    ref = {"note_id": out["note_id"], "title": out.get("title") or ""}
    if out.get("body") is not None:
        ref["body"] = out["body"]
    if out.get("note_date"):
        ref["note_date"] = out["note_date"]
    return [ref]


def _end_session_state(s):
    """The session is over, so nothing half-finished may survive into the next
    one. A dictated note that already has a title is kept -- it was dictated,
    and losing it would be worse than a stray note -- and a title already on
    file is added to rather than replaced, the answer to the collision question
    that throws nothing away. Returns the line to say, if there is one."""
    draft = s.get("note_new") or {}
    pending = s.get("pending")
    for key in ("note_new", "note_draft", "drug_draft"):
        s.pop(key, None)
    s["pending"] = None
    if pending not in NOTE_DRAFT_STATES or not draft.get("title"):
        return None
    try:
        note_id, title = draft.get("note_id"), draft["title"]
        if not note_id:                                  # a new title: save it as dictated
            out = tool_create_note(title=title, body=draft.get("body", ""))
            if not out.get("exists"):
                return f"Saved {out.get('title') or title}."
            note_id, title = out["note_id"], out.get("title") or title
        if not draft.get("body"):
            return None                                  # nothing dictated to add
        tool_update_note(note_id=note_id, body=draft["body"], mode="append")
        return f"Added to {title}."
    except Exception as e:                               # noqa: BLE001 -- db down; say goodbye anyway
        _log({"event": "note_save_error", "error": str(e)})
        return None


def _start_drug(s, question):
    name = _drug_name_in(question)
    s["drug_draft"] = {"name": name, "step": 0 if name else -1}
    s["pending"] = "drug"
    if name:
        return {"needs_drug": True, "speech": [f"Adding {name} to the masterlist. {_DRUG_STEPS[0][1]}"]}
    return {"needs_drug": True, "speech": ["What is the name of the drug?"]}


def _class_of(answer):
    for label, pat in _CLASS_ALIASES:
        if pat.search(answer or ""):
            return label
    return None


def _save_drug(draft):
    import drug_store
    with connect() as conn, conn.cursor() as cur:
        drug_store.add_drug(
            cur, draft.get("name"), draft.get("description"),
            draft.get("recommended_dosages"), draft.get("comments"),
            classification=draft.get("classification"))
        conn.commit()


def _drug_answer(s, answer):
    """One field of the masterlist form. Asks the next question, or saves."""
    draft = s.setdefault("drug_draft", {"step": -1})
    step = draft.get("step", -1)
    if step < 0:
        name = re.sub(r"^(?:it'?s|its|the name is|called)\s+", "", (answer or "").strip(), flags=re.I).strip(" .,")
        if not name or _DRUG_SKIP.match(name):
            return {"needs_drug": True, "speech": ["I need a name. What is the drug called?"]}
        draft["name"] = name
        draft["step"] = 0
        return {"needs_drug": True, "speech": [f"{name}. {_DRUG_STEPS[0][1]}"]}
    key, _prompt = _DRUG_STEPS[step]
    if key == "classification":
        if _DRUG_SKIP.match(answer or ""):
            draft["classification"] = None
        else:
            cls = _class_of(answer)
            if not cls:
                return {"needs_drug": True, "speech": [
                    "I didn't catch that classification. Prescription, non-prescription, steroid, peptide, or vitamin or mineral. Or say skip."]}
            draft["classification"] = cls
    else:
        draft[key] = None if _DRUG_SKIP.match(answer or "") else (answer or "").strip()
    step += 1
    draft["step"] = step
    if step < len(_DRUG_STEPS):
        return {"needs_drug": True, "speech": [_DRUG_STEPS[step][1]]}
    try:
        _save_drug(draft)
    except Exception as e:
        s["pending"] = None
        s.pop("drug_draft", None)
        return {"speech": [f"I didn't add it. {e}"]}
    s["pending"] = None
    s.pop("drug_draft", None)
    bits = [f"Saved {draft['name']} on the drug masterlist."]
    if draft.get("classification"):
        bits.append(f"Classification {draft['classification']}.")
    if draft.get("recommended_dosages"):
        bits.append(f"Dosages {draft['recommended_dosages']}.")
    return {"saved": True, "speech": [" ".join(bits)]}


# Spoken when they ask "what are the drug commands" / "list workout commands".
# Each line is one command. Cancel and skip are commands, same as add.
COMMANDS = {
    "drugs": [
        "Add a drug.",
        "Add a name to the masterlist.",
        "Skip, to leave a field blank.",
        "Cancel, to stop adding.",
        "What am I taking.",
        "Am I on a drug.",
        "Did I take a drug, then the day, such as, did I take Vitamin D yesterday. Or on December 10, today, 3 days ago, or on Monday.",
        "Did I take a drug this week, last week, the last 7 days, this month, or last month. I tell you which days you took it and which you missed.",
        "What did I take yesterday. Or today, or on a date, or this week. I list everything logged.",
        "Did I take my vitamins, peptides, steroids, or prescriptions today.",
        "What's in my masterlist.",
        "Pull up the drug calendar.",
    ],
    "notes": [
        "Take a note. Then the title, pause, then the body.",
        "Title, heading, or subject, to start the title.",
        "End note, to finish. A pause finishes it too.",
        "Add to note, the name, then what to add.",
        "Add an item to a note, such as, add toilet tissue to my weekly to do list.",
        "Update a note. Then the name, which note, and what to add.",
        "Add an alternate title to a note, such as, add alternate title US market hours to market hours.",
        "Cancel, to drop a note you started.",
        "What's on a note, by its title.",
        "Get my note, go to a note, pull up my note, or go to my note then the title.",
        "List my notes.",
        "List my notes about a topic.",
        "What's coming up.",
    ],
    "workouts": [
        "Log a set: the exercise, the weight, the reps.",
        "New set, for the same exercise.",
        "Undo that.",
        "What did I do today.",
        "Pull up the workout calendar.",
        "Start a workout, then name the routine.",
        "Yes, to add an unknown exercise.",
        "Cancel, to stop.",
    ],
    "labs": [
        "List my last readings for one test, such as LDL.",
        "What was my highest reading, and when.",
        "How many lab reports.",
        "When was my last lab report.",
        "List my lab reports. Ten at a time: next, previous, or stop.",
        "Edit id number, then the number, to open that report in the Lab record editor.",
        "Print id number, then the number, to see the whole report.",
    ],
    "receipts": [
        "Go to Receipts, or pull up Receipts.",
        "List my receipts.",
        "List my receipts for December 2026. Or this month, last month, or a month name. Add totals only for merchant, date, and amount.",
        "List my receipts by date from January 1, 2026 to December 31, 2026. Or this month, last month, this year, or in December.",
        "List my receipts by category, then the category and date range, such as, list my receipts by category Groceries last month.",
        "List my receipts by merchant, then the merchant and date range, such as, list my receipts by merchant Example Market from January 1, 2026 to January 31, 2026.",
        "List receipts and totals, to open the Receipts list and totals screen.",
        "List all my expenses. Or list all my expenses for a month, for receipts and paid purchase orders together.",
    ],
    "purchasing": [
        "Go to Purchasing, or pull up Purchasing.",
        "Go to Replies, or pull up Replies, to open vendor replies.",
        "Show my orders.",
        "What's on order. Or what is on order for a category.",
        "What are my finished orders.",
        "What requests haven't had a reply.",
        "What still needs to be ordered.",
        "List my paid purchases for December 2026. Or this month, last month, or closed purchases. Add totals only for compact lines.",
        "List my vendors. List my purchase categories.",
        "List all my expenses. Or for a month, to total receipts and paid purchase orders together.",
    ],
    "money": [
        "Go to the Money Machine.",
        "Log a call: symbol, 5 or 20, up or down, confidence, and the reason.",
        "Confirm, to lock the call you just previewed.",
        "Cancel, to drop that preview.",
    ],
    "calendar": [
        "What's on my calendar today. Or tomorrow, this week, next week, on Friday, on December 20.",
        "What's my next appointment.",
        "Add dentist to my calendar tomorrow at 3 PM. I say it back and ask yes or no before it goes on Google Calendar.",
        "Remind me to call Mom tomorrow at 3 PM. Or, remind me in 30 minutes to check the oven. Same yes or no.",
        "Move my dentist appointment to Friday at 2 PM. Cancel my dentist appointment. Both ask first.",
        "Pull up the calendar, to open the Calendar page, where you connect Google Calendar.",
        "Pull up the drug calendar. Pull up the workout calendar. Those are Albert's own calendars.",
    ],
    "phrasing": [
        "Say a command your own way. I also understand other verbs and names, such as take me to blood work, or what did I spend in November.",
        "If I'm not sure, I ask, did you mean, then the command. Say yes or no.",
        "I always ask before anything that changes your data.",
        "Show unmatched phrases, to see what I didn't understand, what I guessed, and what happened.",
    ],
    "slack": [
        "Ask Slack, then the question. Or Albert, Slack, then the question.",
        "He says one moment, waits for Grok, then says the answer.",
        "Mute Albert. Unmute Albert.",
        "Save to database.",
        # QUEUE-FLOW (disabled 2026-09-25): queued-answer commands.
        # "Any answers from Grok.",
        # "Tell me the answer.",
        # "Play.",
        # "Wait, to stop listening until the answer comes.",
        # "Email, to send the answers and keep them.",
        # "Clear the queue, clear the q, or clear q, to erase the stored answers.",
        # "Play queue. After each one, say continue, or stop.",
        # "Read the answer about a topic, such as the Cowboys answer.",
        # "Read that again.",
        # "What's still waiting on Grok.",
    ],
}
_CMD_DB = (
    ("slack", re.compile(r"\b(?:slack|grok|inbox)\b", re.I)),
    ("drugs", re.compile(r"\b(?:drugs?|medications?|medicines?|meds|master\s*list|masterlist)\b", re.I)),
    ("notes", re.compile(r"\bnotes?\b", re.I)),
    ("workouts", re.compile(r"\b(?:workouts?|exercises?|routines?|gym)\b", re.I)),
    ("labs", re.compile(r"\b(?:labs?|lab results|blood ?work)\b", re.I)),
    ("receipts", re.compile(r"\b(?:receipts?|expenses?)\b", re.I)),
    ("purchasing", re.compile(r"\b(?:purchas(?:e|es|ing)|purchase\s+orders?|orders?|vendors?|replies)\b", re.I)),
    ("money", re.compile(r"\bmoney(?:\s*machine|\s+screen)?\b|\bcalls\b", re.I)),
    ("phrasing", re.compile(r"\b(?:phras(?:e|es|ing)|unmatched)\b", re.I)),
    ("calendar", re.compile(r"\b(?:google\s+calendar|calendar|reminders?|schedule)\b", re.I)),
)
# "commands" anywhere; "what can you do" / "what can I say" only as the whole
# sentence, so "what can you do about my LDL" is still a question.
_LIST_CMDS = re.compile(
    r"\bcommands?\b"
    r"|^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:what can (?:i say|you do)|help)(?:\s+(?:with|for)\s+\w+(?:\s+\w+)?)?[?.!]?\s*$",
    re.I)


def _command_list(question):
    """Speech for 'list the drug commands', or None if this isn't that question."""
    if not _LIST_CMDS.search(question or ""):
        return None
    hits = [name for name, pat in _CMD_DB if pat.search(question)]
    if not hits:
        if re.search(r"\b(all|every|each)\b", question, re.I):
            hits = list(COMMANDS)
        else:
            names = ", ".join(COMMANDS)
            return [f"I have commands for {names}. Which database?"]
    speech = []
    for name in hits:
        speech.append(f"{name.capitalize()} commands.")
        speech.extend(COMMANDS[name])
    return speech


# ------------------------------------------------------------------ Grok on Slack (synchronous)
# Albert posts the question, says a holding line, and blocks in this turn until
# that message's thread gets a reply (slack_bridge.wait_for_next: SLACK_WAIT_S,
# default 300s, poll every SLACK_POLL_S). pick_next counts any non-bot reply,
# including one sent from the user's own Slack user. The row is stored already
# read so the commented queue flow cannot announce it again.
HOLDING_LINE = "Asking Grok, one moment."
_TIMEOUT_LINE = "Grok didn't answer in time."

# Mute / unmute and "save to database" are not the answer queue.
_MUTE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s+)?mute(?:\s+albert)?[.!]?\s*$", re.I)
_UNMUTE = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s+)?unmute(?:\s+albert)?[.!]?\s*$", re.I)
_SAVE_DB = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?save(?:\s+(?:this|that|it))?\s+to\s+(?:the\s+)?database[.!]?\s*$", re.I)


def _remember_qa(s, question, answer, source="grokslack"):
    if question and answer:
        s["last_qa"] = {"question": question, "answer": answer, "source": source}


def _remember_cloud(s, question, r):
    """A Grok (or Claude) answer on the xAI/Anthropic API is saveable like a
    Slack one (2026-11-22: the Grok button, "Ask Grok", "Go to Grok" and the
    push-to-Grok yes never set last_qa, so Save said "There's no answer to
    save"). Errors and a turn cancelled from the page are not remembered."""
    if not r or r.get("kind") not in ("cloud", "slack"):
        return
    if s.get("cancel_at") and s["cancel_at"] >= s.get("turn_started", float("inf")):
        return
    _remember_qa(s, question, r.get("display_text") or " ".join(r.get("speech") or []),
                 r.get("backend") or "grok")


def _save_last_qa(s):
    qa = s.get("last_qa")
    if not qa or not qa.get("question") or not qa.get("answer"):
        msg = "There's no answer to save."
        return msg, [msg], "slack_inbox"
    source = qa.get("source") or "grokslack"
    who = {"grok": "Grok", "grokslack": "Grok", "claude": "Claude"}.get(source, "Grok")
    summary = qa["answer"].strip().split("\n", 1)[0][:160] or f"Answer from {who}"
    try:
        headless().eng.save_entry(qa["question"], "answer", summary, source,
                                  answer_text=qa["answer"], sensitive=True)
    except Exception as e:
        msg = f"I couldn't save it. {e}"
        return msg, [msg], "error"
    msg = "Entry saved."
    return msg, [msg], "saved"


def _record_slack_history(question, channel, thread_ts, source, answer=None):
    """Store the exchange already read and announced. A missing table or database
    must not swallow the spoken answer. Timeout rows are 'expired' so a poller,
    if one is ever started again, will not treat them as still waiting."""
    try:
        import slack_inbox
        with slack_inbox._connect() as conn, conn.cursor() as cur:
            if answer:
                cur.execute(
                    "INSERT INTO slack_inbox (question, channel, thread_ts, source, status, "
                    "answer, answered_at, read_at, announced_at, last_checked) "
                    "VALUES (%s, %s, %s, %s, 'answered', %s, now(), now(), now(), now())",
                    (question, channel, thread_ts, source, answer))
            else:
                cur.execute(
                    "INSERT INTO slack_inbox (question, channel, thread_ts, source, status, "
                    "read_at, announced_at, last_checked) "
                    "VALUES (%s, %s, %s, %s, 'expired', now(), now(), now())",
                    (question, channel, thread_ts, source))
            conn.commit()
    except Exception as e:                                   # noqa: BLE001
        _log({"event": "slack_history_failed", "error": str(e)})


def _slack_speech(reply):
    speech = [HOLDING_LINE, "Grok said:"]
    speech += ask_headless.text_to_sentences(reply)
    return speech


def _slack_ask(s, question, with_ctx, auto=False, on_hold=None):
    """Post to Slack and block until that thread replies. Same turn speaks it.

    `on_hold`, when given, is called with the holding line after the post
    succeeds and before the wait, so a streaming client can say it immediately.
    The returned speech still starts with that line for callers that do not stream.
    """
    import slack_bridge
    body = question
    if with_ctx:
        context, _label = headless().personal_context(question)
        if context:
            body += "\n\n---\nPersonal context for this question only:\n" + context
    body = (body or "")[:39000]
    source = "albert-auto" if auto else "albert"
    try:
        channel, ts, own = slack_bridge.post(body)
    except slack_bridge.SlackError as e:
        return {"kind": "error", "speech": [str(e)], "display_text": str(e)}
    if on_hold:
        on_hold(HOLDING_LINE)
    try:
        # exchange() is post + this wait. Split so the inbox row keeps thread_ts.
        # own is the bot user; a reply from the user's account still counts.
        reply = slack_bridge.wait_for_next(channel, ts, own)
    except slack_bridge.SlackError as e:
        if "No reply in the thread" in str(e):
            _record_slack_history(body, channel, ts, source, answer=None)
            return {"kind": "slack_timeout", "posted": True,
                    "speech": [HOLDING_LINE, _TIMEOUT_LINE], "display_text": _TIMEOUT_LINE}
        return {"kind": "error", "posted": True, "speech": [str(e)], "display_text": str(e)}
    _record_slack_history(body, channel, ts, source, answer=reply)
    _remember_qa(s, question, reply)
    return {"kind": "slack_answer", "posted": True, "speech": _slack_speech(reply),
            "display_text": reply}



# QUEUE-FLOW (disabled 2026-09-25): queued/asynchronous Grok answers.
# Search this tag to re-enable. The block below is the old inbox:
# announcing later, play / any-answers / clear / email / wait / play-queue,
# and the 'Grok answered...' notice appended to the next reply.
# # ------------------------------------------------------------------ Grok-on-Slack inbox
# _INBOX_PLAY = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?play[.!]?\s*$", re.I)
# _INBOX_WAIT = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?wait[.!]?\s*$", re.I)
# _INBOX_EMAIL = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?e-?mail[.!]?\s*$", re.I)
# _INBOX_CLEAR = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?(?:clear\s+the\s+q(?:ueue)?|clear\s+q)[.!]?\s*$", re.I)
# _MUTE = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s+)?mute(?:\s+albert)?[.!]?\s*$", re.I)
# _UNMUTE = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s+)?unmute(?:\s+albert)?[.!]?\s*$", re.I)
# _PLAY_QUEUE = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?play\s+(?:the\s+)?queue[.!]?\s*$", re.I)
# _SAVE_DB = re.compile(
#     r"^\s*(?:(?:hey|hi|ok|okay)[\s,]*)?(?:albert[,.]?\s*)?save(?:\s+(?:this|that|it))?\s+to\s+(?:the\s+)?database[.!]?\s*$", re.I)
# _QUEUE_YES = re.compile(r"^\s*(?:yes|yeah|yep|continue|go on|next)[.!]?\s*$", re.I)
# _QUEUE_STOP = re.compile(r"^\s*(?:stop|no|cancel)[.!]?\s*$", re.I)
# _INBOX_AGAIN = re.compile(
#     r"^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:read|say|tell me) (?:that|it) again\b", re.I)
# _INBOX_READ = re.compile(
#     r"^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:please\s+)?"
#     r"(?:(?:tell|give|read)(?: me)?|what(?:'s| is| was)|play)\s+(?:me\s+)?(?:the\s+|that\s+|grok'?s\s+)?"
#     r"(?:(?P<topic>[\w' -]{2,40}?)\s+)?(?:answer|reply|response)s?"
#     r"(?:\s+(?:from|by)\s+grok)?(?:\s+please)?[.!?]?\s*$"
#     r"|^\s*(?:(?:hey|ok|okay)?[\s,]*albert[,.]?\s*)?(?:read it|what did grok (?:say|answer))\b", re.I)
# _INBOX_ANY = re.compile(
#     r"\b(?:any (?:answers?|replies|news|word) (?:from|back from|yet from) grok|did grok answer|"
#     r"(?:anything|what'?s) in (?:my |the )?(?:grok |slack )?inbox|any (?:grok|slack) answers?)\b", re.I)
# _INBOX_WAITING = re.compile(
#     r"\b(?:what(?:'s| is| am i) (?:still )?waiting (?:on|for) grok|what'?s still waiting|"
#     r"what (?:questions )?(?:are|is) (?:still )?waiting)\b", re.I)
# _TOPIC_STOP = {"the", "a", "an", "my", "your", "about", "to", "that", "this", "grok", "slack",
#                "question", "answer", "reply", "response", "last", "latest", "new", "first"}
#
#
# def _slack_ask(s, question, with_ctx, auto=False):
#     """Post to Slack and return at once; the answer arrives in the inbox."""
#     import slack_bridge
#     import slack_inbox
#     body = question
#     if with_ctx:
#         context, _label = headless().personal_context(question)
#         if context:
#             body += "\n\n---\nPersonal context for this question only:\n" + context
#     try:
#         slack_inbox.ask(body[:39000], source="albert-auto" if auto else "albert")
#     except slack_inbox.InboxFull as e:
#         return {"kind": "slack_full", "speech": [f"{e} Ask again when one comes back."]}
#     except slack_bridge.SlackError as e:
#         return {"kind": "error", "speech": [str(e)]}
#     if auto:
#         said = "Asking Grok."
#     else:
#         said = "Asking Grok on Slack. I'll tell you when the answer comes."
#     return {"kind": "slack_pending", "speech": [said]}
#
#
# def _remember_qa(s, question, answer):
#     if question and answer:
#         s["last_qa"] = {"question": question, "answer": answer}
#
#
# def _play_queue_one(s):
#     """Speak the newest stored answer, delete it, then ask to continue."""
#     import slack_inbox
#     row = slack_inbox.newest_answer()
#     if not row:
#         s["pending"] = None
#         return "The queue is empty.", ["The queue is empty."], "slack_inbox"
#     slack_inbox.delete_answer(row["inbox_id"])
#     _remember_qa(s, row["question"], row["answer"])
#     speech = [f"On {slack_inbox.topic(row['question'], 10)}. Grok said:"]
#     speech += ask_headless.text_to_sentences(row["answer"])
#     if slack_inbox.newest_answer():
#         s["pending"] = "play_queue"
#         speech.append("Continue?")
#     else:
#         s["pending"] = None
#         speech.append("That's the last one.")
#     return row["answer"], speech, "slack_answer"
#
#
# def _save_last_qa(s):
#     qa = s.get("last_qa")
#     if not qa or not qa.get("question") or not qa.get("answer"):
#         msg = "There's no answer to save."
#         return msg, [msg], "slack_inbox"
#     summary = qa["answer"].strip().split("\n", 1)[0][:160] or "Answer from Grok"
#     try:
#         headless().eng.save_entry(qa["question"], "answer", summary, "grokslack",
#                                   answer_text=qa["answer"], sensitive=True)
#     except Exception as e:
#         msg = f"I couldn't save it. {e}"
#         return msg, [msg], "error"
#     msg = "Saved to the database."
#     return msg, [msg], "saved"
#
#
# def _inbox_turn(s, text):
#     """'Tell me the answer' / 'any answers from Grok' / 'read that again'.
#     Returns (display, speech, kind) or None."""
#     import slack_inbox
#     if _PLAY_QUEUE.search(text):
#         return _play_queue_one(s)
#     if _SAVE_DB.search(text):
#         return _save_last_qa(s)
#     if _INBOX_WAIT.search(text):
#         rows = slack_inbox.waiting()
#         if not rows:
#             msg = "Nothing is waiting on Grok."
#             return msg, [msg], "slack_waiting"
#         msg = "Mike off."
#         return msg, [msg], "slack_hold"
#     if _INBOX_CLEAR.search(text):
#         n = slack_inbox.clear_answers()
#         s.pop("inbox_last", None)
#         msg = (f"Cleared {n} answer{'' if n == 1 else 's'}." if n
#                else "The queue was already empty.")
#         return msg, [msg], "slack_cleared"
#     if _INBOX_EMAIL.search(text):
#         rows = slack_inbox.answered()
#         if not rows:
#             msg = "There are no answers to email."
#             return msg, [msg], "slack_inbox"
#         try:
#             to = slack_inbox.send_answers(rows)
#         except slack_inbox.InboxError as e:
#             return str(e), [str(e)], "error"
#         msg = (f"Emailed {len(rows)} answer{'' if len(rows) == 1 else 's'} to {to}. "
#                "They're still in the queue. Say play to hear them.")
#         return msg, [msg], "slack_emailed"
#     if _INBOX_PLAY.search(text):
#         unread = slack_inbox.unread()
#         row = unread[-1] if unread else (slack_inbox.get(s["inbox_last"]) if s.get("inbox_last") else None)
#         if not row or not row.get("answer"):
#             msg = "Nothing from Grok to play."
#             return msg, [msg], "slack_inbox"
#         slack_inbox.mark_read(row["inbox_id"])
#         s["inbox_last"] = row["inbox_id"]
#         _remember_qa(s, row.get("question"), row.get("answer"))
#         speech = [f"On {slack_inbox.topic(row['question'], 10)}. Grok said:"]
#         speech += ask_headless.text_to_sentences(row["answer"])
#         left = len(unread) - (1 if unread and row["inbox_id"] == unread[-1]["inbox_id"] else 0)
#         if left > 0:
#             speech.append(f"{left} more answer{'' if left == 1 else 's'} waiting. Say play.")
#         return row["answer"], speech, "slack_answer"
#     if _INBOX_AGAIN.search(text) and s.get("inbox_last"):
#         row = slack_inbox.get(s["inbox_last"])
#         if row and row.get("answer"):
#             return row["answer"], [f"Grok said:"] + ask_headless.text_to_sentences(row["answer"]), "slack_answer"
#     if _INBOX_WAITING.search(text):
#         rows = slack_inbox.waiting()
#         if not rows:
#             return "Nothing is waiting on Grok.", ["Nothing is waiting on Grok."], "slack_waiting"
#         speech = [f"{len(rows)} question{'' if len(rows) == 1 else 's'} waiting on Grok."]
#         speech += [slack_inbox.topic(r["question"], 10) + "." for r in rows]
#         return " ".join(speech), speech, "slack_waiting"
#     if _INBOX_ANY.search(text):
#         unread, waiting = slack_inbox.unread(), slack_inbox.waiting()
#         if not unread:
#             msg = (f"No answers yet. {len(waiting)} still waiting." if waiting
#                    else "No answers from Grok, and nothing waiting.")
#             return msg, [msg], "slack_inbox"
#         speech = [f"{len(unread)} answer{'' if len(unread) == 1 else 's'} from Grok."]
#         speech += [slack_inbox.topic(r["question"], 10) + "." for r in unread]
#         speech.append("Say tell me the answer.")
#         slack_inbox.mark_announced([r["inbox_id"] for r in unread])
#         return " ".join(speech), speech, "slack_inbox"
#     m = _INBOX_READ.search(text)
#     if not m:
#         return None
#     unread = slack_inbox.unread()
#     pool = unread or slack_inbox.recent_answered()
#     topic_words = [w for w in re.findall(r"[a-z']{3,}", (m.group("topic") or "").lower())
#                    if w not in _TOPIC_STOP]
#     row = None
#     if topic_words:
#         row = next((r for r in pool if any(w in r["question"].lower() for w in topic_words)), None)
#         if row is None:
#             return None                          # "what's the answer to life": a question, not the inbox
#     elif unread:
#         row = unread[-1]                         # the newest answer
#     if row is None:
#         if not slack_inbox.recent_answered(1):
#             return None
#         msg = "There's no new answer from Grok. Say read that again for the last one."
#         return msg, [msg], "slack_inbox"
#     slack_inbox.mark_read(row["inbox_id"])
#     s["inbox_last"] = row["inbox_id"]
#     speech = [f"On {slack_inbox.topic(row['question'], 10)}. Grok said:"]
#     speech += ask_headless.text_to_sentences(row["answer"])
#     left = len(unread) - (1 if row in unread else 0)
#     if left:
#         speech.append(f"{left} more answer{'' if left == 1 else 's'} waiting.")
#     return row["answer"], speech, "slack_answer"
#
#
# def _speak_arrived(s):
#     """The answers themselves, for when the microphone is open or Albert is
#     waiting. No 'say play'. Expired questions are reported in one line."""
#     import slack_inbox
#     speech, displays, ids = [], [], []
#     for r in slack_inbox.unannounced():
#         ids.append(r["inbox_id"])
#         if r["status"] != "answered":
#             speech.extend(slack_inbox.notice([r]))
#             continue
#         full = slack_inbox.get(r["inbox_id"]) or r
#         slack_inbox.mark_read(r["inbox_id"])
#         s["inbox_last"] = r["inbox_id"]
#         _remember_qa(s, full.get("question"), full.get("answer"))
#         speech.append(f"On {slack_inbox.topic(full.get('question') or '', 10)}. Grok said:")
#         speech.extend(ask_headless.text_to_sentences(full.get("answer") or ""))
#         displays.append(full.get("answer") or "")
#     slack_inbox.mark_announced(ids)
#     return speech, "\n".join(displays)
#
#
# def _inbox_notices():
#     """Sentences for answers not announced yet; marks them announced."""
#     try:
#         import slack_inbox
#         rows = slack_inbox.unannounced()
#         if not rows:
#             return []
#         slack_inbox.mark_announced([r["inbox_id"] for r in rows])
#         return slack_inbox.notice(rows)
#     except Exception:
#         return []
#

def _answer_pending(s, question, tools_called, timings):
    """Deterministic handling of the answers to questions *code* asked
    (which routine? add the exercise?). Returns a tool result or None to fall
    through to Qwen. The model is never asked to remember these."""
    pending = s.get("pending")
    t = time.perf_counter()
    out = None
    if pending == "routine":
        if _NOTE_CMD.search(question):
            s["pending"] = None                    # a new command, not an answer
            return None
        if _CANCEL.match(question):
            s["pending"] = None; s.pop("pending_set", None)
            out = {"cancelled": True, "speech": ["Okay, nothing logged."]}
        else:
            out = tool_start_workout(question)
            tools_called.append({"name": "start_workout", "args": {"routine": question}, "result": {k: v for k, v in out.items() if k != "speech"}})
            if out.get("unknown_routine"):
                s["pending"] = "routine"          # ask again
    elif pending == "add_exercise":
        parked = s.get("pending_set") or {}
        if _YES.match(question):
            out = tool_add_exercise(parked.get("exercise", ""))
            tools_called.append({"name": "add_exercise", "args": {"name": parked.get("exercise")}, "result": {k: v for k, v in out.items() if k != "speech"}})
        elif _CANCEL.match(question):
            s["pending"] = None; s.pop("pending_set", None)
            out = {"cancelled": True, "speech": ["Okay, nothing logged."]}
        else:
            s["pending"] = None                    # they said something else; let Qwen read it
    elif pending in ("note_title", "note_body"):
        out = _note_dictation(s, question)
        tools_called.append({"name": "note_dictation", "args": {"step": pending},
                             "result": {k: v for k, v in out.items() if k != "speech"}})
    elif pending == "note_collide":
        out = _note_collision_answer(s, question)
        tools_called.append({"name": "note_collision", "args": {"answer": question},
                             "result": {k: v for k, v in out.items() if k != "speech"}})
    elif pending == "note_alias":
        if re.fullmatch(r"\s*(?:cancel|never\s*mind|forget\s+it|stop)[.!]?\s*", question, re.I):
            s["pending"] = None
            s.pop("note_draft", None)
            out = {"cancelled": True, "speech": ["Okay, no change to the note."]}
        else:
            out = _save_alias(s, s.get("note_draft") or {}, question)
            tools_called.append({"name": "note_alias", "args": {"answer": question},
                                 "result": {"updated": out.get("updated", False)}})
    elif pending in ("note_name", "note_pick", "note_add"):
        if _NOTE_CANCEL.match(question) and pending != "note_add":
            s["pending"] = None
            s.pop("note_draft", None)
            out = {"cancelled": True, "speech": ["Okay, no change to the note."]}
        elif pending == "note_add" and re.fullmatch(r"\s*(?:cancel|never\s*mind|forget\s+it)[.!]?\s*", question, re.I):
            s["pending"] = None
            s.pop("note_draft", None)
            out = {"cancelled": True, "speech": ["Okay, no change to the note."]}
        else:
            out = _note_update_answer(s, question)
            tools_called.append({"name": "update_note_step", "args": {"step": pending, "answer": question},
                                 "result": {"updated": out.get("updated", False)}})
    elif pending == "drug":
        listed = _command_list(question)
        if listed:
            out = {"needs_drug": True, "speech": listed}
        elif _DRUG_CANCEL.match(question):
            s["pending"] = None
            s.pop("drug_draft", None)
            out = {"cancelled": True, "speech": ["Okay, I didn't add a drug."]}
        else:
            out = _drug_answer(s, question)
            tools_called.append({"name": "add_drug", "args": {"answer": question}, "result": {"saved": out.get("saved", False)}})
    if out is not None:
        timings["tools"] = round((time.perf_counter() - t) * 1000)
    return out


def _ollama():
    from ollama import Client
    return Client(host=CFG["ollama"])


_SCHEMA_READY = False


def _ensure_persona_db():
    """albert_lines + albert_last. Same statements as migrate_add_albert_lines.sql."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS albert_lines (
            id serial PRIMARY KEY,
            created_at timestamptz NOT NULL DEFAULT now(),
            user_text text NOT NULL,
            reply text NOT NULL)""")
        cur.execute("CREATE INDEX IF NOT EXISTS albert_lines_created_idx ON albert_lines (created_at DESC)")
        cur.execute("""CREATE TABLE IF NOT EXISTS albert_last (
            singleton int PRIMARY KEY DEFAULT 1,
            at timestamptz NOT NULL,
            CONSTRAINT albert_last_one CHECK (singleton = 1))""")
        conn.commit()
    _SCHEMA_READY = True


def recent_lines(n=15):
    """The last small-talk replies, newest first. Empty if the database is down."""
    try:
        _ensure_persona_db()
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT reply FROM albert_lines ORDER BY created_at DESC LIMIT %s", (n,))
            return [r["reply"] for r in cur.fetchall()]
    except Exception as e:                                    # noqa: BLE001
        _log({"event": "albert_lines_read_failed", "error": str(e)[:200]})
        return []


def minutes_since_last():
    """Minutes since Albert last spoke, or None on the first turn of the day
    (Manila) and when the time cannot be read."""
    try:
        _ensure_persona_db()
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT at FROM albert_last WHERE singleton = 1")
            row = cur.fetchone()
        if not row or row.get("at") is None:
            return None
        now = datetime.datetime.now(MANILA)
        last = row["at"]
        if last.tzinfo is None:
            last = last.replace(tzinfo=datetime.timezone.utc)
        last = last.astimezone(MANILA)
        if last.date() != now.date():
            return None
        return max(0, int((now - last).total_seconds() // 60))
    except Exception as e:                                    # noqa: BLE001
        _log({"event": "albert_last_read_failed", "error": str(e)[:200]})
        return None


def _touch_spoken():
    try:
        _ensure_persona_db()
        with connect() as conn, conn.cursor() as cur:
            cur.execute("""INSERT INTO albert_last (singleton, at) VALUES (1, now())
                           ON CONFLICT (singleton) DO UPDATE SET at = EXCLUDED.at""")
            conn.commit()
    except Exception:                                         # noqa: BLE001
        pass


def should_store_line(tools_called, reply):
    """Pure small talk only: no tool call, and a short reply. Phone numbers
    and lab values stay out of the anti-repetition list."""
    if tools_called:
        return False
    words = (reply or "").split()
    return 0 < len(words) <= 20


def remember_small_talk(user_text, reply):
    if not should_store_line([], reply):
        return
    try:
        _ensure_persona_db()
        with connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO albert_lines (user_text, reply) VALUES (%s, %s)",
                        (user_text or "", reply))
            conn.commit()
    except Exception as e:                                    # noqa: BLE001
        _log({"event": "albert_lines_write_failed", "error": str(e)[:200]})


def context_block(session):
    """Per-turn facts. They belong on the new user message, not in the system
    prompt. `session` is unused today; the gap lives in the database so it
    survives the five-minute session expiry."""
    del session
    now = datetime.datetime.now(MANILA)
    # Windows strftime does not support the Unix no-padding modifiers.
    parts = [f"Local time: {now:%A %B} {now.day}, {now.hour % 12 or 12}:{now:%M %p}."]
    gap = minutes_since_last()
    if gap is not None:
        parts.append(f"Minutes since last conversation: {gap}.")
    lines = recent_lines(15)
    if lines:
        parts.append("Your recent small-talk lines (do not reuse their wording): " + " | ".join(lines))
    return "[context] " + " ".join(parts)


# A sentence that is Qwen offering the Slack push. The system asks that
# question itself ("Push it, sir?"); a second offer is cut out.
_PUSH_OFFER = re.compile(
    r"\b(?:push (?:it|this|that)(?:\s+to\b)?|"
    r"(?:want|like) me to (?:push|send|ask grok)|"
    r"shall I (?:push|send)|"
    r"(?:send|forward) (?:it|this|that) to (?:grok|slack)|"
    r"I can (?:push it|ask grok|send (?:it|this) to (?:grok|slack)))\b",
    re.I)


def strip_push_offer(text):
    """Drop sentences where Qwen offers to push. Empty if that was the whole reply."""
    parts = speech_normalize.split_sentences(text or "")
    if not parts:
        parts = [text] if text else []
    kept = [p for p in parts if p and not _PUSH_OFFER.search(p)]
    if len(kept) == len(parts):
        return (text or "").strip()
    return " ".join(kept).strip()


def run_tool_loop(session, text, tools_called, timings):
    """Qwen picks tools; a tool that returns `speech` ends the turn verbatim.

    The system prompt and tools are byte-identical across turns. The clock,
    the gap since Albert last spoke, and his recent small-talk lines ride in
    the new user message only, and that message is what later turns keep."""
    # Fast-path answers stay out of this history. "I don't have a verified
    # answer…" in the transcript taught Qwen to imitate it instead of calling
    # a tool. `qwen` is only what this loop itself said.
    history = list(session.get("qwen") or [])
    user_msg = {"role": "user", "content": f"{context_block(session)}\n\n{text}"}
    messages = [{"role": "system", "content": system_prompt()}] + history + [user_msg]
    client = _ollama()
    llm_ms = tools_ms = 0.0
    final_speech = None
    prompt_evals = []
    for _ in range(4):
        t = time.perf_counter()
        resp = client.chat(model=CFG["model"], messages=messages, tools=TOOLS,
                           think=False, options={"temperature": VOICE_TEMPERATURE})
        llm_ms += (time.perf_counter() - t) * 1000
        pec = getattr(resp, "prompt_eval_count", None)
        if pec is not None:
            prompt_evals.append(pec)
            _log({"event": "ollama", "prompt_eval_count": pec,
                  "eval_count": getattr(resp, "eval_count", None)})
        msg = resp.message
        messages.append(msg)
        if not msg.tool_calls:
            timings["llm"] = round(llm_ms); timings["tools"] = round(tools_ms)
            if prompt_evals:
                timings["prompt_eval_count"] = prompt_evals[-1]
            said = strip_push_offer((msg.content or "").strip()) or "All right, sir."
            _qwen_remember(session, history, user_msg, said)
            return said, False
        for call in msg.tool_calls:
            name = call.function.name
            args = dict(call.function.arguments or {})
            fn = DISPATCH.get(name)
            t = time.perf_counter()
            try:
                result = fn(**args) if fn else {"error": f"unknown tool {name}"}
            except TypeError as e:
                result = {"error": f"bad arguments: {e}"}
            except Exception as e:                            # noqa: BLE001
                result = {"error": str(e)}
            tools_ms += (time.perf_counter() - t) * 1000
            tools_called.append({"name": name, "args": args,
                                 "result": {k: v for k, v in result.items() if k not in ("speech", "display_text")}})
            if result.get("speech"):
                final_speech = result
            messages.append({"role": "tool", "tool_name": name,
                             "content": json.dumps(result, default=str)})
        if final_speech is not None:
            timings["llm"] = round(llm_ms); timings["tools"] = round(tools_ms)
            if prompt_evals:
                timings["prompt_eval_count"] = prompt_evals[-1]
            spoken = final_speech.get("display_text") or " ".join(final_speech.get("speech") or [])
            _qwen_remember(session, history, user_msg, spoken)
            return final_speech, True
    timings["llm"] = round(llm_ms); timings["tools"] = round(tools_ms)
    if prompt_evals:
        timings["prompt_eval_count"] = prompt_evals[-1]
    said = "Sorry, I couldn't finish that."
    _qwen_remember(session, history, user_msg, said)
    return said, False


def _qwen_remember(session, history, user_msg, assistant_text):
    """Append this turn exactly as sent, so the next call's prefix matches."""
    session["qwen"] = (history + [user_msg, {"role": "assistant", "content": assistant_text or ""}])[-8:]


# "Use Local ..." / "Local database ..." / "Ask local ...": the Local button by
# voice. Leading filler and the name are allowed ("Okay Albert, use local: ...");
# STT variants "use the local", "local data base", "local DB", and for the
# local word itself "locale", "lokal", "low call", "lo cal" ("ask locale ...",
# "ask low call ..."). Never goes to the cloud, whatever it finds (or doesn't):
# nothing found -> "Failed." and back to listening (no Push? prompt).
_LOCAL_WORD = r"(?:local|locale|locals|lokal|low[\s-]*call|lo[\s-]*cal)"
_USE_LOCAL = re.compile(
    r"^[\s,.:;!?-]*(?:(?:hey|hi|ok|okay|um+|uh+|so|please)\b[\s,.:;!?-]*)*"
    rf"(?:{re.escape(NAME)}\b[\s,.:;!?-]*)?(?:please\b[\s,.:;!?-]*)?"
    r"(?:(?:use|ask(?:ed|ing)?)[\s,.:;-]*(?:the\s+)?" + _LOCAL_WORD
    + r"(?:[\s-]*(?:data[\s-]*base|db|data|search))?"
    r"|(?:the\s+)?local[\s-]*(?:data[\s-]*base|db))\b[\s,.:;!?-]*", re.I)

# "Push it, sir?" (personality_spec.md §2; was the one-word "Push?", which
# Kokoro rendered "Pushee"). A plain question (no Use Local / Ask Grok / Ask
# Anthropic prefix) goes to the local stores first (Headless.albert). When that
# finds nothing -- kind "declined": no title-matched note, no cache entry at or
# above ALBERT_MIN_SIM that answers, no strong note body/meaning match (a
# failed search counts as nothing) -- Albert asks "Push it, sir?" instead of
# sending it to Grok on his own. Yes -> Grok on the xAI API, the same ask as
# "Go to Grok" (web and X search). The question only: notes and labs stay here,
# as they did when this posted to Slack. No -> "OK." and listen again.
# Unclear -> ask once more; unclear again or silence (the page's PUSH_MS timer
# sends "no") -> no. A clear yes/no counts however late it comes; an unclear
# reply after PUSH_TTL_S is a new question. A new command instead of an
# answer (Ask Grok..., Use local..., goodbye) drops the prompt and runs. The
# page's Settings box off (push_ask=0) sends that miss to Grok at once.
# Fixed string, not written by Qwen: a control prompt has to be instant.
PUSH_PROMPT = "Push it? A) Grok or B) Qwen"
PUSH_NO_LINE = "OK."
LOCAL_FAILED = "Failed."
PUSH_TTL_S = int(os.environ.get("ALBERT_PUSH_TTL_S", "120"))
PUSH_TIMEOUT_MS = int(os.environ.get("ALBERT_PUSH_TIMEOUT_MS", "9000"))
# A voiceprint needs more than a second of speech; "yes" scores 0.2-0.4 even
# from the user. A reply this short to a question Albert just asked is let through.
SHORT_REPLY_S = float(os.environ.get("ALBERT_SHORT_REPLY_S", "1.5"))
_PUSH_MAX_WORDS = 8
_PUSH_FILLER = re.compile(r"^(?:(?:um+|uh+|hmm+|mm+|oh|ah|well|hey|albert|sir)\b\s*)+", re.I)
_PUSH_TAIL = re.compile(r"(?:\s+(?:please|albert|sir|thanks|thank\s+you|then|now|do\s+it))+$", re.I)
# First word(s) decide; "no, push it" is a no. Whisper hears "no" as "know".
_PUSH_NO = re.compile(
    r"^(?:no+|nope|nah|naw|know|noh|not|don'?t|do\s+not|cancel(?:led)?|never\s*mind|nevermind|"
    r"skip|forget\s+(?:it|that)|negative|stop)\b", re.I)
# Choice A / Grok (including common Whisper mishearings of Grok).
_PUSH_GROK_LETTER = re.compile(
    r"^(?:(?:(?:push|send)(?:\s+it)?\s+(?:to\s+)?|(?:pick|choose|use|try|go\s+with|ask)\s+)?(?:option|choice|letter)\s+|"
    r"(?:(?:push|send)(?:\s+it)?\s+(?:to\s+)?|(?:pick|choose|use|try|go\s+with)\s+))?a$", re.I)
_PUSH_GROK_WORD = re.compile(
    r"\b(?:grok|grock|groc|grog|crock|croc|rock|brock|grawk|gronk)\b", re.I)
# Choice B / Qwen (including common Whisper mishearings of B and Qwen).
_PUSH_QWEN_LETTER = re.compile(
    r"^(?:(?:(?:push|send)(?:\s+it)?\s+(?:to\s+)?|(?:pick|choose|use|try|go\s+with|ask)\s+)?(?:option|choice|letter)\s+|"
    r"(?:(?:push|send)(?:\s+it)?\s+(?:to\s+)?|(?:pick|choose|use|try|go\s+with)\s+))?(?:b|be|bee)$", re.I)
_PUSH_QWEN_WORD = re.compile(
    r"\b(?:qwen|quinn|quin|kwen|kwin|gwen|gwyn|queen|cuen|kuen|quen|quenn|cwen|q\s+win|q\s+when)\b", re.I)
# Thanks, greetings, goodnight: Qwen writes these. They are not database
# questions, and they must not fall through to "Push it, sir?".
_SMALL_TALK = re.compile(
    r"^\s*(?:(?:hey|hi|hello|ok|okay)\b[\s,]*)?(?:albert\b[\s,]*)?"
    r"(?:thanks(?:\s+you)?|thank\s+you(?:\s+very\s+much)?|"
    r"good\s+(?:morning|afternoon|evening|night|day)|goodnight|"
    r"hello|hi|hey|"
    r"how\s+are\s+you(?:\s+doing)?(?:\s+(?:today|tonight|this\s+(?:morning|afternoon|evening)))?|"
    r"how(?:'s|s|\s+is)\s+it\s+going|how(?:'s|s|\s+is)\s+your\s+(?:day|evening|night)|"
    r"what\s+time\s+is\s+it|what(?:'s|s|\s+is)\s+the\s+time|"
    r"what\s+day\s+is\s+(?:it(?:\s+today)?|today)|what(?:'s|s|\s+is)\s+(?:the|today'?s)\s+date|"
    r"nice\s+to\s+(?:see|hear|talk\s+to)\s+you|"
    r"i\s+appreciate\s+(?:it|that|you))"
    r"(?:[\s,]+(?:albert|sir|boss|very\s+much|so\s+much))*[.!?]*\s*$",
    re.I)


def classify_push_reply(text):
    """'grok' | 'qwen' | 'no' | None (unclear) for "Push it? A) Grok or B) Qwen"."""
    t = (text or "").strip().lower().replace("\u2019", "'")
    t = re.sub(r"[\"\u201c\u201d]", "", t)
    t = re.sub(r"[.!?;:,()\u2014\u2013-]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = _PUSH_FILLER.sub("", t).strip()
    t = _PUSH_TAIL.sub("", t).strip()
    if not t or len(t.split()) > _PUSH_MAX_WORDS:
        return None
    if _PUSH_NO.match(t):
        return "no"
    m = re.match(r"^(?:ok|okay|yes|yeah|yea|yep|yup|sure|alright|all\s+right)\s+(.+)$", t)
    if m:
        inner = classify_push_reply(m.group(1))     # "okay grok" / "yes, B" / "sure, push to Qwen"
        if inner:
            return inner
    has_grok = bool(_PUSH_GROK_LETTER.match(t) or _PUSH_GROK_WORD.search(t))
    has_qwen = bool(_PUSH_QWEN_LETTER.match(t) or _PUSH_QWEN_WORD.search(t))
    if has_grok and has_qwen:
        return None
    if has_grok:
        return "grok"
    if has_qwen:
        return "qwen"
    return None


def _clear_push(s):
    if s.get("pending") == "push":
        s["pending"] = None
    s.pop("push", None)


def _ask_push(s, question, tools_called, timings, t0, raw_text, retry=False):
    display = (PUSH_PROMPT + " (say A for Grok, B for Qwen, or no)") if retry else ("Nothing found locally. " + PUSH_PROMPT)
    rec = _reply(display, [PUSH_PROMPT], "albert", False, tools_called, timings, t0, s, raw_text, kind="push_ask")
    rec["push"] = {"question": question, "retry": retry, "timeout_ms": PUSH_TIMEOUT_MS}
    return rec


def _solve(text, raw_text):
    """spoken_math on the numbers as said, then as cleaned up. Joining digit
    runs is for dictated codes: "add 1, 2, 3 and 4" is not 123 plus 4."""
    as_said = split_do_it(speech_normalize.normalize_input(raw_text or "", digit_runs=False))[0]
    return spoken_math.answer(as_said) or spoken_math.answer(text)


def _push_reply_turn(s, text, tools_called, timings, t0, raw_text, on_hold=None):
    """The answer to "Push it, sir?". None: not an answer (prompt dropped), route it normally.

    on_hold is unused. A yes goes to the xAI API, which has no Slack holding line.
    """
    p = s.get("push") or {}
    q = p.get("question")
    verdict = classify_push_reply(text)
    expired = time.time() - p.get("asked", 0) > PUSH_TTL_S
    if not q or (expired and verdict is None):
        _clear_push(s)
        return None                                   # stale prompt: this is a new question
    if verdict is None:
        backend = ask_headless.route(text)[0]
        if (backend != "albert" or _QUIT.match(text) or _BYE.match(text) or _ALBERT_END.match(text)
                or _SAVE_DB.search(text) or _solve(text, raw_text) or _is_note_command(text)):
            _clear_push(s)
            return None                               # a new command, not an answer
        if not p.get("tries"):
            p["tries"] = 1
            p["asked"] = time.time()
            tools_called.append({"name": "push_ask", "args": {"question": q, "reply": text, "retry": True}})
            return _ask_push(s, q, tools_called, timings, t0, raw_text, retry=True)
        verdict = "no"                                # unclear twice
    _clear_push(s)
    tools_called.append({"name": "push_reply", "args": {"question": q, "reply": text},
                         "result": {"push": verdict in ("grok", "qwen"), "target": verdict}})
    if verdict == "no":
        _remember(s, "user", text); _remember(s, "assistant", PUSH_NO_LINE)
        return _reply(PUSH_NO_LINE, [PUSH_NO_LINE], "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="push_no")
    if verdict == "qwen":
        r = _push_to_qwen(s, q, tools_called, timings)
        display = r.get("display_text") or (r["speech"][0] if r.get("speech") else "")
        _remember(s, "user", q); _remember(s, "assistant", (display or "")[:1000])
        rec = _reply(display, r["speech"], "qwen", r["verified"], tools_called, timings, t0, s, raw_text, kind=r["kind"])
        rec["pushed_question"] = q
        return rec
    r = _push_to_grok(s, q, tools_called)
    display = r.get("display_text") or (r["speech"][0] if r.get("speech") else "")
    _remember(s, "user", q); _remember(s, "assistant", (display or "")[:1000])
    rec = _reply(display, r["speech"], "grok", r["verified"], tools_called, timings, t0, s, raw_text, kind=r["kind"])
    rec["pushed_question"] = q
    return rec


def _push_to_qwen(s, question, tools_called, timings):
    """A local miss, answered directly by the local Qwen model (no cloud, no DB tools)."""
    s["route"] = "qwen"
    history = [m for m in s["messages"] if m["role"] in ("user", "assistant")][-6:]
    messages = [
        {
            "role": "system",
            "content": (
                f"You are {NAME}, a helpful, concise local assistant. "
                "Answer the user's question directly and clearly from your own knowledge. "
                "Keep the answer concise and suitable for being read aloud. "
                "Do not offer to push or send the question to Grok or Slack."
            ),
        },
        *history,
        {"role": "user", "content": question},
    ]
    t = time.perf_counter()
    resp = _ollama().chat(
        model=CFG["model"],
        messages=messages,
        think=False,
        options={"temperature": VOICE_TEMPERATURE},
    )
    timings["llm"] = round((time.perf_counter() - t) * 1000)
    pec = getattr(resp, "prompt_eval_count", None)
    if pec is not None:
        timings["prompt_eval_count"] = pec
        _log({"event": "ollama", "prompt_eval_count": pec,
              "eval_count": getattr(resp, "eval_count", None)})
    msg = resp.message
    display = strip_push_offer((getattr(msg, "content", None) or "").strip()) or "I don't have an answer for that, sir."
    speech = speech_normalize.split_sentences(display) or [display]
    tools_called.append({"name": "ask_qwen", "args": {"question": question, "model": CFG["model"], "pushed": True}})
    return {"display_text": display, "speech": speech, "verified": False, "kind": "qwen", "backend": "qwen"}


def _push_to_grok(s, question, tools_called, auto=False):
    """A local miss, sent to Grok on the xAI API.

    Same call as "Go to Grok" / "Ask Grok": ask_cloud(backend="grok"), which
    turns on web and X search. Personal context stays off. The question was a
    local one that missed, and the old Slack push posted the question only
    (with_ctx False): notes and labs leave the box only when the user says
    "about my labs" (or notes, stocks, ...). `auto` is the Settings box off,
    which sends without asking "Push it, sir?" first.
    """
    s["route"] = "grok"
    history = [m for m in s["messages"] if m["role"] in ("user", "assistant")]
    r = headless().ask_cloud(question, "grok", False, history, spoken=True)
    _remember_cloud(s, question, r)
    args = {"question": question, "with_context": False, "pushed": True}
    if auto:
        args["auto"] = True
    tools_called.append({"name": "ask_grok", "args": args})
    return r


LOCAL_SPEAK_MIN = 0.60            # a cached answer is read out only at/above this (Albert's floor)

# "..., do it." (2026-09-28): the user's go-now command, as the LAST words of an
# utterance. The page stops listening the moment the spotter hears it
# (/api/voice/peek) instead of waiting out the silence timeout, and the words
# are stripped here before anything else, so "Use local, how many orders are
# pending, do it" is a Local search for "how many orders are pending".
# Only a command suffix counts:
#   - never on a question: "How do I do it?" ends in '?';
#   - with no pause mark before it, a grammar word before "do it" means it is
#     part of the sentence ("I want to do it", "how do I do it", "can you do it");
#   - Whisper's mishearings ("due it", "dew it", "do eat", "duet") count only
#     after a pause mark (comma/period/dash) -- "sing a duet" is left alone;
#   - a bare "do it" is untouched: it answers a pending question (_YES).
# Allowed around it: "please / just / Albert / okay / go ahead and / let's"
# before, "now / right now / please / Albert / sir" after.
_DOIT_LEAD = r"(?:(?:ok(?:ay)?|albert|please|just|now|so|go\s+ahead\s+and|let'?s)[\s,]+)*"
_DOIT_TRAIL = r"(?:[\s,]+(?:right\s+now|now|please|albert|sir|already))*[\s.!]*$"
_DOIT_WEAK = r"due\s+it|dew\s+it|do\s+eat|do\s+et|duet"
_DO_IT_TAIL = re.compile(
    r"(?P<sep>[\s,.;:!\u2014\u2013-]*)(?<![A-Za-z0-9'])" + _DOIT_LEAD
    + r"(?:(?P<strong>do\s*it)|(?P<weak>" + _DOIT_WEAK + r"))" + _DOIT_TRAIL, re.I)
# The spotter hears only the last seconds, cut mid-sentence, from a small model:
# it also takes "to it" and needs no pause mark before a mishearing. A wrong
# "yes" there only ends listening early; the strip above still decides.
_DO_IT_PEEK = re.compile(
    r"(?P<sep>[\s,.;:!\u2014\u2013-]*)(?<![A-Za-z0-9'])" + _DOIT_LEAD
    + r"(?:(?P<strong>do\s*it)|(?P<weak>" + _DOIT_WEAK + r"|to\s+it))" + _DOIT_TRAIL, re.I)
_DOIT_GRAMMAR = frozenset("""to i you we they he she it can could would should will shall might may must
    did does do don't dont didn't doesn't won't can't cannot not never how why when where who what whether
    gonna wanna gotta and or but if that which i'll you'll we'll they'll i'd you'd we'd i'm""".split())
_DOIT_PAUSE = re.compile(r"[,.;:!\u2014\u2013-]")


def split_do_it(text, peek=False):
    """(text without a trailing "do it" command, True) -- or (text, False).
    peek=True is the spotter's looser test on the last seconds of audio; there
    a bare "do it" counts too (it is the end of a longer utterance, or a yes)."""
    t = (text or "").rstrip()
    if not t or t.endswith("?"):
        return text, False
    m = (_DO_IT_PEEK if peek else _DO_IT_TAIL).search(t)
    if not m:
        return text, False
    before = t[:m.start()]
    core = before.strip(" \t,.;:!\u2014\u2013-")
    if not core:
        return text, peek
    if not _DOIT_PAUSE.search(m.group("sep")):
        if m.group("weak") and not peek:
            return text, False
        words = re.findall(r"[A-Za-z']+", core)
        if words and words[-1].lower() in _DOIT_GRAMMAR:
            return text, False
    return before.rstrip(" \t,;:\u2014\u2013-"), True


def command_form(text):
    """Keyword-matching form of an utterance: trailing 'do it' stripped, then
    punctuation between words folded to spaces. Not for note or email bodies."""
    return speech_normalize.fold_command_punct(split_do_it(text or "")[0])


def _arg_after(raw, match, group=None):
    """Free-text argument from the original utterance after a folded match."""
    if not match:
        return ""
    if group and match.group(group) is not None:
        return speech_normalize.command_span(raw, match.start(group), match.end(group)).strip()
    return speech_normalize.command_remainder(raw, match.end()).strip()


def _first_sentences(text, n=2, limit=320):
    parts = ask_headless.text_to_sentences(text or "")
    out = " ".join(parts[:n]).strip()
    return out if len(out) <= limit else out[:limit].rsplit(" ", 1)[0] + "…"


def _local_speech(q, found):
    """Templated spoken line for a local lookup (no model). Top match first,
    in Albert's source order (2026-11-25): a note whose title or alternate
    title matches the question, else a strong saved data query, else a close
    note, else a strong stored AI answer; then how much else is on screen."""
    if found.get("purchasing"):
        return found["purchasing"]["speech"], True          # a Purchasing question: that is the answer
    c, n = found["candidates"], found["note_hits"]
    v, l = found["conv_hits"], found["lab_hits"]
    total = len(c) + len(n) + len(v) + len(l)
    if not total:
        return LOCAL_FAILED, False
    lead, verified = "", False
    titled = [h for h in n if ask_headless._note_title_match(h, q)]
    strong = [x for x in c if float(x["sim"]) >= LOCAL_SPEAK_MIN]
    top_sql = next((x for x in strong if x["entry_type"] != "answer"), None)
    top_ans = next((x for x in strong if x["entry_type"] == "answer"), None)
    close = [h for h in n if float(h.get("sim", 0)) >= ask_headless.NOTE_MIN_SIM]
    note = titled[0] if titled else (None if top_sql else (close[0] if close else None))
    top = None if note is not None else (top_sql or top_ans)
    if note is not None:
        title = (note.get("title") or "").strip()
        if ask_headless.PRIVATE_TITLE.search(title):
            lead = f"Your note {title} matches. It's private, so it's on screen only."
        else:
            body = _first_sentences(note.get("body"))
            lead = f"From your note {title}: {body}" if body else f"You have a note titled {title}."
        verified = True
    elif top is not None:
        if top["entry_type"] == "answer":
            lead = "From your saved answers: " + _first_sentences(top.get("answer_text"))
            if top.get("sensitive"):
                lead += " That one is marked time-sensitive."
        else:
            lead = f"The best match is a saved query: {top.get('summary') or top.get('question')}. Tap Use to run it."
        verified = True
    counts = []
    for k, one in ((c, "cache match"), (n, "note"), (v, "conversation"), (l, "lab report")):
        if k:
            counts.append(f"{len(k)} {one}{'' if len(k) == 1 else ('es' if one.endswith('ch') else 's')}")
    tally = counts[0] if len(counts) == 1 else ", ".join(counts[:-1]) + " and " + counts[-1]
    tail = f"I found {tally} in the local database. They're on screen."
    return (lead + " " + tail).strip(), verified


# Saved conversations always come back top-5 with no floor (a question about
# Mars still "matches" at 0.3-0.4), so for Ask/Use Local a hit has to be close
# to count as found. Weaker hits stay on screen; "Failed." is what is said.
LOCAL_HIT_MIN = float(os.environ.get("ALBERT_LOCAL_HIT_MIN", "0.45"))


def local_failed(found, question=""):
    """True when a Use Local / Ask local search found nothing worth saying.
    Found = a Purchasing answer, OR any query-cache candidate (already at or
    above Ask's MIN_SIM), OR a note whose title matches the question or whose
    similarity is >= NOTE_MIN_SIM, OR a saved conversation / lab report at or
    above LOCAL_HIT_MIN. Anything else (including empty results) is a failure."""
    if found.get("purchasing") or found.get("candidates"):
        return False
    for n in found.get("note_hits") or []:
        if float(n.get("sim", 0)) >= ask_headless.NOTE_MIN_SIM or (
                question and ask_headless._note_title_match(n, question)):
            return False
    for k in ("conv_hits", "lab_hits"):
        if any(float(h.get("sim", 0)) >= LOCAL_HIT_MIN for h in found.get(k) or []):
            return False
    return True


# ------------------------------------------------------------------ full answer on the Ask screen
# Albert speaks a summary of a local-database answer; the whole result (every
# row, the full note / cached answer / conversation / lab values) is saved and
# opened on Ask at /ask/full/<id> (2026-10-20). "Show full answer" says where.
FULL_KINDS = {"note", "cache_answer", "cache_sql", "notes_list", "notes_upcoming", "portfolio",
              "drugs_taking", "local", "purchasing"}
_SHOW_FULL = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|albert|please|now|so)[\s,]+)*(?:show|give|open|pull\s+up|bring\s+up|display|let\s+me\s+see)"
    r"\s+(?:me\s+)?(?:the\s+|that\s+)?(?:(?:full|whole|entire|complete)\s+(?:answer|result|results|thing|list|table)"
    r"|everything|it\s+all|all\s+of\s+it)(?:\s+on\s+(?:the\s+)?ask(?:\s+screen)?)?[\s,]*(?:please|sir)?[\s.!?]*$", re.I)


def _attach_full(rec, s, question, summary, answer=None, found=None, source="albert"):
    """Save the whole local answer and point the reply at it on Ask."""
    import full_answers
    try:
        rid = full_answers.save(question, summary, source, answer=answer, found=found)
    except Exception as e:                                        # noqa: BLE001 -- the spoken answer still stands
        _log({"event": "full_answer_error", "error": str(e)})
        return rec
    rec["full_id"] = rid
    rec["full_url"] = "/ask/full/" + rid
    if s is not None:
        s["last_full"] = rid
    return rec


# Result cards (2026-10-26): a local answer also shows the Ask screen's cards
# right in Albert's answer area -- numbered conversations, notes, saved
# queries, lab reports, purchasing -- each with its own open link.
# "Open number 3" / "open conversation 3" / "open note 2" opens one.
CARD_KINDS = {"note", "cache_answer", "cache_sql", "drugs_taking"}
_CARD_ORD = {"one": 1, "first": 1, "two": 2, "second": 2, "three": 3, "third": 3, "four": 4, "fourth": 4,
        "five": 5, "fifth": 5, "six": 6, "sixth": 6, "seven": 7, "seventh": 7, "eight": 8, "eighth": 8,
        "nine": 9, "ninth": 9, "ten": 10, "tenth": 10}
_OPEN_CARD = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|albert|please|now|so)[\s,]+)*(?:open|show(?:\s+me)?|pull\s+up|bring\s+up|go\s+to|read)\s+(?:up\s+)?(?:the\s+)?"
    r"(?:(conversation|chat|thread|note|lab(?:\s+report)?|report|saved\s+query|query|cache(?:\s+match)?|result|match|card|item|number)\s+)?"
    r"(?:number\s+|#\s*)?(\d{1,2}|" + "|".join(_CARD_ORD) + r")(?:st|nd|rd|th)?(?:\s+one)?(?:\s+(?:conversation|chat|note|result|match))?"
    r"[\s,]*(?:please|sir)?[\s.!?]*$", re.I)


def _decorate_found(found, full_id=None):
    """Per-card open links (needs a request context; quietly skipped without)."""
    from urllib.parse import urlencode
    for h in found.get("note_hits") or []:
        h["url"] = _notes_url(h["note_id"]) if h.get("note_id") else None
    for h in found.get("conv_hits") or []:
        h["url"] = "/ask/conversation?" + urlencode({
            "source": h.get("source") or "", "cid": h.get("conversation_id") or "",
            "parent": h.get("parent_id") or "", "title": h.get("title") or "",
            "created": h.get("created_at") or "", "back": "voice"})
    for h in found.get("lab_hits") or []:
        h["url"] = "/labs/report/%s" % h["id"] if h.get("id") is not None else None
        try:
            import originals
            h["original_url"] = ("/original/lab/%s" % h["id"]) if h.get("id") is not None and originals.available("lab", h["id"]) else None
        except Exception:                       # noqa: BLE001
            h["original_url"] = None
    for h in found.get("candidates") or []:
        h["url"] = ("/ask/full/" + full_id) if full_id else None
    if found.get("purchasing"):
        found["purchasing"]["url"] = ("/ask/full/" + full_id) if full_id else "/purchasing/"
    return found


def _remember_cards(s, found, full_id=None):
    if s is None:
        return
    s["cards"] = {"at": time.time(), "full_id": full_id,
                  "conversation": [(h.get("url"), h.get("title")) for h in found.get("conv_hits") or []],
                  "note": [(h.get("url"), h.get("title")) for h in found.get("note_hits") or []],
                  "lab": [(h.get("url"), " ".join(x for x in (h.get("panel_category"), h.get("test_date")) if x))
                          for h in found.get("lab_hits") or []],
                  "query": [(h.get("url"), h.get("question")) for h in found.get("candidates") or []]}
    s.pop("notes_list", None)                    # the cards replace any list on screen
    s.pop("email", None)
    s.pop("labs_list", None)


def _local_cards(rec, s, question, found, answer=None, summary="", source="albert"):
    """Save the whole answer, add per-card links, put the cards on the reply."""
    _attach_full(rec, s, question, summary, answer=answer, found=found, source=source)
    _decorate_found(found, rec.get("full_id"))
    _remember_cards(s, found, rec.get("full_id"))
    return found


def _open_card_turn(s, m, tools_called, timings, t0, raw_text):
    cards = s.get("cards") or {}
    what = (m.group(1) or "").lower()
    n = m.group(2).lower()
    n = int(n) if n.isdigit() else _CARD_ORD[n]
    kind = ("note" if what == "note" else "lab" if what.startswith("lab") or what == "report"
            else "query" if what.startswith(("query", "saved", "cache")) else "conversation")
    if kind == "conversation" and what in ("", "number", "result", "match", "card", "item") \
            and not cards.get("conversation"):
        kind = next((k for k in ("note", "query", "lab") if cards.get(k)), "conversation")
    items = cards.get(kind) or []
    if not items:
        msg = "There are no results on screen to open, sir."
        return _reply(msg, [msg], "albert", True, tools_called, timings, t0, s, raw_text, kind="open_none")
    if not (1 <= n <= len(items)) or not items[n - 1][0]:
        msg = f"There {'is' if len(items) == 1 else 'are'} only {len(items)} {kind}{'' if len(items) == 1 else 's'} on screen."
        return _reply(msg, [msg], "albert", True, tools_called, timings, t0, s, raw_text, kind="open_none")
    url, title = items[n - 1]
    msg = f"Opening {kind} {n}" + (f", {title}." if title else ".")
    rec = _reply(msg, [msg], "albert", True, tools_called, timings, t0, s, raw_text, kind="open_card")
    rec["open_url"] = url
    rec["open_card"] = {"kind": kind, "n": n, "url": url, "title": title or ""}
    return rec


def _show_full_turn(s, tools_called, timings, t0, raw_text):
    rid = s.get("last_full")
    if not rid:
        msg = "There's no local answer to show yet, sir. Ask me something from your database first."
        return _reply(msg, [msg], "albert", True, tools_called, timings, t0, s, raw_text, kind="full_none")
    msg = "The full answer is on the Ask screen."
    rec = _reply(msg, [msg], "albert", True, tools_called, timings, t0, s, raw_text, kind="full_answer")
    rec["full_id"] = rid
    rec["full_url"] = "/ask/full/" + rid
    rec["open_url"] = rec["full_url"]
    return rec


def _local_turn(s, question, tools_called, timings, t0, raw_text):
    """The Local button's search, spoken. Local only: no Qwen, no Grok, no Slack."""
    s["route"] = "albert"                        # an unnamed follow-up must not stick to a cloud route
    if not question:
        msg = "What should I look up locally?"
        return _reply(msg, [msg], "local", True, tools_called, timings, t0, s, raw_text, kind="local_what")
    from blueprints import ask as ask_mod
    t = time.perf_counter()
    found = ask_mod.my_data_lookup(question)
    timings["tools"] = round((time.perf_counter() - t) * 1000)
    tools_called.append({"name": "local_search", "args": {"question": question},
                         "result": {k: len(found[k]) for k in ("candidates", "note_hits", "conv_hits", "lab_hits")}})
    said, verified = _local_speech(question, found)
    _remember(s, "user", question); _remember(s, "assistant", said[:1000])
    if local_failed(found, question):
        # Local only means local only: say so and listen again (no Push? prompt).
        rec = _reply("Failed. Nothing in the local database matched closely.", [LOCAL_FAILED], "local", False,
                     tools_called, timings, t0, s, raw_text, kind="local_failed")
    else:
        rec = _reply(said, [said], "local", verified, tools_called, timings, t0, s, raw_text, kind="local")
        _local_cards(rec, s, question, found, summary=said, source="albert_local")
    rec["local"] = {"question": question, "min_sim": ask_mod.MIN_SIM, **found,
                    "timings_ms": {"total": timings["tools"]}}
    return rec


# ------------------------------------------------------------------ daily news (2026-10-27)
# "Give me the news" / "Daily news" -> the latest Morning Digest (email from me
# to me). "Daily briefing" / "second briefing" -> secondary news briefing.
# Read one section per turn: "next" / "repeat" / "previous" / "stop" /
# "read the rest". Read-only (gmail_reader peeks; Slack reads only).
import news_reader                       # noqa: E402

NEWS_TTL_S = 1800
# Secondary briefing: neutral phrases, the configured briefing name, and an
# optional extra spoken trigger (ALBERT_BRIEFING_TRIGGER).
def _briefing_voice_pattern():
    names = ["daily briefing", "second briefing"]
    for extra in (news_reader.BRIEFING_NAME, news_reader.BRIEFING_TRIGGER):
        extra = (extra or "").strip().lower()
        if extra and extra not in names:
            names.append(extra)
    parts = [r"\s+".join(__import__("re").escape(w) for w in n.split()) for n in names]
    return r"(?:" + "|".join(parts) + r")(?:'s)?"
_BRIEFING = _briefing_voice_pattern()
_DIGEST = r"(?:the\s+|my\s+)?(?:morning\s+)?digest"
_NEWS_LEAD = (r"(?:(?:give|get|read|tell|play|show|bring)\s+(?:me\s+|us\s+)?|what'?s\s+|what\s+is\s+|let'?s\s+(?:hear|have)\s+)?"
              r"(?:(?:the|my|today'?s|this\s+morning'?s)\s+)*")
_NEWS_NOUN = r"(?:(?:daily|morning)\s+)?(?:news|briefing|brief|headlines)(?:\s+(?:for\s+)?today)?"
_NEWS_RE = re.compile(
    _PRE + _NEWS_LEAD + r"(?:"
    r"(?P<noun>" + _NEWS_NOUN + r")(?:\s+(?:from|by|on|off|via|according\s+to)\s+(?:the\s+)?(?P<src>" + _BRIEFING
    + r"(?:\s+(?:daily\s+)?(?:briefing|brief|news))?|" + _DIGEST + r"))?"
    r"|(?P<src2>" + _BRIEFING + r"(?:\s+(?:daily\s+)?(?:briefing|brief|news))|" + _BRIEFING + r"\s+(?:daily\s+)?news|"
    r"(?:the\s+|my\s+)?morning\s+digest)(?:\s+(?:for\s+)?today)?"
    r")" + _POST, re.I)
_NEWS_NEXT = re.compile(
    _PRE + r"(?:ok(?:ay)?[\s,]*)?(?:(?:next|skip)(?:\s+(?:section|part|one|story|topic|item|bit|headline))?|continue|keep\s+going|go\s+on|"
    r"carry\s+on|read\s+on|what\s+else|and\s+then|(?:read\s+)?(?:the\s+)?next(?:\s+(?:section|part|one))?)" + _POST, re.I)
_NEWS_PREV = re.compile(
    _PRE + r"(?:go\s+)?(?:previous|prev|back|last)(?:\s+(?:section|part|one))?" + _POST, re.I)
_NEWS_REPEAT = re.compile(
    _PRE + r"(?:repeat(?:\s+(?:that|it|this|the\s+section|that\s+section|section))?|again|say\s+(?:that|it)\s+again|read\s+(?:it|that)\s+again|one\s+more\s+time)" + _POST, re.I)
_NEWS_STOP = re.compile(
    _PRE + r"(?:ok(?:ay)?[\s,]*)?(?:stop(?:\s+(?:reading|the\s+news|news|it|that|there))?|enough|that'?s\s+enough|i'?m\s+done|done|close(?:\s+(?:the\s+)?news)?)" + _POST, re.I)
_NEWS_REST = re.compile(
    _PRE + r"(?:read|give|tell)\s+(?:me\s+)?(?:the\s+)?(?:rest|all|everything|whole\s+thing|remainder)(?:\s+of\s+(?:it|them|the\s+news))?" + _POST, re.I)
_NEWS_GOTO = re.compile(
    _PRE + r"(?:(?:read|go\s+to|jump\s+to|skip\s+to)\s+)?(?:the\s+)?(?P<name>[a-z' ]{2,40}?)(?:\s+(?:section|part|news))?" + _POST, re.I)



def _briefing_phrase(said):
    """True when the utterance asks for the secondary daily briefing by name."""
    low = " ".join((said or "").lower().split())
    names = ["daily briefing", "second briefing"]
    for extra in (news_reader.BRIEFING_NAME, news_reader.BRIEFING_TRIGGER):
        extra = (extra or "").strip().lower()
        if extra and extra not in names:
            names.append(extra)
    if not any(n in low for n in names):
        return False
    # Whole request only: optional lead-in, the briefing name, optional "please".
    import re as _re
    core = "|".join(_re.escape(n).replace(r"\ ", r"\s+") for n in names)
    pat = (r"^\s*(?:albert[\s,.:!?]*)?(?:(?:please|can\s+you|could\s+you)\s+)?"
           r"(?:(?:give|get|read|tell|play|show|bring)\s+(?:me\s+|us\s+)?|what'?s\s+|what\s+is\s+)?"
           r"(?:(?:the|my|today'?s)\s+)*"
           r"(?:(?:" + core + r")|(?:(?:daily\s+)?news\s+(?:from|by)\s+(?:the\s+)?(?:" + core + r")))"
           r"(?:\s+(?:for\s+)?today)?(?:\s+please)?[\s,.!?]*$")
    return _re.search(pat, said or "", _re.I) is not None


def news_trigger(text):
    """'digest' / 'briefing' / None for a whole utterance."""
    said = split_do_it(text or "")[0]
    m = _NEWS_RE.match(said)
    if _briefing_phrase(said) and "digest" not in said.lower():
        return "briefing"
    if not m:
        return None
    src = (m.group("src") or m.group("src2") or "").lower()
    if re.search(r"digest", src):
        return "digest"
    if src:
        return "briefing"
    return "digest"


def _news_active(s):
    n = s.get("news")
    return n if n and time.time() - n.get("at", 0) <= NEWS_TTL_S else None


def _news_payload(n):
    it = n["item"]
    return {"source": it["source"], "label": it["label"], "title": it["title"], "when": it["when"],
            "day": it["day"], "is_today": it["is_today"], "where": it["where"],
            "sections": it["sections"], "sec": n["sec"], "total": len(it["sections"]),
            "done": n.get("done", False)}


def _news_header(it):
    day = news_reader.spoken_day(datetime.date.fromisoformat(it["day"]))
    if it["is_today"]:
        return [f"Here's {it['label']} for today."]
    if it["source"] == "briefing":
        due = " It may not have arrived yet today." if news_reader.briefing_due_soon() else ""
        return [f"Today's daily briefing isn't in yet.{due} Here's the latest, from {day}."]
    return [f"Today's {it['label']} isn't in yet. The latest is from {day}."]


def _news_section_speech(n, idx, with_cue=True):
    secs = n["item"]["sections"]
    out = news_reader.speech_for(secs[idx])
    if with_cue:
        if idx + 1 < len(secs):
            nxt = secs[idx + 1]["title"] or "the next part"
            out.append(f"Next: {nxt}.")
        else:
            out.append(f"That's the end of {n['item']['label']}.")
    return out


def _news_turn(s, text, tools_called, timings, t0, raw_text):
    """Daily news: start, and next / repeat / previous / stop / rest while reading. None: not ours."""
    if _note_open(s):
        return None
    trig = news_trigger(text)
    n = _news_active(s)

    def reply(line, speech, kind, **extra):
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        rec.update(extra)
        return rec

    if trig:
        _clear_push(s)
        try:
            it = news_reader.latest(trig)
        except news_reader.NotFound as err:
            s.pop("news", None)
            tools_called.append({"name": "news", "args": {"source": trig}, "result": {"found": False}})
            said = str(err).replace(" as SLACK_USER_TOKEN", "")
            return reply(str(err), [said], "news_missing", news={"closed": True, "missing": str(err), "source": trig})
        except gmail_reader.NotConnected as err:
            _log({"event": "news_off", "error": str(err)})
            return reply(EMAIL_OFF, [EMAIL_OFF], "news_error")
        except Exception as err:                                  # noqa: BLE001 -- IMAP, Slack, network
            _log({"event": "news_error", "source": trig, "error": str(err)})
            line = "I couldn't fetch the news just now."
            return reply(line, [line], "news_error")
        s.pop("email", None)
        s.pop("notes_list", None)
        s.pop("labs_list", None)
        n = s["news"] = {"item": it, "sec": 0, "at": time.time(), "done": False}
        tools_called.append({"name": "news", "args": {"source": trig},
                             "result": {"title": it["title"], "day": it["day"], "sections": len(it["sections"]),
                                        "where": it["where"]}})
        speech = _news_header(it) + _news_section_speech(n, 0)
        if len(it["sections"]) > 1:
            speech.append("Say next, repeat, or stop.")
        n["done"] = len(it["sections"]) == 1
        return reply(f"{it['label']} — {it['title']}", speech, "news", news=_news_payload(n))
    if not n:
        return None
    secs = n["item"]["sections"]
    if _NEWS_STOP.match(text) or _EMAIL_STOP.match(text) or _NOTES_STOP.match(text) or _QUIT.match(text):
        s.pop("news", None)
        tools_called.append({"name": "news_stop", "args": {}})
        return reply("OK", ["OK"], "news_stop", news={"closed": True})
    idx = None
    if _NEWS_REST.match(text):
        start = min(n["sec"] + 1, len(secs))
        if start >= len(secs):
            n["at"] = time.time()
            return reply("That was everything.", ["That was everything."], "news_end", news=_news_payload(n))
        speech = []
        for i in range(start, len(secs)):
            speech += _news_section_speech(n, i, with_cue=False)
        speech.append(f"That's the end of {n['item']['label']}.")
        n["sec"], n["at"], n["done"] = len(secs) - 1, time.time(), True
        tools_called.append({"name": "news_rest", "args": {"from": start}})
        return reply(f"{n['item']['label']}: the rest", speech, "news", news=_news_payload(n))
    if _NEWS_REPEAT.match(text):
        idx = n["sec"]
    elif _NEWS_NEXT.match(text) and not re.search(r"\b(?:song|track|tune)\b", text, re.I):
        idx = n["sec"] + 1
        if idx >= len(secs):
            n["at"], n["done"] = time.time(), True
            line = f"That was the end of {n['item']['label']}."
            return reply(line, [line], "news_end", news=_news_payload(n))
    elif _NEWS_PREV.match(text):
        idx = max(0, n["sec"] - 1)
    else:
        m = _NEWS_GOTO.match(text)
        name = (m.group("name") if m else "").strip().lower()
        if name and len(name) >= 2:
            for i, sc in enumerate(secs):
                parts = [p.strip().lower() for p in re.split(r"[—(]", sc["title"]) if p.strip()]
                full = re.sub(r"[^a-z' ]", "", sc["title"].lower()).strip()
                if name == full or name in [re.sub(r"[^a-z' ]", "", p).strip() for p in parts]:
                    idx = i
                    break
        if idx is None:
            return None
    n["sec"], n["at"] = idx, time.time()
    n["done"] = idx + 1 >= len(secs)
    tools_called.append({"name": "news_section", "args": {"index": idx}})
    title = secs[idx]["title"] or "Opening"
    return reply(f"{n['item']['label']} — {title} ({idx + 1} of {len(secs)})", _news_section_speech(n, idx),
                 "news", news=_news_payload(n))


# ------------------------------------------------------------------ music (2026-10-27)
# "Play <song or artist>" finds it on YouTube (yt-dlp search, no key) and the
# /voice page plays it in the YouTube player, on whichever device has Albert
# open. Pause / resume / stop / next / volume / "what's playing". The page
# ducks the music while Albert speaks and reports what it is doing back here.
# While that player is up the page drops continuous listening and waits at
# Tap to talk. A tap pauses the song, then the command is heard. Resume phrases
# ("continue play", "continue playing", and the ones below) or the player's
# own pause/play control start it again and return to Tap to talk. Stopping
# the player puts the previous session listening back.
import music                             # noqa: E402

MUSIC_TTL_S = 6 * 3600
_NUMW = {"ten": 10, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90, "hundred": 100, "a hundred": 100, "one hundred": 100, "max": 100,
         "maximum": 100, "full": 100, "zero": 0}
_PLAY = re.compile(
    _PRE + r"(?:play|put\s+on|throw\s+on|queue\s+up|spin|blast)(?:\s+(?:me\s+)?(?:us\s+)?(?P<q>.*?))?"
    r"(?:\s+(?:on|from|off|in)\s+(?:youtube|you\s+tube|yt))?" + _POST, re.I)
_PLAY_BARE = re.compile(r"^(?:|it|that|music|some\s+music|the\s+music|something|a\s+song|songs|some\s+songs|a\s+tune|some\s+tunes|"
                        r"it\s+again|that\s+again|again|youtube|my\s+music)$", re.I)
_PLAY_NOT = re.compile(
    r"^(?:the\s+)?(?:(?:message|email|e-mail|mail|number|note|card|item|result|conversation|chat|answer|section|part|queue|news|"
    r"first|second|third|fourth|fifth|last|next|previous)\b|\d)", re.I)
_MUSIC_PAUSE = re.compile(_PRE + r"(?:pause|hold)(?:\s+(?:the\s+|this\s+)?(?:music|song|track|it|that|playback|video))?" + _POST, re.I)
_MUSIC_RESUME = re.compile(
    _PRE + r"(?:resume(?:\s+play(?:ing)?)?|unpause|un-pause|un\s+pause|"
    r"continue(?:\s+to)?(?:\s+play(?:ing)?)?|keep\s+playing|"
    r"start\s+(?:it|the\s+music)\s+again|play\s+on)"
    r"(?:\s+(?:the\s+)?(?:music|song|track|playing|playback|it))?" + _POST, re.I)
_MUSIC_STOP = re.compile(
    _PRE + r"(?:ok(?:ay)?[\s,]*)?(?:stop(?:\s+(?:the\s+|this\s+)?(?:music|song|track|playing|playback|video|it|that))?|"
    r"(?:turn|switch|shut)\s+(?:off\s+)?(?:the\s+)?music(?:\s+off)?|kill\s+(?:the\s+)?music|music\s+off|enough\s+music|no\s+more\s+music)" + _POST, re.I)
_MUSIC_NEXT = re.compile(
    _PRE + r"(?:(?:next|skip)(?:\s+(?:this\s+)?(?:song|track|one|tune|video))?|play\s+(?:the\s+)?next(?:\s+(?:song|track|one))?|"
    r"another\s+(?:song|one|track)|something\s+else|different\s+(?:song|version))" + _POST, re.I)
# Back (2026-11-22): "previous song" / "go back" -> the track before (or this one again at the
# first); "replay this song" / "start it over" / "restart the song" -> this track from the top.
_MUSIC_BACK = re.compile(
    _PRE + r"(?:(?:go\s+)?back(?:\s+(?:a|one)\s+(?:song|track))?|previous(?:\s+(?:song|track|one))?|"
    r"(?:play\s+)?(?:the\s+)?(?:previous|last)\s+(?:song|track|one)(?:\s+again)?|"
    r"(?:go\s+)?back\s+to\s+the\s+(?:previous|last)\s+(?:song|track|one))" + _POST, re.I)
_MUSIC_RESTART = re.compile(
    _PRE + r"(?:(?:replay|restart)(?:\s+(?:this|the|that))?(?:\s+(?:song|track|one|it))?|"
    r"start\s+(?:it|this|the\s+song|this\s+song|the\s+track)\s+over|"
    r"(?:play\s+)?(?:this|the)\s+(?:song|track)\s+(?:again|from\s+the\s+(?:start|beginning|top))|"
    r"from\s+the\s+(?:top|beginning|start))" + _POST, re.I)
_MUSIC_NEXT_EXPLICIT = re.compile(r"\b(?:song|track|tune|video|another|something\s+else|different|play\s+the\s+next)\b", re.I)
_MUSIC_VOL = re.compile(
    _PRE + r"(?:(?:turn|crank|bring)\s+(?:it|the\s+music|the\s+volume|this)\s+(?P<ud1>up|down)(?:\s+a\s+(?:bit|little))?|"
    r"(?:volume|music)\s+(?P<ud2>up|down)|(?P<lq>louder|quieter|softer|lower|turn\s+it\s+up|turn\s+it\s+down)"
    r"(?:\s+(?:the\s+)?(?:music|volume|please))?|"
    r"(?:set\s+)?(?:the\s+)?volume\s+(?:to\s+|at\s+)?(?P<num>\d{1,3}|" + "|".join(_NUMW) + r")(?:\s*(?:percent|%))?)" + _POST, re.I)
_MUSIC_WHAT = re.compile(
    _PRE + r"(?:what'?s\s+(?:this\s+)?(?:playing|song|track|on)|what\s+(?:is\s+)?(?:this|that)\s+(?:song|track)|"
    r"what\s+(?:song|track)\s+is\s+(?:this|that|playing|on)|what\s+(?:are\s+we|am\s+i)\s+listening\s+to|"
    r"who\s+(?:is\s+)?(?:this|singing|sings\s+this)|what\s+is\s+playing|name\s+(?:of\s+)?(?:this|the)\s+song)" + _POST, re.I)
_MUSIC_CANCEL = re.compile(_PRE + r"(?:never\s*mind|nothing|cancel|no|nah|forget\s+it)" + _POST, re.I)


def _music_active(s):
    m = s.get("music")
    return m if m and m.get("queue") and time.time() - m.get("at", 0) <= MUSIC_TTL_S else None


def music_playing(s):
    m = _music_active(s)
    return bool(m and m.get("status") == "playing")


def music_control_text(text):
    """True for anything said to the music (so it isn't ignored while a song plays)."""
    t = command_form(text)
    if any(r.match(t) for r in (_MUSIC_PAUSE, _MUSIC_RESUME, _MUSIC_STOP, _MUSIC_NEXT, _MUSIC_VOL,
                                    _MUSIC_WHAT, _MUSIC_BACK, _MUSIC_RESTART, _PLAY, _PLAYLIST, _ALBUM_BY, _ALBUM_OF, _QUIT, _BYE, _NEWS_RE, _WORKOUT_CALENDAR,
                                    _DRUG_CALENDAR, _PURCHASING_NAV)):
        return True
    if is_note_nav(t) or is_receipt_range(t):
        return True
    from blueprints import page_nav
    found = page_nav.interpret(t)
    return bool(found and found.get("ok"))


def _music_payload(m, action):
    out = {"action": action, "queue": m["queue"], "index": m["i"], "item": m["queue"][m["i"]] if m["queue"] else None,
           "volume": m.get("volume", 70), "status": m.get("status"), "query": m.get("query")}
    pl = m.get("playlist")
    if pl:
        out["playlist"] = {"title": pl.get("title"), "name": pl.get("name"), "n": len(m["queue"]),
                           "done": bool(pl.get("done")), "skipped": list(pl.get("skipped") or []),
                           "repeat": bool(pl.get("repeat")), "pass": pl.get("pass", 1)}
        out["queue"] = [{k: v for k, v in x.items() if k not in ("spec", "_first")} for x in m["queue"]]
        out["item"] = out["queue"][m["i"]] if out["queue"] else None
    return out


def _music_line(item):
    t = music.spoken_title(item)
    ch = re.sub(r"\s*(?:-\s*topic|vevo|official)$", "", item.get("channel") or "", flags=re.I).strip()
    if ch and ch.lower() not in t.lower() and " by " not in t and len(ch) < 40:
        return f"{t}, from {ch}"
    return t


def _music_search_turn(s, q, reply, tools_called):
    try:
        items = music.search(q)
    except Exception as err:                                      # noqa: BLE001 -- network, yt-dlp
        _log({"event": "music_error", "error": str(err)})
        line = "I couldn't reach YouTube just now."
        return reply(line, [line], "music_error")
    tools_called.append({"name": "music_search", "args": {"query": q}, "result": {"n": len(items)}})
    if not items:
        line = f"I couldn't find {q} on YouTube."
        return reply(line, [line], "music_none")
    old = s.get("music") or {}
    m = s["music"] = {"queue": items, "i": 0, "status": "playing", "volume": old.get("volume", 70),
                      "query": q, "at": time.time()}
    line = f"Playing {_music_line(items[0])}."
    return reply(line, [line], "music", music=_music_payload(m, "play"))


# ------------------------------------------------------------------ playlists (2026-11-20)
# A note titled "Playlist <name>" ("Playlist Romantic", "Playlist 1") is a
# playlist: one song per non-blank line ("John Denver, Annie's Song"), bullets,
# list numbers and checkboxes ignored. The note's Also Known As field
# (notes.aliases) is another name for it: "Playlist Chill Mix" with alias
# "Playlist Relax Mix" (or just "Relax Mix") answers to "Relax Mix". "Play
# Playlist Romantic" (also "play play list ...", "play my playlist ...",
# "play the Romantic playlist" when that note exists, or the Player button
# with that name or an alias) plays them first to last. Each song is found
# with the same YouTube search as "play <song>"; the first is found now, the
# rest in the background. The page asks /api/voice/music/advance when a song
# ends (or Next is tapped); a song that can't be found is skipped. Stop ends
# the list.
_PL_LEAD = (r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
            r"(?:(?:please|can\s+you|could\s+you|would\s+you)\s+)?(?:please\s+)?"
            r"(?:play|start|put\s+on)\s+(?:(?:me\s+)?(?:my|the)\s+)?")
_PL_TAIL = (r"(?:\s+(?:on|from|in)\s+(?:youtube|you\s+tube|yt))?"
            r"(?:\s+(?:please|now|for\s+me))?[\s,.!?]*$")
_PLAYLIST = re.compile(_PL_LEAD + r"play[\s-]*lists?\b[\s,:.-]*(?P<name>.*?)" + _PL_TAIL, re.I)
_PLAYLIST_SUFFIX = re.compile(_PL_LEAD + r"(?P<name>.+?)\s+play[\s-]*list" + _PL_TAIL, re.I)
_PL_TITLE = re.compile(r"^\s*play[\s-]*list\b[\s:,.\-\u2013\u2014]*(?P<name>.*?)\s*$", re.I)
_PL_NUMW = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty".split())}
_PL_BULLET = re.compile(
    r"^(?:[\u2022\u00b7\u25e6\u25aa\u2023\u2043\u25cf\u25cb\u25a0\u25a1\u2610\u2611\u2612\u2713\u2714\u2705\u274c]\s*"
    r"|[-*+]\s+|\[\s*[xX\u2713\u2714]?\s*\]\s*|\(\d{1,3}\)\s*|#\d{1,3}\s*|\#+\s+"
    r"|\d{1,3}(?:\.(?!\d)\s*|\)\s*|:\s+|\s+-\s+))")
PLAYLIST_PREFETCH = True                  # tests turn the background lookups off
PLAYLIST_ALTS = 3                         # spare results per song if YouTube refuses the embed


def playlist_norm(name):
    """'  Romantic  ' / 'romantic!' -> 'romantic'; 'one' -> '1'; '&' -> 'and'."""
    t = (name or "").lower().replace("&", " and ")
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(_PL_NUMW.get(w, w) for w in t.split())


def playlist_name(title):
    """'Playlist Romantic' -> 'Romantic'; not a playlist title -> None."""
    m = _PL_TITLE.match(title or "")
    return m.group("name").strip() if m and m.group("name").strip() else None


# "Also Known As:", "AKA:", "a.k.a.", "alias:" at the start of an alias value.
_AKA_LABEL = re.compile(
    r"^(?:also\s+known\s+as|a\s*[.\-]?\s*k\s*[.\-]?\s*a\.?|aka|alias(?:es)?)\b\s*[:\-\u2013\u2014,]?\s*",
    re.I)
_AKA_SPLIT = re.compile(r"[\n;,]+")


def playlist_aka_names(note):
    """Also Known As names a playlist note answers to.

    Accepts the notes.aliases list, or a single string with comma, semicolon
    or newline-separated names. A leading 'Playlist' is stripped the same way
    as the title; a leading 'Also Known As' / 'AKA' / 'a.k.a.' label is dropped.
    """
    raw = note.get("aliases") if isinstance(note, dict) else None
    if raw is None or raw == "":
        items = []
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = [raw]
    names, seen = [], set()
    for item in items:
        for piece in _AKA_SPLIT.split(str(item or "")):
            t = _AKA_LABEL.sub("", piece.strip()).strip(" .,")
            t = " ".join(t.split())
            if not t:
                continue
            name = playlist_name(t) or t
            key = playlist_norm(name)
            if key and key not in seen:
                seen.add(key)
                names.append(name)
    return names


def parse_playlist(body):
    """Note body -> song queries, one per non-blank line, bullets / numbers / checkboxes gone."""
    out = []
    for line in (body or "").splitlines():
        t = line.strip()
        while True:
            u = _PL_BULLET.sub("", t, count=1).strip()
            if u == t:
                break
            t = u
        if re.search(r"\w", t):
            out.append(t)
    return out


def match_playlist(name, notes, exact=False):
    """The playlist note whose title or Also Known As name is <name> (case,
    spaces, punctuation and number words ignored). Title wins over an alias.
    Unless exact=True, one near miss is allowed. None if nothing matches."""
    want = playlist_norm(playlist_name(name) or name)
    if not want:
        return None
    title_hit = alias_hit = None
    keys = []
    for n in notes:
        title = playlist_name((n or {}).get("title") or "")
        if not title:
            continue
        tk = playlist_norm(title)
        aks = [playlist_norm(a) for a in playlist_aka_names(n)]
        if tk:
            keys.append((tk, n))
        for k in aks:
            if k:
                keys.append((k, n))
        if tk == want and title_hit is None:
            title_hit = n
        elif want in aks and alias_hit is None:
            alias_hit = n
    if title_hit is not None:
        return title_hit
    if alias_hit is not None:
        return alias_hit
    if exact:
        return None
    close = difflib.get_close_matches(want, [k for k, _ in keys], n=1, cutoff=0.8)
    return next((n for k, n in keys if close and k == close[0]), None)


def _playlist_notes():
    with connect() as conn, conn.cursor() as cur:
        cur.execute(r"SELECT note_id, title, aliases, body FROM notes WHERE title ~* '^\s*play[\s-]*list' ORDER BY lower(title)")
        return [n for n in cur.fetchall() if playlist_name(n["title"])]


def _pl_names(notes):
    names = [playlist_name(n["title"]) for n in notes]
    if not names:
        return ""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# Line format (2026-11-20, second pass): "Artist, Album, Song".
#   "John Denver, Greatest Hits, Annie's Song" -> that song (searched as artist + song;
#        the album only breaks a tie between the top results).
#   "John Denver, Greatest Hits,"  (trailing comma, no song) -> the whole album.
#   "John Denver, Annie's Song"    (two parts, no trailing comma) -> artist + song, as before.
#   "Annie's Song"                 (no comma) -> searched as written.
# Commas split artist | album | song, so the artist and album can't contain a
# comma; anything after the second comma is the song ("A, B, Song, With Comma").
# An empty album ("John Denver,, Annie's Song") is artist + song. A period, ! or ? at
# the end of a line is dropped first (dictation), so "Enya, Watermark, ." is an album.
# The playlist repeats from the top until Stop (safety limit PLAYLIST_MAX_S).
PLAYLIST_MAX_S = 24 * 3600
_PL_LOCK = threading.Lock()


def parse_song_line(line):
    """One cleaned playlist line -> {'kind': 'song'|'album'|'query', artist, album, song, q, label}."""
    # Dictated notes end lines with a period ("Annie's Song." / "Enya, Watermark, ."): drop it first.
    t = re.sub(r"[\s.!?;:]+$", "", (line or "").strip())
    trailing = bool(re.search(r",\s*$", t))
    parts = [p.strip() for p in re.sub(r"[\s,]+$", "", t).split(",")]
    if len(parts) >= 3:
        artist, album, song = parts[0], parts[1], ", ".join(parts[2:]).strip()
    elif len(parts) == 2 and trailing:
        artist, album, song = parts[0], parts[1], ""
    elif len(parts) == 2:
        artist, album, song = parts[0], "", parts[1]
    else:
        return {"kind": "query", "artist": "", "album": "", "song": parts[0], "q": parts[0], "label": parts[0]}
    if not song and album and artist:
        return {"kind": "album", "artist": artist, "album": album, "song": "",
                "q": f"{artist} {album} full album", "label": f"{album} by {artist} (album)"}
    if not song:
        song = album
        album = ""
    q = f"{artist} {song}".strip()
    return {"kind": "song", "artist": artist, "album": album, "song": song, "q": q, "label": f"{song} by {artist}" if artist else song}


def _pl_song_search(spec):
    items = music.search(spec["q"], n=1 + PLAYLIST_ALTS)
    if spec.get("album") and len(items) > 1:
        # The album as a hint only: among the top three, prefer one that names it and the song.
        aw, sw = music._words(spec["album"]), music._words(spec["song"])
        for k, x in enumerate(items[:3]):
            tw = set(music._words(x.get("title")))
            if k and aw and all(w in tw for w in aw) and all(w in tw for w in sw):
                items = [x] + items[:k] + items[k + 1:]
                break
    return items


def _pl_resolve(m, j):
    """Find queue item j on YouTube if it isn't yet. A song becomes its top
    result (spares in 'alts'); an album is replaced by its tracks, in order;
    nothing playable -> {'missing': True}. Returns (index, first item)."""
    it = m["queue"][j]
    if not it.get("pending"):
        return j, it
    spec = it.get("spec") or parse_song_line(it["q"])
    new = []
    try:
        if spec["kind"] == "album":
            alb = (music.find_album_free(spec["album"]) if spec.get("free")
                   else music.find_album(spec["artist"], spec["album"]))
            if alb:
                n = len(alb["tracks"])
                new = [dict(t, q=spec["q"], line=it.get("line"), alts=[], album=spec["album"], album_artist=spec["artist"],
                            album_source=alb["source"], track=k + 1, tracks=n) for k, t in enumerate(alb["tracks"])]
        else:
            items = _pl_song_search(spec)
            if items:
                new = [dict(items[0], q=spec["q"], line=it.get("line"), alts=items[1:])]
    except Exception as err:                                      # noqa: BLE001 -- network, yt-dlp
        _log({"event": "music_error", "error": str(err), "playlist_line": it.get("line")})
    if not new:
        new = [{"q": spec["q"], "line": it.get("line"), "missing": True, "title": spec["label"], "channel": "", "id": None}]
    with _PL_LOCK:
        k = next((i for i, x in enumerate(m["queue"]) if x is it), None)
        if k is None:                                             # resolved meanwhile by the other thread
            first = it.get("_first")
            k = next((i for i, x in enumerate(m["queue"]) if x is first), j)
            return k, m["queue"][k]
        m["queue"][k:k + 1] = new
        it["_first"] = new[0]
        if new[0].get("missing"):
            m.setdefault("playlist", {}).setdefault("skipped", []).append(it.get("line") or spec["q"])
        return k, new[0]


def _pl_next(m, start):
    """Index of the first playable item at or after `start`, or None."""
    j = max(0, start)
    while j < len(m["queue"]):
        k, it = _pl_resolve(m, j)
        if not it.get("missing"):
            return k
        j = k + 1
    return None


def _pl_wrap(m):
    """End of the list: start over (pass + 1), unless over the safety limit. Index or None."""
    pl = m.get("playlist") or {}
    if not pl.get("repeat") or time.time() - pl.get("started", time.time()) > PLAYLIST_MAX_S:
        return None
    j = _pl_next(m, 0)
    if j is not None:
        pl["pass"] = pl.get("pass", 1) + 1
    return j


def _pl_prefetch(s, m):
    if not PLAYLIST_PREFETCH:
        return

    def run():
        j = 0
        while j < len(m["queue"]):
            if s.get("music") is not m or m.get("status") == "stopped":
                return
            _pl_resolve(m, j)
            j += 1
    threading.Thread(target=run, daemon=True, name="playlist-prefetch").start()


def _pl_done_line(m):
    pl = m.get("playlist") or {}
    if pl.get("repeat"):
        return f"I've stopped {pl.get('title', 'the playlist')} after {PLAYLIST_MAX_S // 3600} hours."
    return f"That's the end of {pl.get('title', 'the playlist')}."


def _pl_count(specs):
    a = sum(x["kind"] == "album" for x in specs)
    sg = len(specs) - a
    bits = ([f"{sg} song{'s' if sg != 1 else ''}"] if sg else []) + ([f"{a} album{'s' if a != 1 else ''}"] if a else [])
    return " and ".join(bits)


def _start_queue(s, title, specs, reply, tools_called, note_id=None):
    """Queue the lines (songs / albums), find the first playable now, the rest in the background."""
    _clear_push(s)
    old = s.get("music") or {}
    m = {"queue": [{"q": x["q"], "line": x.get("line") or x["label"], "spec": x, "pending": True, "title": x["label"],
                    "channel": "", "id": None} for x in specs],
         "i": 0, "status": "playing", "volume": old.get("volume", 70), "query": title, "at": time.time(),
         "playlist": {"title": title, "name": playlist_name(title) or title, "note_id": note_id, "skipped": [],
                      "repeat": True, "pass": 1, "started": time.time()}}
    s["music"] = m
    j = _pl_next(m, 0)
    tools_called.append({"name": "music_search", "args": {"query": specs[0]["q"], "playlist": title}, "result": {"index": j}})
    if j is None:
        m["status"] = "stopped"
        line = f"I couldn't find anything in {title} on YouTube."
        return reply(line, [line], "music_none")
    m["i"] = j
    _pl_prefetch(s, m)
    it = m["queue"][j]
    first = _music_line(it)
    if it.get("album"):
        first = f"{it['album']} by {it['album_artist']}, starting with {first}"
    line = f"Playing {title}, {_pl_count(specs)}, on repeat. First up: {first}."
    if len(specs) == 1 and specs[0]["kind"] == "album":
        src = "the full album video" if it.get("album_source") == "video" else f"{it.get('tracks')} tracks"
        line = f"Playing {title}, {src}, on repeat. First up: {_music_line(it)}."
    return reply(line, [line], "music", music=_music_payload(m, "play"))


def _playlist_turn(s, name, reply, tools_called, suffix=False, exact=False):
    """Start a playlist. None (suffix form only, or exact and no match): no such note, so it's a song."""
    try:
        notes = _playlist_notes()
    except Exception as err:                                      # noqa: BLE001 -- DB
        _log({"event": "playlist_error", "error": str(err)})
        if suffix:
            return None
        line = "I couldn't open your notes just now."
        return reply(line, [line], "music_error")
    note = match_playlist(name, notes, exact=exact)
    if note is None:
        if suffix:
            return None
        have = _pl_names(notes)
        if not name.strip():
            if have:
                s["playlist_ask"] = time.time()              # the next answer may be just the name
            line = (f"Which playlist? You have {have}." if have else
                    "You don't have any playlists yet. Make a note titled Playlist and a name, with one song on each line.")
        elif have:
            line = f"I couldn't find a playlist called {name.strip()}. Your playlists are {have}."
        else:
            line = (f"I couldn't find a playlist called {name.strip()}. You don't have any playlists yet. "
                    "Make a note titled Playlist and a name, with one song on each line.")
        return reply(line, [line], "playlist_none")
    title = note["title"].strip()
    lines = parse_playlist(note["body"])
    tools_called.append({"name": "playlist_open", "args": {"name": name}, "result": {"title": title, "n": len(lines)}})
    if not lines:
        line = f"{title} doesn't have any songs in it yet."
        return reply(line, [line], "playlist_empty")
    specs = [dict(parse_song_line(x), line=x) for x in lines]
    return _start_queue(s, title, specs, reply, tools_called, note_id=note["note_id"])


# "play the album Greatest Hits by John Denver" / "play album Rumours by
# Fleetwood Mac" / "play John Denver album Greatest Hits" / "play John
# Denver's album Greatest Hits": the album code, as a one-line playlist.
_ALBUM_BY = re.compile(_PL_LEAD + r"album\s+(?P<album>.+?)(?:\s+by\s+(?P<artist>.+?))?" + _PL_TAIL, re.I)
_ALBUM_OF = re.compile(_PL_LEAD + r"(?P<artist>.+?)(?:'s)?\s+album\s+(?!by\b)(?P<album>.+?)" + _PL_TAIL, re.I)


def album_command(text):
    """(artist, album) for an album request, else None."""
    m = _ALBUM_BY.match(text) or _ALBUM_OF.match(text)
    if not m:
        return None
    album = (m.group("album") or "").strip(" .,!?")
    artist = (m.group("artist") or "").strip(" .,!?")
    if not album or re.match(r"^(?:the\s+)?(?:next|previous|again)$", album, re.I):
        return None
    return artist, album


def _album_turn(s, artist, album, reply, tools_called):
    title = f"{album} by {artist}" if artist else album
    spec = {"kind": "album", "artist": artist, "album": album, "song": "", "q": f"{artist} {album} full album".strip(),
            "label": f"{title} (album)", "line": title}
    tools_called.append({"name": "album_open", "args": {"artist": artist, "album": album}})
    return _start_queue(s, title, [spec], reply, tools_called)


def _music_turn(s, text, tools_called, timings, t0, raw_text):
    """Play / pause / resume / stop / next / volume / what's playing. None: not ours."""
    if _note_open(s):
        return None
    raw = text
    text = speech_normalize.fold_command_punct(text)
    m = _music_active(s)

    def reply(line, speech, kind, **extra):
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        rec.update(extra)
        return rec

    pl_asked = s.pop("playlist_ask", None)
    if pl_asked and time.time() - pl_asked <= 60 and not _MUSIC_CANCEL.match(text) and not music_control_text(text):
        rec = _playlist_turn(s, re.sub(r"^\s*(?:(?:my|the)\s+)?(?:play[\s-]*list\s+)?", "", text, flags=re.I).strip(" .,!?"),
                             reply, tools_called, suffix=True)
        if rec is not None:
            return rec
    asked = s.get("music_ask")
    if asked and time.time() - asked <= 60:
        s.pop("music_ask", None)
        if _MUSIC_CANCEL.match(text):
            return reply("OK.", ["OK."], "music_cancel")
        if not (_PLAY.match(text) or music_control_text(text)):
            q = re.sub(r"^\s*(?:albert[\s,]*)?(?:um+|uh+|how\s+about|maybe|let'?s\s+(?:hear|do)|i'?d\s+like)\s+", "", raw, flags=re.I)
            q = q.strip(" .,!?")
            pa = re.match(r"^(?:(?:my|the)\s+)?play[\s-]*lists?\b[\s,:.-]*(?P<name>.*)$", q, re.I)
            if pa:
                return _playlist_turn(s, pa.group("name").strip(" .,!?"), reply, tools_called)
            if q:
                return _music_search_turn(s, q, reply, tools_called)
    plm = _PLAYLIST.match(text)
    if plm:
        return _playlist_turn(s, _arg_after(raw, plm, "name").strip(" .,!?"), reply, tools_called)
    ac = album_command(text)
    if ac:
        return _album_turn(s, ac[0], ac[1], reply, tools_called)
    plm = _PLAYLIST_SUFFIX.match(text)
    if plm:
        rec = _playlist_turn(s, _arg_after(raw, plm, "name").strip(" .,!?"), reply, tools_called, suffix=True)
        if rec is not None:
            return rec
    pm = _PLAY.match(text)
    if pm:
        q = _arg_after(raw, pm, "q").strip(" .,!?")
        q = re.sub(r"^(?:some|the\s+song|the\s+track|a\s+song\s+(?:called|by))\s+", "", q, flags=re.I).strip()
        if q and _PLAY_NOT.match(q) and not _PLAY_BARE.match(q):
            return None
        if not q or _PLAY_BARE.match(q):
            if m and m.get("status") == "paused":
                m["status"], m["at"] = "playing", time.time()
                return reply("Resuming.", ["Resuming."], "music", music=_music_payload(m, "resume"))
            if m and m.get("status") == "stopped":
                m["status"], m["at"] = "playing", time.time()
                line = f"Playing {_music_line(m['queue'][m['i']])}."
                return reply(line, [line], "music", music=_music_payload(m, "play"))
            s["music_ask"] = time.time()
            return reply("What would you like to hear?", ["What would you like to hear?"], "music_ask")
        _clear_push(s)
        rec = _playlist_turn(s, q, reply, tools_called, suffix=True, exact=True)
        if rec is not None:
            return rec
        return _music_search_turn(s, q, reply, tools_called)
    if not m:
        if (_MUSIC_WHAT.match(text) or any(r.match(text) for r in (_MUSIC_PAUSE, _MUSIC_STOP, _MUSIC_NEXT, _MUSIC_RESUME))
                and re.search(r"\b(?:music|song|track|tune|playing|play)\b", text, re.I)):
            return reply("Nothing's playing.", ["Nothing's playing."], "music_idle")
        return None
    if _MUSIC_WHAT.match(text):
        it = m["queue"][m["i"]]
        st = {"paused": " It's paused.", "stopped": " It's stopped."}.get(m.get("status"), "")
        line = f"That's {_music_line(it)}.{st}"
        if m.get("playlist"):
            pl = m["playlist"]
            alb = f", track {it['track']} of {it['album']}" if it.get("album") else ""
            rep_ = f", pass {pl.get('pass', 1)}" if pl.get("pass", 1) > 1 else ""
            line = f"That's {_music_line(it)}{alb}, number {m['i'] + 1} of {len(m['queue'])} in {pl['title']}{rep_}.{st}"
        m["at"] = time.time()
        return reply(line, [line], "music_info", music=_music_payload(m, "info"))
    if _MUSIC_PAUSE.match(text):
        m["status"], m["at"] = "paused", time.time()
        return reply("Paused.", [], "music", music=_music_payload(m, "pause"))
    if _MUSIC_RESUME.match(text) and (m.get("status") != "playing" or re.search(r"music|song|track|playing|\bplay\b", text, re.I)):
        m["status"], m["at"] = "playing", time.time()
        return reply("Resuming.", [], "music", music=_music_payload(m, "resume"))
    if _MUSIC_STOP.match(text) and (m.get("status") in ("playing", "paused") or re.search(r"music|song|track", text, re.I)):
        m["status"], m["at"] = "stopped", time.time()
        return reply("Stopped the music.", ["OK."], "music", music=_music_payload(m, "stop"))
    if _MUSIC_RESTART.match(text) or (_MUSIC_BACK.match(text) and (
            m.get("status") in ("playing", "paused") or re.search(r"song|track|previous", text, re.I))):
        # Back: a single song (its queue is other versions) or the first track -> this one from the top.
        back = bool(_MUSIC_BACK.match(text)) and bool(m.get("playlist")) and m["i"] > 0
        if back:
            j = m["i"] - 1
            while j > 0 and m["queue"][j].get("missing"):
                j -= 1
            back = not m["queue"][j].get("missing")
        if back:
            m["i"] = j
            line = f"Back to {_music_line(m['queue'][j])}."
            act = "back"
        else:
            line = f"From the top: {_music_line(m['queue'][m['i']])}."
            act = "restart"
        m["status"], m["at"] = "playing", time.time()
        return reply(line, [line], "music", music=_music_payload(m, act))
    if _MUSIC_NEXT.match(text) and (m.get("status") in ("playing", "paused") or _MUSIC_NEXT_EXPLICIT.search(text)):
        if m.get("playlist"):
            j = _pl_next(m, m["i"] + 1)
            again = j is None
            if again:
                j = _pl_wrap(m)
            if j is None:
                line = f"That's the last song in {m['playlist']['title']}."
                m["at"] = time.time()
                return reply(line, [line], "music_end")
            m["i"], m["status"], m["at"] = j, "playing", time.time()
            line = (f"Starting {m['playlist']['title']} again: {_music_line(m['queue'][j])}." if again
                    else f"Next: {_music_line(m['queue'][j])}.")
            return reply(line, [line], "music", music=_music_payload(m, "next"))
        if m["i"] + 1 >= len(m["queue"]):
            line = f"That's the last one I found for {m['query']}."
            m["at"] = time.time()
            return reply(line, [line], "music_end")
        m["i"] += 1
        m["status"], m["at"] = "playing", time.time()
        line = f"Next: {_music_line(m['queue'][m['i']])}."
        return reply(line, [line], "music", music=_music_payload(m, "next"))
    vm = _MUSIC_VOL.match(text)
    if vm:
        v = m.get("volume", 70)
        ud = (vm.group("ud1") or vm.group("ud2") or "").lower()
        lq = (vm.group("lq") or "").lower()
        if vm.group("num"):
            nv = vm.group("num").lower()
            v = int(nv) if nv.isdigit() else _NUMW[nv]
        elif ud == "up" or lq in ("louder", "turn it up"):
            v += 15
        else:
            v -= 15
        m["volume"], m["at"] = max(5, min(100, v)), time.time()
        line = f"Volume {m['volume']}."
        return reply(line, [], "music", music=_music_payload(m, "volume"))
    return None


# ------------------------------------------------------------------ Player button (2026-11-21)
# The page's Player button sends "Player: <typed text>". It goes straight to
# the music player (no Ask / Local / Grok routing). Typed text has no commas, so:
#   pause / stop / next / volume / what's playing  -> that player command
#   "play playlist X" / exact playlist name or Also Known As alias
#                                                  -> the playlist note
#   "play the album X by Y" / "play Y album X"     -> that album
#   commas ("Artist, Album," / "Artist, Album, Song") -> the playlist line rules
#   an album word ("album", "greatest hits", "volume 1", "best of", "collection",
#   "anthology", "deluxe", "soundtrack", "1971-1975", ...) and a YouTube playlist
#   whose title has at least 80% of the words -> that album, its tracks in order
#   ("album" said outright but nothing found -> say so; otherwise -> the song)
#   anything else                                  -> the song, as "play <song>"
# A leading "play" is optional.
_PLAYER_PREFIX = re.compile(r"^\s*player\s*[:,-]\s*", re.I)
_PLAYER_LEAD = re.compile(r"^(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:(?:please|can\s+you|could\s+you)\s+)?", re.I)
_PLAYER_PLAY = re.compile(r"^(?:play|put\s+on|throw\s+on|queue\s+up|start)\s+(?:me\s+)?", re.I)


def player_decide(text):
    """Typed Player text -> (kind, args). kind: empty | control | playlist | album | album_free | song."""
    core = _PLAYER_LEAD.sub("", (text or "").strip()).strip(" .!?")
    if not core or re.fullmatch(r"(?:play|put\s+on|start)", core, re.I):
        return "empty", ()
    if not _PLAYER_PLAY.match(core) and any(r.match(core) for r in (_MUSIC_PAUSE, _MUSIC_RESUME, _MUSIC_STOP, _MUSIC_NEXT,
                                                                   _MUSIC_BACK, _MUSIC_RESTART,
                                                                   _MUSIC_VOL, _MUSIC_WHAT)):
        return "control", (core,)
    if re.fullmatch(r"play\s+(?:the\s+)?next(?:\s+(?:song|track|one))?", core, re.I):
        return "control", (core,)
    cmd = core if _PLAYER_PLAY.match(core) else "play " + core
    cmd = re.sub(r"^(?:put\s+on|throw\s+on|queue\s+up|start)\b", "play", cmd, flags=re.I)
    plm = _PLAYLIST.match(cmd)
    if plm:
        return "playlist", ((plm.group("name") or "").strip(" .,!?"),)
    ac = album_command(cmd)
    if ac:
        return "album", ac
    q = _PLAYER_PLAY.sub("", cmd).strip(" .!?")
    if "," in q:
        spec = parse_song_line(q)
        if spec["kind"] == "album":
            return "album", (spec["artist"], spec["album"])
        return "song", (spec["q"],)
    if music.ALBUM_WORDS.search(q):
        return "album_free", (q,)
    return "song", (q,)


def _player_turn(s, text, tools_called, timings, t0, raw_text):
    def reply(line, speech, kind, **extra):
        rec = _reply(line, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        rec.update(extra)
        return rec

    kind, args = player_decide(text)
    tools_called.append({"name": "player", "args": {"text": text}, "result": {"kind": kind}})
    if kind == "empty":
        s["music_ask"] = time.time()
        return reply("What would you like to hear?", ["What would you like to hear?"], "music_ask")
    if kind == "control":
        rec = _music_turn(s, args[0], tools_called, timings, t0, raw_text)
        return rec if rec is not None else reply("Nothing's playing.", ["Nothing's playing."], "music_idle")
    _clear_push(s)
    if kind == "playlist":
        return _playlist_turn(s, args[0], reply, tools_called)
    if kind == "album":
        return _album_turn(s, args[0], args[1], reply, tools_called)
    if kind == "album_free":
        q = args[0]
        bare = re.sub(r"(?i)^(?:the\s+)?(?:full\s+)?album\s+|\s+(?:full\s+)?album$", "", q).strip() or q
        try:
            alb = music.find_album_free(q)
        except Exception as err:                                  # noqa: BLE001 -- network, yt-dlp
            _log({"event": "music_error", "error": str(err), "player": q})
            alb = None
        tools_called.append({"name": "album_search", "args": {"query": q}, "result": {"found": bool(alb)}})
        if alb:
            spec = {"kind": "album", "free": True, "artist": "", "album": q, "song": "", "q": q,
                    "label": f"{bare} (album)", "line": bare}
            return _start_queue(s, bare, [spec], reply, tools_called)
        if re.search(r"\balbum\b", q, re.I):
            line = f"I couldn't find the album {bare} on YouTube."
            return reply(line, [line], "music_none")
        rec = _playlist_turn(s, q, reply, tools_called, suffix=True, exact=True)
        if rec is not None:
            return rec
        return _music_search_turn(s, q, reply, tools_called)
    rec = _playlist_turn(s, args[0], reply, tools_called, suffix=True, exact=True)
    if rec is not None:
        return rec
    return _music_search_turn(s, args[0], reply, tools_called)


@voice_bp.post("/api/voice/music/state")
def api_music_state():
    """The page reports what the player is doing (ended -> next item, error -> skipped, tapped pause)."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    s = _session((data.get("session_id") or "default").strip())
    m = s.get("music")
    if not m:
        return jsonify({"ok": True, "music": None})
    if isinstance(data.get("index"), int) and 0 <= data["index"] < len(m["queue"]):
        m["i"] = data["index"]
    if data.get("status") in ("playing", "paused", "stopped", "ended"):
        m["status"] = "stopped" if data["status"] == "ended" else data["status"]
    if isinstance(data.get("volume"), (int, float)):
        m["volume"] = max(0, min(100, int(data["volume"])))
    m["at"] = time.time()
    return jsonify({"ok": True, "music": {"index": m["i"], "status": m["status"], "volume": m["volume"]}})


_YT_ID = re.compile(r"[\w-]{11}")
_PL_ITEM_KEYS = ("id", "title", "channel", "duration", "thumb", "q", "line", "album", "album_artist",
                 "album_source", "track", "tracks")


# ------------------------------------------------------------------ Background play audio (2026-11-24)
# With Background play on, the page plays the song through an <audio> element
# (keeps going with the tab hidden or the phone locked; a YouTube video in a
# page does not). yt-dlp fetches the audio once into a small cache here; the
# file is served with Range support so seeking and resuming at a second work.
MUSIC_AUDIO_DIR = os.path.expanduser(os.environ.get("ALBERT_MUSIC_AUDIO_DIR", "~/.cache/hippocampus/music-audio"))
MUSIC_AUDIO_MAX_BYTES = int(os.environ.get("ALBERT_MUSIC_AUDIO_MAX_MB", "1500")) * 1024 * 1024
MUSIC_AUDIO_TIMEOUT_S = 180
_AUDIO_TYPES = {".m4a": "audio/mp4", ".mp4": "audio/mp4", ".webm": "audio/webm", ".opus": "audio/ogg",
                ".ogg": "audio/ogg", ".mp3": "audio/mpeg"}
_AUDIO_LOCKS = {}
_AUDIO_LOCKS_LOCK = threading.Lock()


def _audio_cached(vid):
    try:
        names = os.listdir(MUSIC_AUDIO_DIR)
    except OSError:
        return None
    for n in names:
        root, ext = os.path.splitext(n)
        if root == vid and ext in _AUDIO_TYPES:
            return os.path.join(MUSIC_AUDIO_DIR, n)
    return None


def _audio_prune(keep):
    """Oldest-used files go first once the cache is over MUSIC_AUDIO_MAX_BYTES."""
    try:
        files = []
        for n in os.listdir(MUSIC_AUDIO_DIR):
            f = os.path.join(MUSIC_AUDIO_DIR, n)
            if os.path.isfile(f) and os.path.splitext(n)[1] in _AUDIO_TYPES:
                st = os.stat(f)
                files.append((st.st_mtime, st.st_size, f))
    except OSError:
        return
    total = sum(x[1] for x in files)
    for _, size, f in sorted(files):
        if total <= MUSIC_AUDIO_MAX_BYTES:
            break
        if f == keep:
            continue
        try:
            os.remove(f)
            total -= size
        except OSError:
            pass


def _audio_cmd(vid, out_dir):
    from albert_runtime import python_command
    return python_command("-m", "yt_dlp", "-q", "--no-warnings", "--no-progress", "--no-playlist",
                          "-f", "bestaudio[ext=m4a]/bestaudio", "-o",
                          os.path.join(out_dir, "%(id)s.%(ext)s"), "--", vid)


def _audio_download(vid):
    """Path of the cached audio for a YouTube id, fetching it first if needed. None on failure."""
    with _AUDIO_LOCKS_LOCK:
        lock = _AUDIO_LOCKS.setdefault(vid, threading.Lock())
    with lock:
        hit = _audio_cached(vid)
        if hit:
            try:
                os.utime(hit)                       # recently used: pruned last
            except OSError:
                pass
            return hit
        os.makedirs(MUSIC_AUDIO_DIR, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".dl-", dir=MUSIC_AUDIO_DIR)
        dst = None
        try:
            p = subprocess.run(_audio_cmd(vid, tmp), capture_output=True, text=True, errors="replace",
                               timeout=MUSIC_AUDIO_TIMEOUT_S)
            got = [n for n in os.listdir(tmp)
                   if os.path.splitext(n)[0] == vid and os.path.splitext(n)[1] in _AUDIO_TYPES]
            if not got:
                _log({"event": "music_audio_error", "id": vid, "rc": p.returncode, "err": (p.stderr or "")[-300:]})
                return None
            dst = os.path.join(MUSIC_AUDIO_DIR, got[0])
            os.replace(os.path.join(tmp, got[0]), dst)
        except (subprocess.TimeoutExpired, OSError, RuntimeError) as err:
            _log({"event": "music_audio_error", "id": vid, "error": str(err)})
            return None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    _audio_prune(dst)
    return dst


@voice_bp.get("/api/voice/music/audio/<vid>")
def api_music_audio(vid):
    """The song's audio for Background play. ?prefetch=1 fetches it in the background (next song)."""
    if not _authorized():
        return _deny()
    if not _YT_ID.fullmatch(vid or ""):
        return jsonify({"error": "bad id"}), 404
    if request.args.get("prefetch"):
        if not _audio_cached(vid):
            threading.Thread(target=_audio_download, args=(vid,), daemon=True).start()
        return Response(status=204)
    path = _audio_download(vid)
    if not path:
        return jsonify({"error": "could not fetch the audio"}), 502
    return send_file(path, mimetype=_AUDIO_TYPES[os.path.splitext(path)[1]], conditional=True, max_age=86400)


def _pl_resync(s, data):
    """The server lost the playlist (restart, old session): rebuild it from the
    page's own copy of the queue so the list carries on instead of ending."""
    title = str(data.get("playlist_title") or "").strip()[:200]
    items = data.get("queue")
    if not title or not isinstance(items, list) or not items:
        return None
    q = []
    for x in items[:400]:
        if not isinstance(x, dict):
            continue
        if x.get("id") and _YT_ID.fullmatch(str(x["id"])):
            it = {k: x[k] for k in _PL_ITEM_KEYS if k in x and isinstance(x[k], (str, int, float))}
            alts = [a for a in (x.get("alts") or []) if isinstance(a, dict) and _YT_ID.fullmatch(str(a.get("id") or ""))]
            it["alts"] = [{k: a[k] for k in ("id", "title", "channel", "duration", "thumb") if k in a} for a in alts[:PLAYLIST_ALTS]]
            q.append(it)
        elif x.get("missing"):
            q.append({"q": str(x.get("q") or "")[:300], "line": str(x.get("line") or "")[:300], "missing": True,
                      "title": str(x.get("title") or "")[:300], "channel": "", "id": None})
        else:
            line = str(x.get("line") or x.get("q") or x.get("title") or "").strip()[:300]
            if not line:
                continue
            spec = dict(parse_song_line(line), line=line)
            q.append({"q": spec["q"], "line": line, "spec": spec, "pending": True, "title": spec["label"],
                      "channel": "", "id": None})
    if not q:
        return None
    try:
        passes = max(1, int(data.get("pass") or 1))
    except (TypeError, ValueError):
        passes = 1
    old = s.get("music") or {}
    m = {"queue": q, "i": 0, "status": "playing", "volume": old.get("volume", 70), "query": title, "at": time.time(),
         "playlist": {"title": title, "name": playlist_name(title) or title, "note_id": None, "skipped": [],
                      "repeat": True, "pass": passes, "started": time.time()}}
    s["music"] = m
    _log({"event": "playlist_resync", "title": title, "n": len(q)})
    _pl_prefetch(s, m)
    return m


@voice_bp.post("/api/voice/music/advance")
def api_music_advance():
    """Playlist: a song ended or Next was tapped. Returns the next playable song
    (finding it on YouTube if the background lookup hasn't yet), or done."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    s = _session((data.get("session_id") or "default").strip())
    m = s.get("music")
    if not m or not m.get("playlist"):
        m = _pl_resync(s, data)
    if not m:
        # Nothing to go on: say so, but not "the end" (the page keeps what it has).
        return jsonify({"ok": True, "music": None, "done": False, "lost": True})
    idx = data["index"] if isinstance(data.get("index"), int) and 0 <= data["index"] < len(m["queue"]) else m["i"]
    j = _pl_next(m, idx + 1)
    if j is None:
        j = _pl_wrap(m)                                  # repeat: back to the top
    m["at"] = time.time()
    if j is None:
        m["status"], m["i"] = "stopped", idx
        m["playlist"]["done"] = True
        line = _pl_done_line(m)
        _log({"event": "playlist_done", "title": m["playlist"].get("title")})
        return jsonify({"ok": True, "done": True, "line": line, "music": _music_payload(m, "done")})
    m["i"], m["status"] = j, "playing"
    return jsonify({"ok": True, "done": False, "music": _music_payload(m, "next")})


# ---------------------------------------------------------------- workout calendar (2026-11-17)
# "Pull up / Get / Retrieve / Go to Workout Calendar"
# navigates Albert's page to the workout daily calendar (workouts.calendar).
# Whole utterance only: "what's on my calendar", "pull up my google calendar",
# "get my email" and "give me the news" do not match. Optional hey/ok Albert,
# optional my/the, trailing punctuation, and the speech-to-text shapes
# pullup / pull-up / work out / calender.
_WORKOUT_CALENDAR = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:pull[\s-]*up|get|retrieve|go\s+to)\b\s+(?:(?:my|the)\s+)?"
    r"work[\s-]*out\s+calend[ae]r"
    r"(?:\s+(?:please|now|for\s+me))?[\s,.!?]*$", re.I)
WORKOUT_CALENDAR_LINE = "Opening your Workout Calendar."


def is_workout_calendar(text):
    return bool(_WORKOUT_CALENDAR.match(command_form(text)))


def _workout_calendar_url():
    """The workout daily calendar. Fallback path matches workouts_bp's prefix."""
    try:
        return url_for("workouts.calendar", return_to="albert")
    except Exception:                                             # noqa: BLE001 -- no request context
        return "/workouts/calendar?return_to=albert"


def _workout_calendar_turn(s, text, tools_called, timings, t0, raw_text):
    """Open the workout calendar. None: not this command (a note body is never it)."""
    if _note_open(s) or not _WORKOUT_CALENDAR.match(speech_normalize.fold_command_punct(text)):
        return None
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    tools_called.append({"name": "workout_calendar", "args": {}})
    rec = _reply(WORKOUT_CALENDAR_LINE, [WORKOUT_CALENDAR_LINE], "albert", True,
                 tools_called, timings, t0, s, raw_text, kind="workout_calendar")
    rec["navigate"] = {"url": _workout_calendar_url()}
    return rec


# "Pull up / Get / Retrieve / Go to Drug Calendar" opens the drug daily calendar
# (drugs.calendar). Same shape as the workout command: whole utterance, optional
# hey/ok Albert, optional my/the, trailing punctuation, pullup / pull-up, and
# calender. Also "drugs calendar", "medication calendar", and "meds calendar".
# "drunk" is not a drug.
_DRUG_CALENDAR = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:pull[\s-]*up|get|retrieve|go\s+to)\b\s+(?:(?:my|the)\s+)?"
    r"(?:medications?|drugs?|meds)\s+calend[ae]r"
    r"(?:\s+(?:please|now|for\s+me))?[\s,.!?]*$", re.I)
DRUG_CALENDAR_LINE = "Opening your Drug Calendar."


def is_drug_calendar(text):
    return bool(_DRUG_CALENDAR.match(command_form(text)))


def _drug_calendar_url():
    """The drug daily calendar. Fallback path matches drugs_bp's prefix."""
    try:
        return url_for("drugs.calendar", return_to="albert")
    except Exception:                                             # noqa: BLE001 -- no request context
        return "/drugs/calendar?return_to=albert"


def _drug_calendar_turn(s, text, tools_called, timings, t0, raw_text):
    """Open the drug calendar. None: not this command (a note body is never it)."""
    if _note_open(s) or not _DRUG_CALENDAR.match(speech_normalize.fold_command_punct(text)):
        return None
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    tools_called.append({"name": "drug_calendar", "args": {}})
    rec = _reply(DRUG_CALENDAR_LINE, [DRUG_CALENDAR_LINE], "albert", True,
                 tools_called, timings, t0, s, raw_text, kind="drug_calendar")
    rec["navigate"] = {"url": _drug_calendar_url()}
    return rec


# "Go to Purchasing" / "Pull up Purchasing" (2026-11-24, the user) open the Purchasing
# screen (purchasing.index) the way the calendars open: whole utterance only, so
# a Purchasing question ("what's on order for drugs") still gets answered.
# Optional hey/ok Albert, can you / please, the / my, "screen" / "page",
# trailing please / now / for me and punctuation; pullup / pull-up, goto.
_PURCHASING_NAV = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:pull[\s-]*up|go\s*to)\s+(?:(?:my|the)\s+)?"
    r"(?P<what>(?:purchasing|vendor|indiamart)\s+replies|replies|purchasing)(?:\s+(?:screen|page|list))?"
    r"(?:\s+(?:please|now|for\s+me))?[\s,.!?]*$", re.I)
PURCHASING_NAV_LINE = "Opening Purchasing."
REPLIES_NAV_LINE = "Opening vendor replies."      # "Go to Replies" / "Pull up Replies" (2026-11-24)


def is_purchasing_nav(text):
    return bool(_PURCHASING_NAV.match(command_form(text)))


def _purchasing_url(replies=False):
    """The Purchasing screen (or its vendor Replies list); Exit comes back to Albert.
    Fallback matches purchasing_bp's prefix."""
    try:
        return url_for("purchasing.reply_list" if replies else "purchasing.index", return_to="albert")
    except Exception:                                             # noqa: BLE001 -- no request context
        return "/purchasing/replies?return_to=albert" if replies else "/purchasing/?return_to=albert"


def _purchasing_nav_turn(s, text, tools_called, timings, t0, raw_text):
    """Open the Purchasing screen. None: not this command (a note body is never it)."""
    m = None if _note_open(s) else _PURCHASING_NAV.match(speech_normalize.fold_command_punct(text))
    if not m:
        return None
    replies = "repl" in m.group("what").lower()
    line = REPLIES_NAV_LINE if replies else PURCHASING_NAV_LINE
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    tools_called.append({"name": "purchasing_nav", "args": {"screen": "replies"} if replies else {}})
    rec = _reply(line, [line], "albert", True,
                 tools_called, timings, t0, s, raw_text, kind="purchasing_nav")
    rec["navigate"] = {"url": _purchasing_url(replies)}
    return rec


# "Get my <name> note" / "Go to <name> note" / "Pull up my <name> note" (2026-11-30,
# the user) and "Go to my note, <name>" (2026-12-03) open that note's edit page.
# A bare "Go to Notes" / "Go to my notes" / "Get my note" is still page_nav
# (or not a command). Optional hey/ok Albert, can you / please, my / the / a,
# "note" / "notes", called / named / titled, trailing please / now / for me
# and punctuation; pullup / pull of / goto / go 2.
_NOTE_NAV_LEAD = (
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?"
    r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:get|pull[\s-]*(?:up|of)|go\s*(?:to|too|2)|goto|go2)\s+"
)
# Suffix: "Get my weekly to do list note"
_NOTE_NAV = re.compile(
    _NOTE_NAV_LEAD
    + r"(?:(?:my|the|an?)\s+)*"
    + r"(?P<name>.+?)\s+"
    + r"notes?"
    + r"(?:\s+(?:please|now|for\s+me))?"
    + r"[\s,.!?]*$", re.I)
# Prefix: "Go to my note, weekly to do list" / "Go to my note called weekly to do list"
_NOTE_NAV_PREFIX = re.compile(
    _NOTE_NAV_LEAD
    + r"(?:(?:my|the|an?)\s+)?"
    + r"notes?"
    + r"(?:\s+(?:called|named|titled|entitled))?"
    + r"(?:\s*[,.:;]+\s*|\s+)"
    + r"(?P<name>.+?)"
    + r"(?:\s+(?:please|now|for\s+me))?"
    + r"[\s,.!?]*$", re.I)
NOTE_NAV_MISS = "I couldn't find a note called {name}."


def _note_nav_name(raw):
    """The spoken title, without leftover articles, markers or punctuation.

    A leftover bare article or courtesy word means the utterance was "Go to
    the notes" / "Get my note" / "Go to my note please": that is not a named
    note, and page_nav still opens the Notes list.
    """
    s = re.sub(r"\s+", " ", (raw or "").strip().strip(".,!?"))
    s = re.sub(r"^(?:(?:my|the|an?)\s+)+", "", s, flags=re.I).strip()
    s = re.sub(r"^(?:(?:called|named|titled|entitled)\s+)+", "", s, flags=re.I).strip()
    s = re.sub(r"\s+(?:please|now|for\s+me)$", "", s, flags=re.I).strip()
    s = s.strip(".,!?")
    if re.fullmatch(
        r"(?:my|the|an?|please|now|for\s+me|called|named|titled|entitled|"
        r"pages?|screens?|lists?)",
        s or "", re.I,
    ):
        return ""
    return s


def _note_nav_spoken(text):
    """The title in a get / go-to / pull-up-note command, or ''."""
    t = text or ""
    for pat in (_NOTE_NAV, _NOTE_NAV_PREFIX):
        m = pat.match(t)
        if not m:
            continue
        name = _note_nav_name(m.group("name"))
        if name:
            return name
    return ""


def is_note_nav(text):
    """True when 'Get / Go to / Pull up <name> note' or 'Go to my note, <name>' should be handled here."""
    return bool(_note_nav_spoken(command_form(text)))


def _note_nav_url(note_id):
    """The note's edit page; Exit comes back to Albert."""
    return _notes_url(note_id, return_to="albert")


def _resolve_note_nav(name):
    """Pick a note for a go-to / get / pull-up command.

    Returns (note, None) when one note should open, (None, [cands]) when several
    are close, or (None, None) when none match. Exact title or alias (case and
    punctuation ignored) wins first; then a clear contains or fuzzy match.
    """
    q = (name or "").strip(" .,!?")
    if not q:
        return None, None
    try:
        with connect() as conn, conn.cursor() as cur:
            hit = note_store.find_by_name(cur, q)
            if hit:
                return dict(hit), None
        cands = _note_candidates(q)
    except Exception:                                          # noqa: BLE001 -- db down
        _log({"event": "note_nav_error", "name": q})
        return None, None
    if not cands:
        return None, None
    scored = sorted(((c, _cand_score(c, q)) for c in cands), key=lambda x: -x[1])
    top, top_s = scored[0]
    second_s = scored[1][1] if len(scored) > 1 else 0.0
    if len(scored) == 1 and top_s >= 0.6:
        return top, None
    if top_s >= 0.9 or (top_s >= 0.75 and (top_s - second_s) >= 0.08):
        return top, None
    close = [c for c, s in scored if s >= 0.45] or [c for c, _s in scored]
    if len(close) == 1:
        return close[0], None
    return None, close


def _note_nav_line(title):
    return f"Opening your {title} note."


def _note_nav_turn(s, text, tools_called, timings, t0, raw_text):
    """Open a particular note by title. None: not this command (a note body is never it)."""
    if _note_open(s):
        return None
    name = _note_nav_spoken(speech_normalize.fold_command_punct(text))
    if not name:
        return None
    hit, alts = _resolve_note_nav(name)
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    if hit:
        title = hit.get("title") or name
        line = _note_nav_line(title)
        tools_called.append({"name": "note_nav", "args": {"note_id": hit.get("note_id"), "title": title}})
        rec = _reply(line, [line], "albert", True,
                     tools_called, timings, t0, s, raw_text, kind="note_nav")
        rec["navigate"] = {"url": _note_nav_url(hit["note_id"])}
        rec["note_id"] = hit["note_id"]
        rec["title"] = title
        return rec
    if alts:
        titles = "; ".join(c["title"] for c in alts)
        line = (f"I found a few notes close to {name}: {titles}. "
                "Say go to, then the full name, then note.")
        tools_called.append({"name": "note_nav", "args": {"name": name, "matches": [c["title"] for c in alts]}})
        return _reply(line, [line], "albert", True,
                      tools_called, timings, t0, s, raw_text, kind="note_nav")
    line = NOTE_NAV_MISS.format(name=name)
    tools_called.append({"name": "note_nav", "args": {"name": name}})
    return _reply(line, [line], "albert", True,
                  tools_called, timings, t0, s, raw_text, kind="note_nav")


def is_page_nav(text):
    """True when 'Go to / Pull up <home launcher>' should be handled here."""
    from blueprints import page_nav
    return page_nav.is_command(command_form(text))


def _page_nav_turn(s, text, tools_called, timings, t0, raw_text):
    """Open a green home-page launcher, or say the name is unknown. None: not this command."""
    from blueprints import page_nav
    found = page_nav.interpret(text, note_open=_note_open(s))
    if not found:
        return None
    if not found.get("ok"):
        # An unknown name may be another name or a mishearing of a real screen
        # ("blood work", "receits"): phrasing.py's screen words, then "I don't have a page".
        try:
            canon = phrasing.resolve_screen(found["name"])
            better = page_nav.interpret(canon) if canon and canon.startswith("Go to ") else None
        except Exception:                        # noqa: BLE001
            better = None
        if better and better.get("ok"):
            found = dict(better, name=found["name"])
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    args = {k: found[k] for k in ("endpoint", "label", "name") if k in found}
    tools_called.append({"name": "page_nav", "args": args})
    rec = _reply(found["line"], [found["line"]], "albert", True,
                 tools_called, timings, t0, s, raw_text, kind="page_nav")
    if found.get("url"):
        rec["navigate"] = {"url": found["url"]}
    return rec


def _money_turn(s, text, tools_called, timings, t0, raw_text):
    """Money Machine: open the screen, preview a call, confirm, or cancel.

    None when it isn't one of those. Confirm only locks a preview that voice
    already read back; the sentence that states the call never locks it.
    """
    from blueprints.money import voice_cmds
    found = voice_cmds.interpret(text, note_open=_note_open(s),
                                 answer_pending=bool(s.get("pending")))
    if not found:
        return None
    _clear_push(s)
    for k in ("notes_list", "email", "news", "labs_list"):
        s.pop(k, None)
    tools_called.append({"name": found.get("tool") or "money", "args": {}})
    rec = _reply(found["line"], [found["line"]], "albert", True, tools_called, timings, t0, s,
                 raw_text, kind=found.get("kind") or "money")
    if found.get("navigate"):
        rec["navigate"] = {"url": found["navigate"]}
    return rec


def tool_open_screen(screen="money_machine"):
    from blueprints.money.voice_cmds import NAV_LINE, navigate_url
    if (screen or "") != "money_machine":
        return {"speech": [f"I don't have a screen called {screen}."]}
    return {"speech": [NAV_LINE], "display_text": NAV_LINE, "kind": "money_nav",
            "verified": True, "navigate": {"url": navigate_url()}}


def tool_draft_call(symbol_or_name, days, direction, confidence, rationale=""):
    from blueprints.money.voice_cmds import draft_fields
    found = draft_fields(symbol_or_name, days, direction, confidence, rationale)
    out = {"speech": [found["line"]], "display_text": found["line"],
           "kind": found.get("kind"), "verified": True}
    if found.get("navigate"):
        out["navigate"] = {"url": found["navigate"]}
    return out


def tool_confirm_call():
    from blueprints.money.voice_cmds import confirm_voice
    found = confirm_voice()
    if not found:
        return {"speech": ["There isn't a call waiting. Say the call, then say confirm."],
                "verified": True}
    out = {"speech": [found["line"]], "display_text": found["line"],
           "kind": found.get("kind"), "verified": True}
    if found.get("navigate"):
        out["navigate"] = {"url": found["navigate"]}
    return out


def tool_cancel_call():
    from blueprints.money.voice_cmds import cancel_voice
    found = cancel_voice()
    if not found:
        return {"speech": ["There isn't a call waiting."], "verified": True}
    return {"speech": [found["line"]], "display_text": found["line"],
            "kind": found.get("kind"), "verified": True}


TOOLS.extend([
    {"type": "function", "function": {
        "name": "open_screen",
        "description": "Open a Hippocampus screen. money_machine: the Money Machine "
                       "(go to money machine, money machine, money screen, how are my calls doing, "
                       "show me today's brief, what did the machine say this morning).",
        "parameters": {"type": "object", "properties": {
            "screen": {"type": "string", "enum": ["money_machine"]}},
            "required": ["screen"]}}},
    {"type": "function", "function": {
        "name": "draft_call",
        "description": "Preview one of the user's paper calls. Does not lock it. "
                       "Read the speech back verbatim and wait for a separate confirm.",
        "parameters": {"type": "object", "properties": {
            "symbol_or_name": {"type": "string"},
            "days": {"type": "integer", "enum": [5, 20]},
            "direction": {"type": "string", "enum": ["up", "down"]},
            "confidence": {"type": "number"},
            "rationale": {"type": "string"}},
            "required": ["symbol_or_name", "days", "direction", "confidence", "rationale"]}}},
    {"type": "function", "function": {
        "name": "confirm_call",
        "description": "Lock the newest voice preview. Only when the user explicitly said confirm.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "cancel_call",
        "description": "Drop the newest voice preview. Only when the user said cancel.",
        "parameters": {"type": "object", "properties": {}}}},
])
DISPATCH.update({
    "open_screen": tool_open_screen,
    "draft_call": tool_draft_call,
    "confirm_call": tool_confirm_call,
    "cancel_call": tool_cancel_call,
})



# "Go to Grok ..." (2026-11-22): straight to Grok on the xAI API. No local
# database, no notes, no player / Money Machine / calendar matching: the words
# after the trigger are the question, verbatim. Also "Ask Grok ..." (already a
# Grok route) now takes this early path so no local matcher can grab it first.
# Mishearings: goto / go 2 / go too / gotta; grock / groc / grog / groke /
# growk / gronk / grawk. NOT rock / rocky / croc ("go to Rocky's") and NOT
# "growth" ("go to growth stocks" is a Money Machine sentence).
_GROK_DIRECT_WHO = r"(?:grok|grock|groc|grog|groke|growk|gronk|grawk)(?:'?s)?"
_GO_GROK = re.compile(
    r"^\s*(?:hey|hi|ok|okay)?[\s,]*"
    rf"(?:{re.escape(ask_headless.ASSISTANT_NAME)}[\s,.:!]*)?"
    r"(?:(?:please|now)[\s,]+)?"
    r"(?:(?:go\s*(?:to|too|2)|goto|gotta)[\s,.:!\-]*"
    rf"{_GROK_DIRECT_WHO}"
    r"(?![\s\-]*slacks?\b)"                         # "Go to Grok Slack" is the Slack route
    r"(?:[\s,.:!\-]+(?:and|&)(?:[\s,]+(?:ask|tell\s+me|find\s+out))?)?"
    # "Ask Grok" as Whisper hears it (ask rock / ask brock / asked croc ...):
    # the router's own list (2026-11-25, the user: Ask Grok goes straight to Grok).
    r"|ask(?:ed|ing)?[\s,.:]+"
    rf"{ask_headless._GROK_WHO}"
    r"(?![\s\-]*slacks?\b))"                        # "Ask Grok Slack" stays the Slack route
    r"(?=$|[\s,.:;!?\-])[\s,.:;!?\-]*", re.I)


def grok_direct(text):
    """-> the question after "Go to Grok" / "Ask Grok" ('' if none), or None."""
    raw = text or ""
    m = _GO_GROK.match(speech_normalize.fold_command_punct(raw))
    if not m:
        return None
    if not re.search(r"\bgo|goto|gotta", m.group(0), re.I):
        # "Ask Grok ...": the router's own reading, so "Ask Grok about my labs"
        # keeps sending that data as context (the normal path handles it).
        backend, q, ctx = ask_headless.route(raw)
        if backend != "grok" or ctx:
            return None
        return q.strip()
    q = speech_normalize.command_remainder(raw, m.end())
    q = re.sub(r"^(?:and|&)[\s,]+(?:ask[\s,]+|tell\s+me[\s,]+)?", "", q, flags=re.I).strip()
    if re.match(r"(?:if|whether)\b", q, re.I):
        q = "I want to know " + q
    return q


def _grok_direct_turn(s, question, tools_called, timings, t0, raw_text):
    """Same as the "Ask Grok" branch of the router, without anything local first."""
    _clear_push(s)
    s.pop("ask_next", None)
    s["route"] = "grok"
    timings["route"] = round((time.perf_counter() - t0) * 1000)
    if not question:
        s["ask_next"] = ("grok", time.time())
        tools_called.append({"name": "go_to_grok", "args": {"question": ""}})
        return _reply("What should I ask Grok?", ["What should I ask Grok?"], "grok", True, tools_called,
                      timings, t0, s, raw_text, kind="ask_what")
    history = [m for m in s["messages"] if m["role"] in ("user", "assistant")]
    r = headless().ask_cloud(question, "grok", False, history, spoken=True)
    _remember_cloud(s, question, r)
    tools_called.append({"name": "ask_grok", "args": {"question": question, "with_context": False, "direct": True}})
    _remember(s, "user", question); _remember(s, "assistant", r["display_text"][:2000])
    return _reply(r["display_text"], r["speech"], "grok", r["verified"], tools_called, timings, t0, s, raw_text,
                  kind=r["kind"])


# "Go to Slack Grok ..." (and "Go to Grok Slack"): the same early bypass as
# "Go to Grok", but the Slack agent (slack_bridge, #albert-to-albert), not the
# xAI API. Spellings are the ones Ask already accepts for that agent
# (ask_headless._GROK_WHO + slack, either order, including "GrokSlack").
# "Ask Slack Grok" is the ask-shaped twin and takes this path too. Speech
# cleanup rewrites that, and "Ask Grok Slack", to "ask Grok Slack" before
# this runs, so both word orders (with a space or hyphen) are caught here.
# Left on the ordinary route, which already reaches Slack later: "Ask Slack",
# the one-word "Ask GrokSlack", and "Albert, Slack, ...".
# Checked before grok_direct so "Go to Grok Slack" is not sent to the API
# with the question "Slack ...".
_SLACK_WORD = r"slacks?"
_SLACK_GROK_PAIR = (
    rf"(?:{_SLACK_WORD}[\s\-]*{ask_headless._GROK_WHO}"
    rf"|{ask_headless._GROK_WHO}[\s\-]*{_SLACK_WORD})")
_GO_SLACK_GROK = re.compile(
    r"^\s*(?:hey|hi|ok|okay)?[\s,]*"
    rf"(?:{re.escape(ask_headless.ASSISTANT_NAME)}[\s,.:!]*)?"
    r"(?:(?:please|now)[\s,]+)?"
    r"(?:"
    r"(?:(?:go\s*(?:to|too|2)|goto|gotta)[\s,.:!\-]*)"
    rf"{_SLACK_GROK_PAIR}"
    r"(?:[\s,.:!\-]+(?:and|&)(?:[\s,]+(?:ask|tell\s+me|find\s+out))?)?"
    r"|(?:ask(?:ed|ing)?|use)[\s,.:]+"
    rf"(?:{_SLACK_WORD}[\s\-]+{ask_headless._GROK_WHO}|{ask_headless._GROK_WHO}[\s\-]+{_SLACK_WORD})"
    r")"
    r"(?=$|[\s,.:;!?\-])[\s,.:;!?\-]*", re.I)
_ASK_NEXT_CANCEL = re.compile(
    r"^\W*(?:never\s*mind|cancel|stop|forget\s+it|nothing|no)\b", re.I)


def slack_grok_direct(text):
    """-> the question after "Go to Slack Grok" / "Go to Grok Slack" / "Ask Slack Grok"
    ('' if there is none), or None."""
    raw = text or ""
    m = _GO_SLACK_GROK.match(speech_normalize.fold_command_punct(raw))
    if not m:
        return None
    if not re.search(r"\bgo|goto|gotta", m.group(0), re.I):
        # "Ask Slack Grok ...": the router's own reading, so "about my labs"
        # keeps sending that data as context (the normal path handles it).
        backend, q, ctx = ask_headless.route(raw)
        if backend != "grokslack" or ctx:
            return None
        return q.strip()
    q = speech_normalize.command_remainder(raw, m.end())
    q = re.sub(r"^(?:and|&)[\s,]+(?:ask[\s,]+|tell\s+me[\s,]+)?", "", q, flags=re.I).strip()
    if re.match(r"(?:if|whether)\b", q, re.I):
        q = "I want to know " + q
    return q


def _slack_grok_direct_turn(s, question, tools_called, timings, t0, raw_text, on_hold=None):
    """Same as the GrokSlack branch of the router, without anything local first."""
    _clear_push(s)
    s.pop("ask_next", None)
    s["route"] = "grokslack"
    timings["route"] = round((time.perf_counter() - t0) * 1000)
    if not question:
        s["ask_next"] = ("grokslack_direct", time.time())
        tools_called.append({"name": "go_to_slack_grok", "args": {"question": ""}})
        line = "What should I ask Grok Slack?"
        return _reply(line, [line], "grokslack", True, tools_called, timings, t0, s, raw_text, kind="ask_what")
    out = _slack_ask(s, question, False, on_hold=on_hold)
    tools_called.append({"name": "ask_grokslack", "args": {
        "question": question, "with_context": False, "direct": True}})
    display = out.get("display_text") or out["speech"][0]
    _remember(s, "user", question); _remember(s, "assistant", display[:2000])
    return _reply(display, out["speech"], "grokslack", False, tools_called, timings, t0, s, raw_text,
                  kind=out["kind"])


# ---------------------------------------------------------------- list my <anything> (2026-12-05)
# "List my playlists", "list my vendors", "list my receipts" ... without a
# handler per word. list_catalog.py holds a whitelist of sources (fixed,
# read-only SELECTs as ask_readonly) plus note-title groups ("Playlist ..."
# notes -> "playlists", spoken by canonical name). Two hooks:
#   early  (_catalog_list_turn, right after the lab-reports list): only nouns
#          the catalog resolves deterministically and no older handler owns,
#          plus next / previous / stop while one of these lists is up;
#   miss   (_catalog_miss_turn, in the local fast path after hl.albert
#          declined): Qwen picks a catalog key (JSON, validated; never SQL),
#          then fuzzy note titles, then "I don't have a list called X ...
#          Push it to Grok, sir?" through the usual push flow.
# Notes, lab reports, email, meds, stocks, orders, routines, exercises and
# workouts keep their own paths exactly as before (list_catalog.OWNED_HEADS).
import list_catalog                      # noqa: E402

LIST_PAGER_TTL_S = 600
_LIST_MUSIC_NAV = re.compile(r"\b(?:10|ten|page|ones|list|more|previous|prev|back)\b", re.I)


def _catalog_page(s, listing, offset, tools_called, timings, t0, raw_text, lead=""):
    size = list_catalog.PAGE
    total = listing["total"]
    offset = max(0, min(int(offset or 0), ((total - 1) // size) * size)) if total else 0
    speech, display, page = list_catalog.page_speech(listing, offset, size)
    if lead:
        speech, display = lead + " " + speech, lead + "\n" + display
    s["list_pager"] = ({"listing": listing, "offset": offset, "at": time.time()}
                       if total > size else None)
    tools_called.append({"name": "list_catalog",
                         "args": {"source": listing["key"], "offset": offset, "via": listing.get("via")},
                         "result": {"total": total}})
    note_refs = [{"note_id": i["note_id"], "title": i.get("title") or i["name"]}
                 for i in page if i.get("note_id")]
    rec = _reply(display, [speech], "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="list_page", notes=note_refs or None)
    rec["list_page"] = {"key": listing["key"], "label": listing["label"], "offset": offset, "total": total,
                        "items": page, "via": listing.get("via"),
                        "has_next": offset + len(page) < total, "has_prev": offset > 0}
    return rec


# More ways of saying a command, typed or spoken (2026-12-14): phrasing.py.
# Layer 2 (rephrase) runs after every exact command and re-runs the canonical phrase;
# layer 3 (a local model picking one intent from a fixed catalog) only runs when the
# local Ask found nothing, before "Push it, sir?". Data-changing intents always ask
# first; mail, exit and shutdown are not in the catalog at all.
import phrasing                           # noqa: E402

INTENT_CONFIRM_S = 90                     # a "Did you mean ...?" waits this long for yes / no
_PHRASING_VIEW = re.compile(
    r"^\s*(?:(?:hey|hi|ok|okay)[\s,]+)?(?:albert[\s,.:!?]*)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:(?:show|list|read|give|tell|pull\s+up|get)(?:\s+me)?\s+(?:the\s+|my\s+|all\s+(?:the\s+)?)?"
    r"(?:unmatched|unrecognized|unrecognised|fallback|missed|misunderstood|unknown)\s+"
    r"(?:phrases?|commands?|sentences?|log)(?:\s+log)?"
    r"|what\s+(?:didn't|did\s+not)\s+you\s+understand)[\s.!?]*$", re.I)


def is_phrasing_view(text):
    return bool(_PHRASING_VIEW.match(command_form(text or "")))


def _phrasing_view_turn(s, text, tools_called, timings, t0, raw_text):
    """'Show unmatched phrases': the layer-3 log, newest first. None: not this command."""
    if _note_open(s) or s.get("pending") or not is_phrasing_view(text):
        return None
    display, speech = phrasing.log_view(10)
    _clear_push(s)
    tools_called.append({"name": "phrasing_log", "args": {}})
    rec = _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text, kind="phrasing_log")
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


def _rerun_as(session_id, s, canonical, raw_text, on_hold, push_ask, via, info=None):
    """Run the canonical phrase through the normal routing, once (no rephrase or fallback inside)."""
    s["phrasing_depth"] = s.get("phrasing_depth", 0) + 1
    try:
        rec = turn(session_id, canonical, on_hold=on_hold, push_ask=push_ask)
    finally:
        s["phrasing_depth"] = max(0, s.get("phrasing_depth", 1) - 1)
    rec["understood_as"] = {"said": raw_text, "as": canonical, "via": via}
    rec.setdefault("tools_called", []).insert(0, {"name": "phrasing", "args": {"via": via, "as": canonical, **(info or {})}})
    return rec


def _rephrase_turn(session_id, s, text, raw_text, on_hold, push_ask, tools_called, timings, t0):
    """Layer 2: a known command said another way. None: nothing to rephrase."""
    if _note_open(s) or s.get("phrasing_depth") or s.get("pending") not in (None, "push"):
        return None
    try:
        hit = phrasing.rephrase(command_form(text))
    except Exception as e:                       # noqa: BLE001 -- never break the turn over this
        _log({"event": "phrasing_error", "error": repr(e)[:300]})
        return None
    if not hit or phrasing._norm(hit["canonical"]) == phrasing._norm(command_form(text)):
        return None
    _clear_push(s)
    return _rerun_as(session_id, s, hit["canonical"], raw_text or text, on_hold, push_ask, "rephrase",
                     {"rule": hit["rule"]})


def _intent_fallback_turn(session_id, s, question, raw_text, on_hold, push_ask, tools_called, timings, t0):
    """Layer 3: the local model picks one catalog intent, or none. None: carry on as before."""
    if s.get("phrasing_depth") or _note_open(s) or not phrasing.enabled():
        return None
    words = (question or "").split()
    if not words or len(words) > phrasing.MAX_WORDS:
        return None
    said = raw_text or question
    c = phrasing.classify(question, on_warmup=getattr(on_hold, "warmup", None))
    timings["llm"] = timings.get("llm", 0) + c["ms"]
    entry = {"phrase": said, "model": c["model"], "ms": c["ms"]}
    if c["obj"] is None:
        phrasing.log_event({**entry, "intent": None, "outcome": "error", "error": c["error"]})
        tools_called.append({"name": "intent_fallback", "args": {"error": c["error"], "ms": c["ms"]}})
        return None
    v, why = phrasing.validate(c["obj"])
    if v is None:
        phrasing.log_event({**entry, "intent": None, "outcome": "invalid", "reason": why, "raw": c["raw"]})
        tools_called.append({"name": "intent_fallback", "args": {"invalid": why, "ms": c["ms"]}})
        return None
    action = phrasing.decide(v)
    entry.update(intent=v["intent"], slots=v["slots"], canonical=v["canonical"], confidence=v["confidence"],
                 runner_up=v["runner_up"], runner_up_confidence=v["runner_up_confidence"])
    tools_called.append({"name": "intent_fallback", "args": {"intent": v["intent"], "confidence": v["confidence"],
                                                              "action": action, "ms": c["ms"]}})
    if action == "none":
        phrasing.log_event({**entry, "outcome": "none" if v["intent"] == "none" else "low_confidence"})
        return None
    if action == "clarify":
        line = phrasing.clarify_line(v)
        s["pending"] = "intent_confirm"
        s["intent_confirm"] = {"canonical": v["canonical"], "intent": v["intent"], "phrase": said,
                               "confidence": v["confidence"], "changes_data": v["changes_data"], "at": time.time()}
        phrasing.log_event({**entry, "outcome": "asked"})
        _remember(s, "user", question); _remember(s, "assistant", line)
        return _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text, kind="intent_clarify")
    phrasing.log_event({**entry, "outcome": "ran"})
    rec = _rerun_as(session_id, s, v["canonical"], said, on_hold, push_ask, "fallback",
                    {"intent": v["intent"], "confidence": v["confidence"], "ms": c["ms"]})
    rec["display_text"] = f"(Understood as: {v['canonical']})\n" + (rec.get("display_text") or "")
    return rec


def _intent_confirm_turn(session_id, s, text, raw_text, on_hold, push_ask, tools_called, timings, t0):
    """The yes / no after 'Did you mean ...?'. Anything else drops the question and routes normally."""
    pend = s.pop("intent_confirm", None) or {}
    s["pending"] = None
    base = {"phrase": pend.get("phrase"), "intent": pend.get("intent"), "canonical": pend.get("canonical"),
            "confidence": pend.get("confidence")}
    if not pend.get("canonical") or time.time() - pend.get("at", 0) > INTENT_CONFIRM_S:
        phrasing.log_event({**base, "outcome": "expired"})
        return None
    if phrasing.is_yes(text):
        phrasing.log_event({**base, "outcome": "confirmed"})
        return _rerun_as(session_id, s, pend["canonical"], pend.get("phrase") or raw_text, on_hold, push_ask,
                         "confirmed", {"intent": pend.get("intent")})
    if phrasing.is_no(text):
        phrasing.log_event({**base, "outcome": "declined"})
        line = "All right, sir. Say it another way, or ask me directly."
        return _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text, kind="intent_declined")
    phrasing.log_event({**base, "outcome": "dropped"})
    return None


# "Did I take <drug> yesterday / on December 10 / this week?" (2026-12-14): med_taken.py.
import med_taken                          # noqa: E402


def _med_taken_turn(s, text, tools_called, timings, t0, raw_text):
    """Did I take a drug on a day or over a range, from the drug daily log (read-only,
    Manila dates). None: not this command, or the database is unavailable."""
    if _note_open(s) or s.get("pending"):
        return None
    try:
        out = med_taken.answer(command_form(text))
    except Exception as e:                       # noqa: BLE001 -- DB trouble: leave it to the old flow
        _log({"event": "med_taken_error", "error": repr(e)[:300]})
        return None
    if out is None:
        return None
    display, speech, parsed = out
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    _clear_push(s)
    tools_called.append({"name": "med_taken", "args": {"drug": parsed["phrase"], "when": parsed["label"]}})
    rec = _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="med_taken")
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


# ---------------------------------------------------------------- Google Calendar (2026-12-14)
# gcal.py (API + sign-in), gcal_parse.py (dates and the command sentences) and
# blueprints/gcal_page.py (the Calendar page). Reading needs no confirmation. Adding an
# event, "remind me ...", moving and deleting are drafted first, said back in words with the
# exact Manila date and time, and written to Google only after a yes. Deleting is never
# reachable from the phrasing fallback (phrasing.py has no such intent).
import gcal                               # noqa: E402
import gcal_parse                         # noqa: E402

CAL_CONFIRM_S = 120                       # a waiting calendar question lapses after this
CAL_NOT_CONNECTED = ("Google Calendar isn't connected yet, sir. Open the Calendar page and press "
                     "Connect Google Calendar.")
_CAL_CANCEL = re.compile(r"^\s*(?:no|nope|cancel|never\s*mind|forget\s+it|stop|don't|do\s+not|skip\s+it)\b[\s.!,]*(?:sir|albert|thanks)?[\s.!]*$", re.I)


def _cal_say(s, display, speech, kind, tools_called, timings, t0, raw_text, text, op=None):
    _clear_push(s)
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    tools_called.append({"name": "calendar", "args": {"op": op or kind}})
    rec = _reply(display, speech if isinstance(speech, list) else [speech], "albert", True, tools_called, timings, t0, s,
                 raw_text, kind=kind)
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


def _cal_rem_words(reminders, all_day=False):
    if reminders is None:
        return "your calendar's usual reminder"
    if not reminders:
        return "no reminder"
    bits = []
    for method, mins in reminders:
        kind = "an e-mail" if method == "email" else "a pop-up"
        if mins == 0:
            bits.append(f"{kind} at the start")
        elif mins % 1440 == 0:
            n = mins // 1440
            bits.append(f"{kind} {n} day{'s' if n != 1 else ''} before")
        elif mins % 60 == 0:
            n = mins // 60
            bits.append(f"{kind} {n} hour{'s' if n != 1 else ''} before")
        else:
            bits.append(f"{kind} {mins} minutes before")
    return " and ".join(bits)


def _cal_event_short(e, with_day=False):
    s = e["start"]
    if e["all_day"]:
        when = "all day"
    else:
        when = gcal_parse.fmt_time(s)
    if with_day:
        d = s.date() if isinstance(s, datetime.datetime) else s
        when = d.strftime("%a %b ") + str(d.day) + (", " + when if not e["all_day"] else " (all day)")
    return f"{when}: {e['title']}"


def _cal_read(cmd, now):
    """(display, speech) for a read command. Raises gcal.NotConnected / gcal.CalError."""
    if cmd.get("next"):
        horizon = now + datetime.timedelta(days=90)
        evs = [e for e in gcal.list_events(now, horizon, limit=10)
               if e["all_day"] or (e["end"] or e["start"]) > now]
        if not evs:
            return "Nothing coming up in the next 90 days.", ["Nothing coming up in the next ninety days."]
        e = evs[0]
        line = "Your next one: " + _cal_event_short(e, with_day=True)
        return line, [line]
    start, end, label = cmd["range"]
    evs = gcal.list_events(start, end, limit=100)
    if not evs:
        line = f"Nothing on your calendar {label}." if label not in ("tonight",) else "Nothing on your calendar tonight."
        return line, [line]
    by, order = {}, []
    for e in evs:
        d = e["start"].date() if isinstance(e["start"], datetime.datetime) else e["start"]
        if d not in by:
            by[d] = []
            order.append(d)
        by[d].append(e)
    lines = [f"Your calendar, {label} ({len(evs)} event{'s' if len(evs) != 1 else ''}):"]
    for d in order:
        fd = gcal_parse.fmt_day(d, now)
        lines.append((fd.capitalize() + ", " if fd in ("today", "tomorrow") else "") + d.strftime("%a %b ") + str(d.day) + ":")
        for e in by[d][:15]:
            lines.append("  " + _cal_event_short(e))
        if len(by[d]) > 15:
            lines.append(f"  and {len(by[d]) - 15} more")
    shown = evs[:6]
    spoken = f"You have {len(evs)} event{'s' if len(evs) != 1 else ''} {label}. " + ". ".join(
        (e["title"] + (" all day" if e["all_day"] else " at " + gcal_parse.fmt_time(e["start"]))) +
        ((" on " + gcal_parse.fmt_day((e["start"].date() if isinstance(e["start"], datetime.datetime) else e["start"]), now))
         if len(order) > 1 else "") for e in shown) + "."
    if len(evs) > len(shown):
        spoken += f" And {len(evs) - len(shown)} more on screen."
    return "\n".join(lines), [spoken]


def _cal_new_draft(cmd, now, title=None, when=None):
    """(draft, problem). draft = the pending dict for a create / remind; problem = a line to say."""
    is_rem = cmd["op"] == "remind"
    title = (title if title is not None else cmd.get("title") or "").strip()
    when = when or cmd["when"]
    if when["has_time"]:
        start, all_day = when["start"], False
    elif when["has_date"]:
        d = when["date"]
        if is_rem:
            start, all_day = datetime.datetime.combine(d, datetime.time(gcal_parse.DEFAULT_REMINDER_HOUR, 0), gcal_parse.MANILA), False
        else:
            start, all_day = d, True
    else:
        return None, "need_when"
    if not all_day and start < now - datetime.timedelta(minutes=1):
        return None, "That time has already passed, sir. Say it again with a later time."
    if all_day and start < now.date():
        return None, "That day has already passed, sir. Say it again with a later day."
    end = None
    if not all_day:
        end = when.get("end") or start + datetime.timedelta(minutes=gcal_parse.DEFAULT_REMINDER_MIN if is_rem else (when.get("duration_min") or gcal_parse.DEFAULT_EVENT_MIN))
    if when.get("reminders"):
        rem = list(when["reminders"])
    elif is_rem:
        rem = [("popup", 0)]
    elif all_day:
        rem = None
    else:
        rem = [("popup", 10)]
    return {"kind": "create", "title": gcal_parse.cap(title), "start": start, "end": end, "all_day": all_day,
            "reminders": rem, "is_reminder": is_rem, "defaulted_time": bool(is_rem and not when["has_time"])}, None


def _cal_preview(d):
    w = gcal_parse.fmt_when(d["start"], d["all_day"], d["end"] if not d["is_reminder"] else None)
    if d["is_reminder"]:
        extra = " (I picked 9 AM)" if d.get("defaulted_time") else ""
        return (f"Remind you: \u201c{d['title']}\u201d on {w}{extra}, with {_cal_rem_words(d['reminders'])}. "
                "It goes on your Google Calendar. Say yes to add it, or no.")
    return (f"Add \u201c{d['title']}\u201d to your Google Calendar on {w}, with {_cal_rem_words(d['reminders'])}? "
            "Say yes to add it, or no.")


def _cal_set_pending(s, d):
    d["at"] = time.time()
    s["cal_pending"] = d


def _cal_ask(s, kind, cmd, line, tools_called, timings, t0, raw_text, text):
    s["cal_pending"] = {"kind": kind, "cmd": cmd, "at": time.time(), "tries": 0}
    return _cal_say(s, line, [line], "calendar_ask", tools_called, timings, t0, raw_text, text, op=cmd["op"])


def _cal_offer(s, d, tools_called, timings, t0, raw_text, text, op):
    _cal_set_pending(s, d)
    line = _cal_preview(d)
    return _cal_say(s, line, [line], "calendar_confirm", tools_called, timings, t0, raw_text, text, op=op)


def _cal_find(cmd, now):
    when = cmd["when"]
    # for a move, the date in the sentence is where it goes, not where it is now
    day = when["date"] if (cmd.get("op") == "delete" and when.get("has_date") and when.get("date_explicit")) else None
    start = datetime.datetime.combine(now.date(), datetime.time(0), gcal_parse.MANILA)
    return gcal.find_events(cmd["ref"], start, start + datetime.timedelta(days=90), day=day)


def _cal_after_find(s, cmd, evs, now, tools_called, timings, t0, raw_text, text):
    op = cmd["op"]
    if not evs:
        line = f"I can't find an event like \u201c{cmd['ref']}\u201d in the next 90 days, sir."
        return _cal_say(s, line, [line], "calendar_none", tools_called, timings, t0, raw_text, text, op=op)
    if len(evs) > 1:
        evs = evs[:5]
        lines = [f"{i + 1}. {_cal_event_short(e, with_day=True)}" for i, e in enumerate(evs)]
        line = "I found " + str(len(evs)) + " that fit:\n" + "\n".join(lines) + "\nSay the number, or cancel."
        s["cal_pending"] = {"kind": "choose", "cmd": cmd, "events": evs, "at": time.time()}
        return _cal_say(s, line, [f"I found {len(evs)} that fit. Say the number, or cancel."], "calendar_choose",
                        tools_called, timings, t0, raw_text, text, op=op)
    return _cal_offer_change(s, cmd, evs[0], now, tools_called, timings, t0, raw_text, text)


def _cal_offer_change(s, cmd, e, now, tools_called, timings, t0, raw_text, text):
    old = gcal_parse.fmt_when(e["start"], e["all_day"], e["end"])
    if cmd["op"] == "delete":
        d = {"kind": "delete", "event": e}
        _cal_set_pending(s, d)
        line = f"Delete \u201c{e['title']}\u201d ({old}) from your Google Calendar? Say yes to delete it, or no."
        return _cal_say(s, line, [line], "calendar_confirm", tools_called, timings, t0, raw_text, text, op="delete")
    when = cmd["when"]
    if e["all_day"] and not when["has_time"]:
        start, end, all_day = when["date"], None, True
    else:
        base = e["start"] if isinstance(e["start"], datetime.datetime) else datetime.datetime.combine(e["start"], datetime.time(9), gcal_parse.MANILA)
        dur = (e["end"] - e["start"]) if (e["end"] and isinstance(e["start"], datetime.datetime)) else datetime.timedelta(minutes=60)
        day = when["date"] if when.get("date_explicit") else base.date()
        tm = when["start"].timetz().replace(tzinfo=None) if when["has_time"] else base.timetz().replace(tzinfo=None)
        start = datetime.datetime.combine(day, tm, gcal_parse.MANILA)
        end, all_day = start + dur, False
    if not all_day and start < now - datetime.timedelta(minutes=1):
        line = "That time has already passed, sir. Say it again with a later time."
        return _cal_say(s, line, [line], "calendar_none", tools_called, timings, t0, raw_text, text, op="move")
    d = {"kind": "update", "event": e, "start": start, "end": end, "all_day": all_day}
    _cal_set_pending(s, d)
    new = gcal_parse.fmt_when(start, all_day, end)
    line = f"Move \u201c{e['title']}\u201d from {old} to {new}? Say yes to move it, or no."
    return _cal_say(s, line, [line], "calendar_confirm", tools_called, timings, t0, raw_text, text, op="move")


def _cal_problem_line(ex):
    if isinstance(ex, gcal.NotConnected):
        msg = str(ex)
        return CAL_NOT_CONNECTED if msg in ("", "not connected", "no client file") else f"{msg}"
    if isinstance(ex, gcal.CalError):
        return f"Google Calendar wouldn't do that, sir: {ex}"
    return "Something went wrong with Google Calendar, sir. Nothing was changed."


# "View original" by voice (2026-12-15): "show me the original of receipt 3",
# "show the original lab report 5", "open the original document 2", or just
# "show me the original" right after lab reports were shown.
_ORIGINAL_CMD = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|hey|albert|please|now|so)[\s,]+)*"
    r"(?:show|view|open|see|display|pull\s+up|bring\s+up|get)(?:\s+me)?\s+(?:the\s+|my\s+)?"
    r"original(?:\s+(?:file|image|photo|picture|scan|copy))?"
    r"(?:\s+(?:of|for))?"
    r"(?:\s+(?:the\s+)?(?P<area>receipt|lab\s+report|lab|report|document|doc))?"
    r"(?:\s+(?:number|no\.?|id|#))?\s*(?P<num>\d{1,6})?"
    r"[\s,]*(?:please|sir)?[\s.!?]*$", re.I)


def _original_turn(s, text, tools_called, timings, t0, raw_text):
    m = _ORIGINAL_CMD.match(text or "")
    if not m:
        return None
    import originals
    area = (m.group("area") or "").lower()
    num = m.group("num")
    area = {"receipt": "receipt", "document": "document", "doc": "document"}.get(area) or ("lab" if area else None)
    label = {"receipt": "receipt", "lab": "lab report", "document": "document"}

    def say(line, kind="original", url=None):
        tools_called.append({"name": "original", "args": {"area": area, "id": num}})
        rec = _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
        if url:
            rec["navigate"] = {"url": url}
        _remember(s, "user", raw_text or text); _remember(s, "assistant", line[:500])
        return rec

    if num and area:
        rid = int(num)
        if originals.available(area, rid):
            return say(f"Opening the original of {label[area]} {rid}, sir.", url=f"/original/{area}/{rid}")
        return say(f"The original of {label[area]} {rid} is not available, sir.", "original_missing")
    if num and not area:
        return say("Which original, sir? Say, for example, \"show me the original of receipt " + num + "\".", "original_which")
    # no number: use the lab reports just shown
    labs = ((s.get("cards") or {}).get("lab") or [])
    ids = []
    for url, _t in labs:
        mm = re.search(r"/labs/report/(\d+)", url or "")
        if mm:
            ids.append(int(mm.group(1)))
    if len(ids) == 1:
        if originals.available("lab", ids[0]):
            return say("Opening the original of that lab report, sir.", url=f"/original/lab/{ids[0]}")
        return say("The original of that lab report is not available, sir.", "original_missing")
    if len(ids) > 1:
        return say("Which lab report, sir? Say \"show me the original of lab report\" and its record number.", "original_which")
    return say("Which original, sir? Say, for example, \"show me the original of receipt 3\", "
               "\"... of lab report 5\" or \"... of document 2\".", "original_which")


def _calendar_turn(s, text, tools_called, timings, t0, raw_text):
    """A calendar sentence: read, add, remind, move or delete. None: not one."""
    if _note_open(s) or s.get("pending") not in (None, "push", "intent_confirm"):
        return None
    now = datetime.datetime.now(gcal_parse.MANILA)
    try:
        cmd = gcal_parse.parse_command(split_do_it(text)[0], now)
    except Exception as e:                       # noqa: BLE001 -- never break the turn over a parser slip
        _log({"event": "calendar_parse_error", "error": repr(e)[:300]})
        return None
    if cmd is None:
        return None
    op = cmd["op"]
    say = lambda line, kind, speech=None: _cal_say(s, line, speech or [line], kind, tools_called, timings, t0, raw_text, text, op=op)  # noqa: E731
    try:
        if op == "repeat_unsupported":
            return say("I can only make single events, sir. For a repeating one, set it up in Google Calendar itself.", "calendar_none")
        if not gcal.connected():
            return say(CAL_NOT_CONNECTED, "calendar_not_connected")
        if op == "read":
            display, speech = _cal_read(cmd, now)
            return _cal_say(s, display, speech, "calendar_read", tools_called, timings, t0, raw_text, text, op="read")
        if op in ("create", "remind"):
            if not cmd.get("title"):
                return _cal_ask(s, "need_title", cmd, "What should I call it, sir?" if op == "create" else "What should I remind you about, sir?",
                                tools_called, timings, t0, raw_text, text)
            d, why = _cal_new_draft(cmd, now)
            if d is None and why == "need_when":
                return _cal_ask(s, "need_when", cmd, "When, sir? Say a day and a time, like tomorrow at 3 PM.",
                                tools_called, timings, t0, raw_text, text)
            if d is None:
                return say(why, "calendar_none")
            return _cal_offer(s, d, tools_called, timings, t0, raw_text, text, op)
        if op in ("delete", "move"):
            evs = _cal_find(cmd, now)
            return _cal_after_find(s, cmd, evs, now, tools_called, timings, t0, raw_text, text)
    except (gcal.NotConnected, gcal.CalError) as ex:
        return say(_cal_problem_line(ex), "calendar_error")
    except Exception as ex:                      # noqa: BLE001
        _log({"event": "calendar_error", "error": repr(ex)[:300]})
        return say(_cal_problem_line(ex), "calendar_error")
    return None


def _cal_execute(s, p, now):
    """Write the confirmed change. Returns the line to say."""
    k = p["kind"]
    if k == "create":
        e = gcal.create_event(p["title"], p["start"], p["end"], p["all_day"], p["reminders"],
                              description="Added by Albert.", kind="reminder" if p["is_reminder"] else "event")
        w = gcal_parse.fmt_when(e["start"], e["all_day"], e["end"] if not p["is_reminder"] else None)
        _log({"event": "calendar_created", "reminder": p["is_reminder"]})
        return (f"Done. I'll remind you: \u201c{e['title']}\u201d on {w}." if p["is_reminder"]
                else f"Added \u201c{e['title']}\u201d on {w}.")
    if k == "update":
        e = gcal.update_event(p["event"]["id"], start=p["start"], end=p["end"], all_day=p["all_day"])
        _log({"event": "calendar_moved"})
        return f"Moved \u201c{e['title']}\u201d to {gcal_parse.fmt_when(e['start'], e['all_day'], e['end'])}."
    if k == "delete":
        gcal.delete_event(p["event"]["id"])
        _log({"event": "calendar_deleted"})
        return f"Deleted \u201c{p['event']['title']}\u201d."
    return "Nothing was changed."


def _cal_confirm_turn(s, text, tools_called, timings, t0, raw_text):
    """The answer to a waiting calendar question. None: it was something else (drop and route normally)."""
    p = s.get("cal_pending")
    if not p:
        return None
    if time.time() - p.get("at", 0) > CAL_CONFIRM_S:
        s.pop("cal_pending", None)
        return None
    now = datetime.datetime.now(gcal_parse.MANILA)
    say = lambda line, kind: _cal_say(s, line, [line], kind, tools_called, timings, t0, raw_text, text, op=p["kind"])  # noqa: E731
    plain = split_do_it(text)[0]
    k = p["kind"]
    if k in ("create", "update", "delete"):
        if phrasing.is_yes(plain):
            s.pop("cal_pending", None)
            try:
                return say(_cal_execute(s, p, now), "calendar_done")
            except (gcal.NotConnected, gcal.CalError) as ex:
                return say(_cal_problem_line(ex) + " Nothing was changed.", "calendar_error")
            except Exception as ex:              # noqa: BLE001
                _log({"event": "calendar_error", "error": repr(ex)[:300]})
                return say(_cal_problem_line(ex), "calendar_error")
        if phrasing.is_no(plain) or _CAL_CANCEL.match(plain):
            s.pop("cal_pending", None)
            return say("All right, sir. Nothing was changed.", "calendar_cancelled")
        s.pop("cal_pending", None)               # something else: a new sentence
        return None
    if _CAL_CANCEL.match(plain) or phrasing.is_no(plain):
        s.pop("cal_pending", None)
        return say("All right, sir. Nothing was changed.", "calendar_cancelled")
    if k == "choose":
        t = plain.lower()
        m = re.search(r"\b(\d)\b", t) or re.search(r"\b(" + "|".join(_ORD) + r")\b", t)
        idx = (int(m.group(1)) if m and m.group(1).isdigit() else (_ORD.get(m.group(1)) if m else None))
        if idx is None and re.search(r"\blast\b", t):
            idx = len(p["events"])
        if idx is None or not 1 <= idx <= len(p["events"]):
            s.pop("cal_pending", None)
            return None
        s.pop("cal_pending", None)
        return _cal_offer_change(s, p["cmd"], p["events"][idx - 1], now, tools_called, timings, t0, raw_text, text)
    if k == "need_title":
        s.pop("cal_pending", None)
        cmd = dict(p["cmd"])
        cmd["title"] = gcal_parse.cap(plain.strip(" .!?"))
        d, why = _cal_new_draft(cmd, now)
        if d is None and why == "need_when":
            return _cal_ask(s, "need_when", cmd, "When, sir? Say a day and a time, like tomorrow at 3 PM.",
                            tools_called, timings, t0, raw_text, text)
        if d is None:
            return say(why, "calendar_none")
        return _cal_offer(s, d, tools_called, timings, t0, raw_text, text, cmd["op"])
    if k == "need_when":
        _, when = gcal_parse.extract(plain, now)
        if not (when["has_date"] or when["has_time"]):
            if p.get("tries", 0) >= 1:
                s.pop("cal_pending", None)
                return None
            p["tries"] = p.get("tries", 0) + 1
            p["at"] = time.time()
            return say("I didn't catch the day or time, sir. Try, tomorrow at 3 PM.", "calendar_ask")
        s.pop("cal_pending", None)
        d, why = _cal_new_draft(p["cmd"], now, when=when)
        if d is None:
            return say(why if why != "need_when" else "I didn't catch the day or time, sir.", "calendar_none")
        return _cal_offer(s, d, tools_called, timings, t0, raw_text, text, p["cmd"]["op"])
    s.pop("cal_pending", None)
    return None


# "List / Compute / Give all my expenses [for <month>]" (2026-12-13): expense_report.py.
import expense_report                     # noqa: E402


def _expense_report_turn(s, text, tools_called, timings, t0, raw_text):
    """Receipts + paid purchases, totals-only lines, grand totals per currency. None: not ours."""
    if _note_open(s) or s.get("pending"):
        return None
    try:
        out = expense_report.answer(command_form(text))
    except Exception as e:                       # noqa: BLE001 -- DB trouble: leave it to the old flow
        _log({"event": "expense_report_error", "error": repr(e)[:300]})
        return None
    if out is None:
        return None
    display, speech, parsed = out
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    _clear_push(s)
    tools_called.append({"name": "expense_report", "args": {"scope": parsed["label"]}})
    rec = _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="expense_report")
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


# "List my paid/closed purchases for November 2026 [totals only]" (2026-12-13): purchase_month.py.
import purchase_month                     # noqa: E402


def _purchase_month_turn(s, text, tools_called, timings, t0, raw_text):
    """Paid (closed) purchase orders of one month, by Date Paid. None: not this command."""
    if _note_open(s) or s.get("pending"):
        return None
    try:
        out = purchase_month.answer(command_form(text))
    except Exception as e:                       # noqa: BLE001 -- DB trouble: leave it to the old flow
        _log({"event": "purchase_month_error", "error": repr(e)[:300]})
        return None
    if out is None:
        return None
    display, speech, parsed = out
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    _clear_push(s)
    tools_called.append({"name": "purchase_month",
                         "args": {"month": parsed["label"], "totals_only": parsed["totals_only"]}})
    rec = _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="purchase_month")
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


# "List my receipts by date / category / merchant <range>" -> /receipts/list screen.
import receipt_range                      # noqa: E402


def is_receipt_range(text):
    try:
        return bool(receipt_range.parse(command_form(text)))
    except Exception:                                             # noqa: BLE001
        return False


def _receipt_range_turn(s, text, tools_called, timings, t0, raw_text):
    """Open the List Receipts and Totals screen with fields prefilled. None: not ours."""
    if _note_open(s) or s.get("pending"):
        return None
    try:
        parsed = receipt_range.parse(command_form(text))
    except Exception as e:                                        # noqa: BLE001
        _log({"event": "receipt_range_error", "error": repr(e)[:300]})
        return None
    if parsed is None:
        return None
    url = receipt_range.build_url(parsed, return_to="albert")
    line = receipt_range.spoken_line(parsed)
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    _clear_push(s)
    tools_called.append({"name": "receipt_range", "args": {
        "mode": parsed.get("mode") or "",
        "from": parsed["date_from"].isoformat() if parsed.get("date_from") else "",
        "to": parsed["date_to"].isoformat() if parsed.get("date_to") else "",
        "category": parsed.get("category") or "",
        "merchant": parsed.get("merchant") or "",
    }})
    rec = _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="receipt_range")
    rec["navigate"] = {"url": url}
    _remember(s, "user", raw_text or text); _remember(s, "assistant", line)
    return rec


# "List my receipts for December 2026 [totals only]" (2026-12-13): receipt_month.py.
import receipt_month                      # noqa: E402


def _receipt_month_turn(s, text, tools_called, timings, t0, raw_text):
    """Receipts of one month with a total. None: not this command."""
    if _note_open(s) or s.get("pending"):
        return None
    try:
        out = receipt_month.answer(command_form(text))
    except Exception as e:                       # noqa: BLE001 -- DB trouble: leave it to the old flow
        _log({"event": "receipt_month_error", "error": repr(e)[:300]})
        return None
    if out is None:
        return None
    display, speech, parsed = out
    for k in ("notes_list", "labs_list", "email", "news", "list_pager"):
        s.pop(k, None)
    _clear_push(s)
    tools_called.append({"name": "receipt_month",
                         "args": {"month": parsed["label"], "totals_only": parsed["totals_only"]}})
    rec = _reply(display, speech, "albert", True, tools_called, timings, t0, s, raw_text,
                 kind="receipt_month")
    _remember(s, "user", raw_text or text); _remember(s, "assistant", display[:2000])
    return rec


def _catalog_list_turn(s, text, tools_called, timings, t0, raw_text):
    """Deterministic 'list my <X>' and the pager. None: not ours (older paths keep it)."""
    if _note_open(s) or s.get("pending"):
        return None
    pg = s.get("list_pager")
    if pg and time.time() - pg.get("at", 0) <= LIST_PAGER_TTL_S:
        music_on = (s.get("music") or {}).get("status") == "playing"
        nav_ok = not music_on or _LIST_MUSIC_NAV.search(text)
        if _NOTES_STOP.match(text) and not music_on:
            s.pop("list_pager", None)
            tools_called.append({"name": "list_catalog_stop", "args": {}})
            return _reply("OK", ["OK"], "albert", True, tools_called, timings, t0, s, raw_text, kind="list_stop")
        if _NOTES_NEXT.match(text) and nav_ok:
            off = pg["offset"] + list_catalog.PAGE
            if off >= pg["listing"]["total"]:
                pg["at"] = time.time()
                return _reply("That's all of them.", ["That's all of them."], "albert", True,
                              tools_called, timings, t0, s, raw_text, kind="list_end")
            return _catalog_page(s, pg["listing"], off, tools_called, timings, t0, raw_text)
        if _NOTES_PREV.match(text) and nav_ok:
            return _catalog_page(s, pg["listing"], max(0, pg["offset"] - list_catalog.PAGE),
                                 tools_called, timings, t0, raw_text)
    noun = list_catalog.parse_list_request(speech_normalize.fold_command_punct(text))
    if not noun:
        return None
    try:
        target = list_catalog.resolve(noun)
        if target is None:
            return None
        listing = list_catalog.fetch(target)
    except Exception as e:                       # noqa: BLE001 -- DB trouble: leave it to the old flow
        _log({"event": "list_catalog_error", "where": "early", "noun": noun, "error": repr(e)[:300]})
        return None
    for k in ("notes_list", "labs_list", "email", "news"):
        s.pop(k, None)
    _clear_push(s)
    rec = _catalog_page(s, listing, 0, tools_called, timings, t0, raw_text)
    _remember(s, "user", raw_text or text); _remember(s, "assistant", " ".join(rec["speech"])[:1000])
    return rec


def _catalog_note_misfire(question, r):
    """True when 'list my <X>' got a note only because X is a word in its body
    (e.g. "list my suppliers" -> the Weekly ToDo List): X isn't in the title."""
    noun = list_catalog.parse_list_request(command_form(question))
    if not noun or not list_catalog.miss_candidate(noun):
        return False
    title = r.get("title") or ((r.get("notes") or [{}])[0].get("title")) or ""
    return not list_catalog.fuzzy_notes(noun, [{"note_id": 0, "title": title}])


def _catalog_miss_turn(s, question, push_ask, tools_called, timings, t0, raw_text):
    """'list my <X>' that nothing local answered: Qwen pick, fuzzy notes, or the lists + push offer.

    None: not a list request (the usual declined flow carries on)."""
    noun = list_catalog.parse_list_request(command_form(question))
    if not noun or not list_catalog.miss_candidate(noun):
        return None
    notes = None
    try:
        notes = list_catalog.note_titles()
        target, ms = list_catalog.resolve_qwen(noun, notes, model=CFG["model"])
        timings["llm"] = ms
        tools_called.append({"name": "list_catalog_qwen", "args": {"noun": noun},
                             "result": {"source": target["key"] if target else None, "ms": ms}})
        if target is not None:
            listing = list_catalog.fetch(target, notes)
            list_catalog.log_suggestion(noun, target, ms)
            lead = f"Taking {noun} as {listing['label']}." if list_catalog.norm_noun(noun) != \
                list_catalog.norm_noun(listing["label"]) else ""
            for k in ("notes_list", "labs_list", "email", "news"):
                s.pop(k, None)
            rec = _catalog_page(s, listing, 0, tools_called, timings, t0, raw_text, lead=lead)
            _remember(s, "user", question); _remember(s, "assistant", " ".join(rec["speech"])[:1000])
            return rec
        hits = list_catalog.fuzzy_notes(noun, notes)
        if hits:
            listing = list_catalog.fetch(list_catalog.Target(kind="fuzzy", key="notes", label=f"notes about {noun}",
                                                             one="note", items=hits, via="fuzzy"))
            rec = _catalog_page(s, listing, 0, tools_called, timings, t0, raw_text)
            _remember(s, "user", question); _remember(s, "assistant", " ".join(rec["speech"])[:1000])
            return rec
    except Exception as e:                       # noqa: BLE001
        _log({"event": "list_catalog_error", "where": "miss", "noun": noun, "error": repr(e)[:300]})
    line = list_catalog.unknown_reply(noun, notes)
    _remember(s, "user", question)
    if push_ask:
        s["pending"] = "push"
        s["push"] = {"question": question, "asked": time.time(), "tries": 0}
        tools_called.append({"name": "push_ask", "args": {"question": question}})
        said = line + " " + PUSH_PROMPT
        _remember(s, "assistant", said)
        rec = _reply(said, [said], "albert", False, tools_called, timings, t0, s, raw_text, kind="push_ask")
        rec["push"] = {"question": question, "retry": False, "timeout_ms": PUSH_TIMEOUT_MS}
        return rec
    _remember(s, "assistant", line)
    return _reply(line, [line], "albert", False, tools_called, timings, t0, s, raw_text, kind="list_unknown")


def turn(session_id, raw_text, on_hold=None, push_ask=True):
    """The whole text turn. Returns the /api/voice/turn response dict.

    `on_hold` is called with the holding line once a GrokSlack post has
    succeeded, before this function blocks on the thread reply.
    `push_ask` False (the page's Settings box off) skips the "Push it, sir?" prompt:
    a local miss goes to Grok on the xAI API at once.
    """
    t0 = time.perf_counter()
    timings = {"route": 0, "llm": 0, "tools": 0, "total": 0}
    tools_called = []
    s = _session(session_id or "default")
    s["turn_started"] = time.time()
    # Mid-dictation the mishearing fixups are off: a note body is words, not a
    # command, and "ask Rocky" is a person. Digit runs are still written out.
    text = speech_normalize.normalize_input(raw_text or "", stt_fixups=not _note_open(s))
    if not text.strip() and _mail_pending(s):
        # Silence while a send / delete waits for a yes: that is a no.
        line, kind = mail_execute(s, None, False)
        return _reply(line, [line], "albert", True, tools_called, timings, t0, s, raw_text, kind=kind)
    if not text.strip():
        return _reply("", ["I didn't catch that."], "albert", False, tools_called, timings, t0, s, raw_text)
    # A trailing "..., do it." is only the go-now signal: drop it before routing.
    text, _ = split_do_it(text)
    # Send / reply / delete / mail rules, and the yes-or-cancel that follows
    # them: before everything else, so a waiting send can't be skipped past.
    if not _note_open(s):
        rec = _mail_turn(s, text, tools_called, timings, t0, raw_text)
        if rec is not None:
            return rec
    # A waiting Google Calendar question (add / remind / move / delete, or which one): yes / no / number.
    if s.get("cal_pending") and not _note_open(s):
        rec = _cal_confirm_turn(s, text, tools_called, timings, t0, raw_text)
        if rec is not None:
            return rec
    # A "Did you mean ...?" from the phrasing fallback waits for yes / no (phrasing.py).
    if s.get("pending") == "intent_confirm":
        rec = _intent_confirm_turn(session_id, s, text, raw_text, on_hold, push_ask, tools_called, timings, t0)
        if rec is not None:
            return rec
    # "Use Local ..." / "Local database ..." outranks everything below (mute,
    # bye, save, routing, fast path, Slack fallback): those commands are whole
    # utterances, so a sentence that starts with the trigger is always a search.
    # The Player button: "Player: <typed text>" goes straight to the music player.
    m_player = _PLAYER_PREFIX.match(text)
    if m_player and not _note_open(s):
        return _player_turn(s, text[m_player.end():].strip(), tools_called, timings, t0, raw_text)
    # Slack Grok before Grok: "Go to Grok Slack" must not be read as "Go to Grok"
    # plus a question that starts with "Slack".
    q_slack = None if _note_open(s) else slack_grok_direct(text)
    q_grok = None if _note_open(s) else grok_direct(text)
    nxt = s.get("ask_next")
    if (q_slack is None and q_grok is None and nxt and not _note_open(s)
            and nxt[0] in ("grokslack_direct", "grok") and time.time() - nxt[1] <= IDLE_S):
        # After "What should I ask Grok?" / "What should I ask Grok Slack?" the
        # next sentence is the question, unless it is a never mind. "Ask Slack"
        # (no Grok) still uses the ordinary ask_next, later in this function.
        if _ASK_NEXT_CANCEL.match(text):
            s.pop("ask_next", None)
            s["route"] = "albert"
            return _reply("OK, sir.", ["OK, sir."], "albert", True, tools_called, timings, t0, s, raw_text,
                          kind="cancel")
        elif nxt[0] == "grokslack_direct":
            q_slack = text.strip()
        else:
            q_grok = text.strip()
    if q_slack is not None:
        return _slack_grok_direct_turn(s, q_slack, tools_called, timings, t0, raw_text, on_hold=on_hold)
    if q_grok is not None:
        return _grok_direct_turn(s, q_grok, tools_called, timings, t0, raw_text)
    m_local = _USE_LOCAL.match(text)
    if m_local:
        _clear_push(s)                               # a new question, not the answer to "Push it, sir?"
        return _local_turn(s, text[m_local.end():].strip(), tools_called, timings, t0, raw_text)
    # "Pull up Workout Calendar" / "Pull up Drug Calendar" open those pages.
    # Before news, email, notes, labs, music, the Push? prompt and Ask/Qwen,
    # so each is a command and not a question. A waiting mail yes/no and
    # "Use Local ..." stay ahead of them.
    rec = _workout_calendar_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _drug_calendar_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _calendar_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _original_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _med_taken_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _phrasing_view_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _purchasing_nav_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _money_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "Get / Go to / Pull up <name> note" (2026-11-30). Before page_nav so
    # "Go to weekly to do list note" opens the note, not "I don't have a page
    # called … note". A bare "Go to Notes" still falls through to page_nav.
    rec = _note_nav_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "Go to / Pull up <green home launcher>" (2026-11-29). After Money Machine
    # and Purchasing / calendar commands so their existing lines and screens
    # stay as they are; before news, email, notes, labs, music, and Ask/Qwen,
    # so a matching verb+name is a command and not a question.
    rec = _page_nav_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "List my notes" and, while that list is up, next / previous / stop:
    # answered here, before mute/bye, the Push? prompt and the local-first flow.
    # Email lists and reading (Gmail, read-only) come first: while an email is
    # being read, "next" / "stop" belong to it, otherwise to the notes list.
    # Daily news: "give me the news" / "daily briefing", and while it is
    # being read, next / repeat / stop belong to it (starting email or notes ends it).
    # "List my lab reports" likewise, plus "edit / print id number ..." for the
    # ids on screen.
    rec = _news_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _email_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _notes_list_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _lab_records_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _labs_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "List my playlists / vendors / receipts ..." (list_catalog) and its pager.
    # "List / Compute / Give all my expenses [for <month>]" (expense_report). Before the
    # catalog, which otherwise finds a note with "expenses" in its title.
    rec = _expense_report_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "List my paid/closed purchases for <month> [totals only]" (purchase_month).
    rec = _purchase_month_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "List my receipts by date / category / merchant <range>" -> /receipts/list screen.
    rec = _receipt_range_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # "List my receipts for <month> [totals only]" (receipt_month), before the catalog.
    rec = _receipt_month_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    rec = _catalog_list_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    if _SHOW_FULL.match(text):
        return _show_full_turn(s, tools_called, timings, t0, raw_text)
    m_open = _OPEN_CARD.match(text) if s.get("cards") else None
    if m_open:
        return _open_card_turn(s, m_open, tools_called, timings, t0, raw_text)
    # Music: "play <song>" (after email/notes, so "play the first message" is
    # mail) and, while a song is up, pause / stop / next / volume. Before _QUIT:
    # a bare "stop" with music on stops the music, not the session.
    rec = _music_turn(s, text, tools_called, timings, t0, raw_text)
    if rec is not None:
        return rec
    # Layer 2 (phrasing.py): a known command said another way -> its canonical phrase,
    # run through this same routing. After every exact command above.
    rec = _rephrase_turn(session_id, s, text, raw_text, on_hold, push_ask, tools_called, timings, t0)
    if rec is not None:
        return rec
    if ask_headless._NAME_RE.fullmatch(text) or re.fullmatch(r"\s*(?:hey|hi|ok|okay)?[\s,]*albert[\s,.:!?]*(?:sir[.!?]?)?\s*", text, re.I):
        # Just the name: a cut-off question, or a throat-clear. Say nothing;
        # the client keeps listening. (Never "I don't have a verified answer".)
        return _reply("", [], "albert", True, tools_called, timings, t0, s, raw_text, kind="name_only")
    if _MUTE.match(text):
        s["muted"] = True
        return _reply("Muted.", ["Muted."], "albert", True, tools_called, timings, t0, s, raw_text, kind="mute")
    if _UNMUTE.match(text):
        s["muted"] = False
        return _reply("Talking.", ["Talking."], "albert", True, tools_called, timings, t0, s, raw_text, kind="unmute")
    if s.get("pending") == "push":
        rec = _push_reply_turn(s, text, tools_called, timings, t0, raw_text, on_hold=on_hold)
        if rec is not None:
            return rec
    # QUEUE-FLOW (disabled 2026-09-25): "play queue" continuation (continue / stop).
    # if s.get("pending") == "play_queue":
    #     if _QUEUE_STOP.match(text):
    #         s["pending"] = None
    #         return _reply("Stopped.", ["Stopped."], "albert", True, tools_called, timings, t0, s, raw_text, kind="queue_stopped")
    #     if _QUEUE_YES.match(text):
    #         display, speech, kind = _play_queue_one(s)
    #         _remember(s, "user", text); _remember(s, "assistant", (display or "")[:2000])
    #         return _reply(display, speech, "grokslack", False, tools_called, timings, t0, s, raw_text, kind=kind)
    #     return _reply("Say continue, or stop.", ["Say continue, or stop."], "albert", True,
    #                   tools_called, timings, t0, s, raw_text, kind="play_queue")
    if _QUIT.match(text) or ((_BYE.match(text) or _ALBERT_END.match(text)) and not s.get("pending")):
        # Ends the client's session (it closes the mic on end_session). Not
        # while a question of ours is open: "that's it" may answer "add more?".
        # "Quit" does stop a dictation, so save the draft on the way out.
        said = _end_session_state(s)
        speech = ([said] if said else []) + [FAREWELL]
        rec = _reply(" ".join(speech), speech, "albert", True, tools_called, timings, t0, s, raw_text, kind="bye")
        rec["end_session"] = True
        return rec

    if not s.get("pending") and _SAVE_DB.search(text):
        display, speech, kind = _save_last_qa(s)
        tools_called.append({"name": "save_last_qa", "args": {}})
        _remember(s, "user", text); _remember(s, "assistant", display[:2000])
        return _reply(display, speech, "grokslack", False, tools_called, timings, t0, s, raw_text, kind=kind)

    # QUEUE-FLOW (disabled 2026-09-25): play / any answers / clear / email / wait / read stored answers.
    # if not s.get("pending"):
    #     try:
    #         inbox = _inbox_turn(s, text)
    #     except Exception as e:                                # noqa: BLE001 -- table missing, db down
    #         _log({"event": "inbox_error", "error": str(e)})
    #         inbox = None
    #     if inbox:
    #         display, speech, kind = inbox
    #         tools_called.append({"name": "slack_inbox", "args": {"text": text}})
    #         _remember(s, "user", text); _remember(s, "assistant", display[:2000])
    #         return _reply(display, speech, "grokslack", False, tools_called, timings, t0, s, raw_text, kind=kind)

    if _note_open(s):
        # Mid-dictation nothing is routed: this segment is the note. A to-do
        # line reads like anything ("Ask Rocky for the fence quote"), and it
        # belongs in the body, not in Claude's inbox.
        backend, question, with_ctx = "albert", text, False
    else:
        backend, question, with_ctx = ask_headless.route(text)
        named = backend != "albert" or bool(ask_headless._NAME_RE.match(text))
        ask_next = s.pop("ask_next", None)   # set when they said just "Ask Claude"
        # "What is 2 plus 2?" is worked out here, exactly. The local search
        # would read back whichever note mentions a 2.
        solved = None if (backend != "albert" or ask_next or s.get("pending")) else _solve(question, raw_text)
        if solved:
            tools_called.append({"name": "spoken_math", "args": {"question": question},
                                 "result": {"value": solved["value"]}})
            _remember(s, "user", question); _remember(s, "assistant", solved["speech"])
            return _reply(solved["speech"], [solved["speech"]], "albert", True, tools_called, timings, t0, s,
                          raw_text, kind="math")
        if not named:
            # A greeting or a thanks is Albert talking, not a follow-up to Grok;
            # so is a note command.
            if _SMALL_TALK.match(text) or _is_note_command(text):
                backend = "albert"
                question = text
            # Sticky follow-up (spec section 5): an unnamed turn continues the last
            # route, but only inside the follow-up window. Later, it is Albert again.
            # After a bare "Ask Claude" -> "What should I ask Claude?", the next
            # sentence is the question: it goes there within the idle window.
            elif ask_next and time.time() - ask_next[1] <= IDLE_S:
                backend = ask_next[0]
            elif time.time() - s["answered"] <= CFG["sticky_s"]:
                backend = s["route"]
            else:
                backend = "albert"
            question = text
    s["route"] = backend
    timings["route"] = round((time.perf_counter() - t0) * 1000)
    hl = headless()

    if backend in ("claude", "grok", "grokslack"):
        if not question.strip():
            who = {"claude": "Claude", "grok": "Grok", "grokslack": "Grok Slack"}[backend]
            s["ask_next"] = (backend, time.time())
            return _reply(f"What should I ask {who}?", [f"What should I ask {who}?"], backend, True, tools_called,
                          timings, t0, s, raw_text, kind="ask_what")
        if backend == "grokslack":
            out = _slack_ask(s, question, with_ctx, on_hold=on_hold)
            tools_called.append({"name": "ask_grokslack", "args": {"question": question, "with_context": with_ctx}})
            display = out.get("display_text") or out["speech"][0]
            _remember(s, "user", question); _remember(s, "assistant", display[:2000])
            return _reply(display, out["speech"], "grokslack", False, tools_called, timings, t0, s,
                          raw_text, kind=out["kind"])
        history = [m for m in s["messages"] if m["role"] in ("user", "assistant")]
        r = hl.ask_cloud(question, backend, with_ctx, history, spoken=True)
        _remember_cloud(s, question, r)
        tools_called.append({"name": f"ask_{backend}", "args": {"question": question, "with_context": with_ctx}})
        _remember(s, "user", question); _remember(s, "assistant", r["display_text"][:2000])
        return _reply(r["display_text"], r["speech"], backend, r["verified"], tools_called, timings, t0, s, raw_text,
                      kind=r["kind"])

    # Not while a note is being dictated: a body is free text and may contain
    # any word, including "commands".
    listed = None if _note_open(s) else _command_list(question)
    if listed:
        _remember(s, "user", question)
        _remember(s, "assistant", " ".join(listed)[:1000])
        return _reply(" ".join(listed), listed, "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="commands")

    # Dictated notes, handled by code rather than Qwen: "Take a note" opens a
    # draft (title, then body, then "end note" or the pause that ends it), and
    # "Add to note <name>, <what to add>" and "Add <item> to <note>" append in
    # one breath.
    m_alias = None if (s.get("pending") or _note_open(s)) else _ADD_ALIAS.match(question)
    if m_alias:
        out = _start_alias(s, m_alias.group("rest"))
        tools_called.append({"name": "note_alias", "args": {"text": question},
                             "result": {k: v for k, v in out.items() if k != "speech"}})
        spoken = " ".join(out["speech"])
        _remember(s, "user", question)
        _remember(s, "assistant", spoken[:1000])
        return _reply(spoken, out["speech"], "albert", True, tools_called, timings, t0, s, raw_text,
                      kind=out.get("kind") or "note_alias", notes=_note_refs(out))

    if not s.get("pending"):
        m_add = _ADD_TO_NOTE.match(question)
        m_new = None if m_add else _TAKE_NOTE.match(question)
        item_add = None if (m_add or m_new) else _add_item_target(question)
        if m_add or m_new or item_add:
            if m_add:
                out = _start_note_append(s, m_add.group("rest"))
            elif m_new:
                out = _start_new_note(s, m_new.group("rest"))
            else:
                out = _start_item_append(s, *item_add)
            tools_called.append({"name": "note_dictation" if m_new else "note_append",
                                 "args": {"text": question},
                                 "result": {k: v for k, v in out.items() if k != "speech"}})
            spoken = " ".join(out["speech"])
            _remember(s, "user", question)
            _remember(s, "assistant", spoken[:1000])
            return _reply(out.get("display_text") or spoken, out["speech"], "albert", True,
                          tools_called, timings, t0, s, raw_text,
                          kind=_note_kind(out), notes=_note_refs(out))

    m_upd = None if s.get("pending") else _UPDATE_NOTE.match(question)
    if m_upd:
        out = _start_note_update(s, m_upd.group("name"))
        tools_called.append({"name": "update_note_step", "args": {"step": "start", "question": question}})
        _remember(s, "user", question)
        _remember(s, "assistant", " ".join(out["speech"])[:1000])
        return _reply(" ".join(out["speech"]), out["speech"], "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="note_update")

    if not s.get("pending") and not _NOTE_CMD.search(question) and _ADD_DRUG.search(question):
        out = _start_drug(s, question)
        tools_called.append({"name": "add_drug", "args": {"question": question}})
        _remember(s, "user", question)
        _remember(s, "assistant", " ".join(out["speech"])[:1000])
        return _reply(" ".join(out["speech"]), out["speech"], "albert", True, tools_called, timings, t0, s, raw_text,
                      kind="drug_field")

    # Purchasing ("what's on order for drugs", "unanswered drug requests"):
    # answered from the database, never escalated. Not while a question of
    # ours is open, and not for note commands ("make a note to order ...").
    if not s.get("pending") and not _NOTE_CMD.search(question):
        import purchasing_query
        t = time.perf_counter()
        try:
            pq = purchasing_query.answer(question)
        except Exception as e:                                    # noqa: BLE001
            _log({"event": "purchasing_error", "error": str(e)})
            pq = None
        if pq is not None:
            timings["tools"] = round((time.perf_counter() - t) * 1000)
            tools_called.append({"name": "purchasing_query", "args": {"question": question},
                                 "result": {"intent": pq["intent"], "count": pq["count"]}})
            s["route"] = "albert"
            _remember(s, "user", question); _remember(s, "assistant", pq["speech"][:1000])
            rec = _reply(pq["speech"], [pq["speech"]], "local", True, tools_called, timings, t0, s, raw_text,
                         kind="purchasing")
            rec["local"] = {"question": question, "min_sim": 0, "candidates": [], "note_hits": [],
                            "conv_hits": [], "lab_hits": [], "purchasing": pq,
                            "timings_ms": {"total": timings["tools"]}}
            _local_cards(rec, s, question, rec["local"], answer={"kind": "purchasing"}, summary=pq["speech"])
            return rec

    # local
    _CTX.session = s
    # While a question of Qwen's is open (replace/add/keep, which routine, add
    # the exercise?) the answer goes to Qwen whatever it looks like.
    if (CFG["fast_path"] and not _NOTE_CMD.search(question) and not s.get("pending")
            and not _SMALL_TALK.match(question)):
        t = time.perf_counter()
        keep_personal = _KEEP_PERSONAL.search(question) is not None
        q_local = _KEEP_PERSONAL.sub(" ", question) if keep_personal else question
        q_local = re.sub(r"\s{2,}", " ", q_local).strip(" ,.")
        r = hl.albert(q_local or question)
        timings["tools"] = round((time.perf_counter() - t) * 1000)
        tools_called.append({"name": "ask_albert", "args": {"question": question}, "result": {"kind": r["kind"]}})
        # "List my <X>" that nothing local knew (or that only hit a note whose
        # body, not title, has the word): Qwen maps X onto the list catalog
        # (validated JSON), else fuzzy note titles, else the lists +
        # "Push it to Grok, sir?" (list_catalog; 2026-12-05).
        if ((r["kind"] == "declined" or (r["kind"] == "note" and _catalog_note_misfire(q_local or question, r)))
                and not keep_personal and not ask_headless.PRIVATE_TITLE.search(question)):
            rec = _catalog_miss_turn(s, q_local or question, push_ask, tools_called, timings, t0, raw_text)
            if rec is not None:
                return rec
        # Layer 3 (phrasing.py): nothing local answered. A local model may pick one
        # command from the fixed catalog (or none -> the usual "Push it, sir?").
        if (r["kind"] == "declined" and not keep_personal
                and not ask_headless.PRIVATE_TITLE.search(question)):
            rec = _intent_fallback_turn(session_id, s, q_local or question, raw_text, on_hold, push_ask,
                                        tools_called, timings, t0)
            if rec is not None:
                return rec
        # No verified hit in the personal stores: offer Grok on the xAI API,
        # unless they marked the request personal (or it looks like a credential).
        # Grok gets the question only, not notes or labs.
        if (r["kind"] == "declined" and not keep_personal
                and not ask_headless.PRIVATE_TITLE.search(question) and push_ask):
            # Nothing found locally: ask first (see PUSH_PROMPT).
            s["pending"] = "push"
            s["push"] = {"question": q_local or question, "asked": time.time(), "tries": 0}
            tools_called.append({"name": "push_ask", "args": {"question": question}})
            _remember(s, "user", question); _remember(s, "assistant", PUSH_PROMPT)
            return _ask_push(s, q_local or question, tools_called, timings, t0, raw_text)
        if (r["kind"] == "declined" and not keep_personal
                and not ask_headless.PRIVATE_TITLE.search(question)):
            r = _push_to_grok(s, q_local or question, tools_called, auto=True)
        _remember(s, "user", question); _remember(s, "assistant", r["display_text"][:1000])
        rec = _reply(r["display_text"], r["speech"], r.get("backend") or "albert", r["verified"],
                     tools_called, timings, t0, s, raw_text, kind=r["kind"], notes=_note_refs(r))
        if (r.get("backend") or "albert") == "albert" and r["verified"] and r["kind"] in FULL_KINDS | CARD_KINDS:
            said = " ".join(rec["speech"]) or r["display_text"]
            found = None
            if r["kind"] in CARD_KINDS:
                # The Ask screen's cards for the same question, under the answer.
                from blueprints import ask as ask_mod
                t = time.perf_counter()
                try:
                    found = ask_mod.my_data_lookup(q_local or question)
                except Exception as e:                            # noqa: BLE001 -- the answer still stands
                    _log({"event": "cards_error", "error": str(e)})
                timings["cards"] = round((time.perf_counter() - t) * 1000)
            if found is not None:
                _local_cards(rec, s, q_local or question, found, answer=r, summary=said)
                rec["local"] = {"question": q_local or question, "min_sim": ask_mod.MIN_SIM, **found,
                                "answer_kind": r["kind"], "timings_ms": {"total": timings["cards"]}}
            else:
                _attach_full(rec, s, q_local or question, said, answer=r)
        return rec

    out = _answer_pending(s, question, tools_called, timings)
    from_tool = out is not None
    if not from_tool:
        out, from_tool = run_tool_loop(s, question, tools_called, timings)
    _remember(s, "user", question)
    if from_tool:
        display = out.get("display_text") or " ".join(out["speech"])
        speech = list(out["speech"])
        verified = bool(out.get("verified", True))
        kind = out.get("kind") or ("note_saved" if out.get("saved") else "note_updated" if out.get("updated")
                                   else "set_logged" if out.get("logged")
                                   else _note_kind(out) if out.get("note_draft") else "tool")
        if not (out.get("needs_routine") or out.get("unknown_exercise") or out.get("unknown_routine")
                or out.get("needs_drug") or out.get("needs_note") or out.get("note_draft")):
            s["pending"] = None                  # those set their own pending state
    else:
        display = (out or "").strip() or "All right, sir."
        speech, verified, kind = speech_normalize.split_sentences(display), False, "qwen"
        if should_store_line(tools_called, display):
            remember_small_talk(question, display)
        asked = out.rstrip().endswith("?") or any(
            c["name"] == "create_note" and c["result"].get("exists") for c in tools_called)
        if asked and s.get("pending") not in ("routine", "add_exercise"):
            s["pending"] = "qwen_question"      # a short "replace" / "add" next stays with Qwen
        else:
            s["pending"] = None
            if _NOTE_CMD.search(question) and not tools_called:
                # The model answered a command in prose without calling a tool
                # ("Noted."). Nothing was saved; never let that pass as saved.
                if _WORKOUT_CMD.search(question):
                    display = "I didn't log anything. Say it as: log set, the exercise, the weight, the reps."
                else:
                    display = "I didn't save anything. Say it as: make a note, title something, body something."
                speech, kind = [display], "not_saved"
    _remember(s, "assistant", display[:1000])
    notes = _note_refs(out) if from_tool else next(
        (_note_refs(c.get("result")) for c in reversed(tools_called)
         if isinstance(c.get("result"), dict) and c["result"].get("note_id")), None)
    rec = _reply(display, speech, "albert", verified, tools_called, timings, t0, s, raw_text,
                 kind=kind, notes=notes)
    if from_tool and isinstance(out, dict) and out.get("navigate"):
        nav = out["navigate"]
        rec["navigate"] = nav if isinstance(nav, dict) else {"url": nav}
    return rec


def _drop_cancelled(s):
    """The page cancelled this turn ("Thinking… tap to cancel") before it
    finished: nothing it set up may be acted on later -- no "Push it, sir?"
    waiting for a yes, no send/delete waiting for a confirm, no "What should I
    ask Grok?" follow-up. The answer itself is simply never shown or spoken."""
    _clear_push(s)
    s.pop("mail_pending", None)
    s.pop("ask_next", None)


def _reply(display, speech, route, verified, tools_called, timings, t0, s, raw_text, kind=None, notes=None):
    if s.get("cancel_at") and s.get("cancel_at", 0) >= s.get("turn_started", float("inf")):
        _drop_cancelled(s)
        _log({"event": "turn_cancelled", "kind": kind, "route": route})
    speech = list(speech)
    # QUEUE-FLOW (disabled 2026-09-25): do not append "Grok answered your question ..."
    # onto a later turn. The sync ask already spoke the reply.
    # if speech and kind not in ("name_only", "bye", "slack_inbox", "slack_answer"):
    #     speech += _inbox_notices()
    spoken = []
    for x in speech:
        if x and x.strip():
            spoken.extend(speech_normalize.spoken_chunks(x))
    timings["total"] = round((time.perf_counter() - t0) * 1000)
    s["answered"] = time.time()
    if spoken:
        _touch_spoken()
    rec = {"display_text": display, "speech": spoken, "route": route, "verified": bool(verified),
           "kind": kind, "mute": bool(s.get("muted")), "tools_called": tools_called, "timings_ms": timings}
    if notes:
        # The client makes these titles openable; the link is the Notes screen.
        rec["notes"] = [{**n, "url": _notes_url(n["note_id"])} for n in notes if n.get("note_id")]
    if _note_open(s):
        # Mid-dictation: the client listens with a short pause, because the
        # pause is what ends the title and then the body.
        rec["note_mode"] = True
        rec["note_silence_ms"] = NOTE_SILENCE_MS
    _log({"event": "turn", "session": id(s) & 0xffff, "text": raw_text, "route": route, "kind": kind,
          "verified": bool(verified), "tools": [{"name": c["name"], "args": c.get("args")} for c in tools_called],
          "timings_ms": timings})
    return rec


# ------------------------------------------------------------------ STT / TTS (wyoming, in-process)
def _run(coro):
    return asyncio.run(coro)


async def _stt_async(pcm16k, host, port):
    from wyoming.client import AsyncTcpClient
    from wyoming.asr import Transcribe, Transcript
    from wyoming.audio import AudioStart, AudioChunk, AudioStop
    fmt = dict(rate=16000, width=2, channels=1)
    async with AsyncTcpClient(host, port) as c:
        await c.write_event(Transcribe(language="en").event())
        await c.write_event(AudioStart(**fmt).event())
        for i in range(0, len(pcm16k), 3200):
            await c.write_event(AudioChunk(audio=pcm16k[i:i + 3200], **fmt).event())
        await c.write_event(AudioStop().event())
        while True:
            ev = await c.read_event()
            if ev is None:
                raise RuntimeError("STT closed the connection")
            if Transcript.is_type(ev.type):
                return Transcript.from_event(ev).text


async def _tts_async(text, host, port, voice):
    from wyoming.client import AsyncTcpClient
    from wyoming.tts import Synthesize, SynthesizeVoice
    from wyoming.audio import AudioStart, AudioChunk, AudioStop
    audio, rate, width, ch = bytearray(), 24000, 2, 1
    async with AsyncTcpClient(host, port) as c:
        await c.write_event(Synthesize(text=text, voice=SynthesizeVoice(name=voice) if voice else None).event())
        while True:
            ev = await c.read_event()
            if ev is None or AudioStop.is_type(ev.type):
                break
            if AudioStart.is_type(ev.type):
                s = AudioStart.from_event(ev); rate, width, ch = s.rate, s.width, s.channels
            elif AudioChunk.is_type(ev.type):
                audio += AudioChunk.from_event(ev).audio
    # Kokoro pads every clip (~260 ms before the first word, ~500 ms after
    # the last). Chained one sentence at a time, that is the pause between
    # sentences. Trim it; a short pad stays so words are not clipped.
    return tts_pace.trim_pcm(bytes(audio), rate, width, ch), rate, width, ch


def transcribe(pcm16k):
    return _run(_stt_async(pcm16k, *CFG["stt"]))


def synthesize(sentences):
    """All sentences -> one WAV (bytes). Sentence by sentence so a TTS hiccup
    on one sentence does not lose the others. A short gap is inserted only
    between sentences (ALBERT_SENTENCE_GAP_S). Nothing is appended after the
    last sentence, so a one-sentence clip — what the browser asks for — ends
    when the words do."""
    parts, rate, width, ch = [], 24000, 2, 1
    for s in sentences:
        try:
            a, rate, width, ch = _run(_tts_async(s, *CFG["tts"], CFG["tts_voice"]))
            if a:
                parts.append(a)
        except Exception as e:                                    # noqa: BLE001
            _log({"event": "tts_failed", "error": str(e)})
    pcm = tts_pace.join_pcm(parts, rate, width, ch, tts_pace.SENTENCE_GAP_S)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(ch); w.setsampwidth(width); w.setframerate(rate); w.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm16k(data):
    """Any PCM WAV -> 16 kHz mono int16 bytes (numpy resample; no ffmpeg)."""
    import numpy as np
    with wave.open(io.BytesIO(data)) as w:
        rate, width, ch, n = w.getframerate(), w.getsampwidth(), w.getnchannels(), w.getnframes()
        raw = w.readframes(n)
    if width == 2:
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    elif width == 4:
        x = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 65536.0
    elif width == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    else:
        raise ValueError(f"unsupported sample width {width}")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if rate != 16000 and len(x) > 1:
        idx = np.arange(0, len(x), rate / 16000.0)
        x = np.interp(idx, np.arange(len(x)), x)
    return np.clip(x, -32768, 32767).astype(np.int16).tobytes()


# ------------------------------------------------------------------ API
def _iter_turn_ndjson(sid, text, preface=None, finalize=None, early=None, push_ask=True):
    """NDJSON for one turn. `early` (a partial line, e.g. the transcript of a
    spoken question) goes out first, before any answering starts, so the page
    can show the question at once. A GrokSlack ask yields the holding line before
    the thread wait, then the finished turn (holding line removed so it is not
    spoken twice). Any other turn is a single JSON object."""
    import queue as _queue
    hold_q = _queue.Queue()

    def on_hold(phrase):
        hold_q.put(phrase)

    def on_warmup(notice):
        hold_q.put(("warmup", notice))
    on_hold.warmup = on_warmup

    box = {}

    def work():
        try:
            box["rec"] = turn(sid, text, on_hold=on_hold, push_ask=push_ask)
        except Exception as e:                                    # noqa: BLE001
            box["err"] = e
        finally:
            hold_q.put(None)

    threading.Thread(target=work, name="voice-turn", daemon=True).start()
    if early:
        yield json.dumps(early, default=str) + "\n"
    phrase = hold_q.get()
    while isinstance(phrase, tuple) and phrase[:1] == ("warmup",):
        # Cold model: tell the page (shown, not spoken), then keep waiting.
        yield json.dumps({"partial": True, "kind": "warmup",
                          "speech": [], "display_text": phrase[1]}) + "\n"
        phrase = hold_q.get()
    spoken_hold = speech_normalize.normalize(phrase) if phrase else None
    if phrase:
        yield json.dumps({"partial": True, "kind": "slack_holding",
                          "speech": [spoken_hold], "display_text": phrase}) + "\n"
        phrase = hold_q.get()
        while isinstance(phrase, tuple) and phrase[:1] == ("warmup",):
            phrase = hold_q.get()
    if box.get("err") is not None:
        e = box["err"]
        _log({"event": "turn_error", "text": text, "error": str(e)})
        err = {"error": str(e), "display_text": "Something went wrong.",
               "speech": ["Something went wrong on my end."]}
        if preface:
            err.update(preface)
        yield json.dumps(err) + "\n"
        return
    rec = dict(box["rec"])
    if spoken_hold and rec.get("speech") and rec["speech"][:1] == [spoken_hold]:
        rec["speech"] = list(rec["speech"][1:])
    if preface:
        extra = dict(preface)
        if "timings_ms" in extra and rec.get("timings_ms"):
            merged = dict(rec["timings_ms"])
            merged.update(extra.pop("timings_ms"))
            rec["timings_ms"] = merged
        rec.update(extra)
    if split_do_it(text)[1]:
        rec["do_it"] = True                   # the page tags the turn "do it"
    if finalize:
        finalize(rec)
    yield json.dumps(rec, default=str) + "\n"


def _flag(v, default=True):
    """Form/JSON boolean: '0', 'false', 'off', 'no' (any case) and False are off."""
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "off", "no")


def _ndjson(gen):
    resp = Response(gen, mimetype="application/x-ndjson")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@voice_bp.post("/api/voice/turn")
def api_turn():
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or request.form or {}
    text = (data.get("text") or "").strip()
    sid = (data.get("session_id") or request.remote_addr or "default").strip()
    if not text:
        return jsonify({"error": "text is required"}), 400
    _sync_labs_screen(_session(sid), data)
    return _ndjson(_iter_turn_ndjson(sid, text, push_ask=_flag(data.get("push_ask"))))


@voice_bp.post("/api/voice/audio_turn")
def api_audio_turn():
    """Thin clients: WAV in, answer + WAV out. STT and TTS happen here.

    The body is NDJSON. A GrokSlack ask sends the holding line first and keeps
    this request open until the thread replies, so the page can speak that
    line and leave the microphone closed for the wait.
    """
    if not _authorized():
        return _deny()
    sid = (request.form.get("session_id") or request.remote_addr or "default").strip()
    _sync_labs_screen(_session(sid), request.form)
    want_audio = request.form.get("want_audio", "1") != "0"
    # Tap to talk while a song is up: the page pauses playback before this
    # clip is heard, and says so here so a real command is not dropped as lyrics
    # if the status report has not landed yet.
    if request.form.get("music_hold") == "paused":
        hold = _session(sid).get("music")
        if hold and hold.get("status") == "playing":
            hold["status"] = "paused"
            hold["at"] = time.time()
    f = request.files.get("audio")
    text = (request.form.get("text") or "").strip()
    timings = {}
    speaker = None
    if f is not None and not text:
        try:
            pcm = wav_to_pcm16k(f.read())
        except Exception as e:                                    # noqa: BLE001
            return jsonify({"error": f"bad audio: {e}"}), 400
        # Voice activity + the user's voiceprint, before any transcription. A clip
        # that is only noise or not the user is ignored like a cough. When other
        # people share the recording, only the stretches that match him are
        # transcribed. A live session keeps listening either way.
        speaker, pcm = speaker_id.focus(pcm, source="page")
        if speaker.get("ms") is not None:
            timings["spk"] = speaker["ms"]
        if (not speaker["ok"] and speaker["reason"] == "not_you"
                and (speaker.get("speech_s") or 0) <= SHORT_REPLY_S
                and _session(sid).get("pending") not in (None, "note_body", "note_add")):
            speaker = {**speaker, "ok": True, "reason": "short_reply"}
        if not speaker["ok"]:
            _log({"event": "speaker_ignored", "reason": speaker["reason"], "score": speaker.get("score"),
                  "threshold": speaker.get("threshold"), "speech_s": speaker.get("speech_s")})
            why = ("That didn't sound like you" if speaker["reason"] == "not_you" else "No speech heard")
            return jsonify({"transcript": "", "ignored": speaker["reason"], "speaker": speaker,
                            "display_text": f"(ignored: {why.lower()})", "speech": [],
                            "audio_b64": None, "timings_ms": timings})
        t = time.perf_counter()
        try:
            text = (transcribe(pcm) or "").strip()
        except Exception as e:                                    # noqa: BLE001
            _log({"event": "stt_error", "error": str(e)})
            return jsonify({"error": f"speech to text failed: {e}"}), 502
        timings["stt"] = round((time.perf_counter() - t) * 1000)
        # While a song plays the mic hears it too: only "Albert, ..." or a
        # music / news command counts; lyrics are ignored like a cough.
        if text and music_playing(_session(sid)) and not re.match(r"^\s*(?:(?:hey|ok|okay)[\s,]*)?albert\b", text, re.I) \
                and not music_control_text(speech_normalize.normalize_input(text)):
            _log({"event": "music_ignored", "chars": len(text)})
            return jsonify({"transcript": "", "ignored": "music", "display_text": "(ignored: music playing)",
                            "speech": [], "audio_b64": None, "timings_ms": timings})
    if not text:
        return jsonify({"transcript": "", "display_text": "", "speech": ["I didn't hear anything."],
                        "audio_b64": None, "timings_ms": timings})

    def finalize(rec):
        if want_audio and rec.get("speech"):
            t = time.perf_counter()
            try:
                rec["audio_b64"] = base64.b64encode(synthesize(rec["speech"])).decode()
            except Exception as e:                                # noqa: BLE001
                _log({"event": "tts_error", "error": str(e)})
                rec["audio_b64"] = None
            rec.setdefault("timings_ms", {})["tts"] = round((time.perf_counter() - t) * 1000)
        else:
            rec["audio_b64"] = None

    # A spoken question: its words go to the page right away (the answer follows).
    early = ({"partial": True, "kind": "transcript", "transcript": text, "speech": [], "display_text": ""}
             if f is not None else None)
    preface = {"transcript": text, "timings_ms": timings}
    if speaker is not None and speaker.get("score") is not None:
        preface["speaker"] = {"score": speaker["score"], "threshold": speaker.get("threshold")}
    return _ndjson(_iter_turn_ndjson(
        sid, text, preface=preface, finalize=finalize, early=early,
        push_ask=_flag(request.form.get("push_ask"))))


@voice_bp.post("/api/voice/peek")
def api_peek():
    """Did the utterance so far end with "do it"? The page sends the last few
    seconds of audio at each short pause while it is still listening; the small
    fast Whisper (CFG["stt_fast"], ~0.3 s) listens for the command. If that
    service is down or slow this says no, and the normal silence timeout applies."""
    if not _authorized():
        return _deny()
    f = request.files.get("audio")
    if f is None:
        return jsonify({"error": "audio is required"}), 400
    t = time.perf_counter()
    try:
        pcm = wav_to_pcm16k(f.read())
        # Same voice lock as a real turn, so someone else saying "do it" does
        # not send the request. Not logged: a peek happens at every pause.
        speaker, pcm = speaker_id.focus(pcm, source="peek", log=False)
        if not speaker.get("ok", True):
            return jsonify({"do_it": False, "ignored": speaker.get("reason"),
                            "ms": round((time.perf_counter() - t) * 1000)})
        text = (_run(asyncio.wait_for(_stt_async(pcm, *CFG["stt_fast"]), 3.0)) or "").strip()
    except Exception as e:                                        # noqa: BLE001
        return jsonify({"do_it": False, "error": str(e)[:200] or type(e).__name__})
    hit = split_do_it(text, peek=True)[1]
    ms = round((time.perf_counter() - t) * 1000)
    if hit:
        _log({"event": "do_it_peek", "text": text, "ms": ms})
    return jsonify({"do_it": hit, "text": text, "ms": ms})


# ------------------------------------------------------------------ the user's voiceprint
def _speaker_pcm():
    f = request.files.get("audio")
    if f is None:
        return None
    return wav_to_pcm16k(f.read())


@voice_bp.get("/api/voice/speaker")
def api_speaker_status():
    """Voiceprint status: samples saved, on/off, threshold, the phrases to read."""
    if not _authorized():
        return _deny()
    return jsonify(speaker_id.status())


@voice_bp.post("/api/voice/speaker/enroll")
def api_speaker_enroll():
    """One enrollment sample (WAV, the user reading a phrase)."""
    if not _authorized():
        return _deny()
    try:
        pcm = _speaker_pcm()
    except Exception as e:                                        # noqa: BLE001
        return jsonify({"ok": False, "message": f"bad audio: {e}"}), 400
    if pcm is None:
        return jsonify({"ok": False, "message": "no audio"}), 400
    ok, msg, st = speaker_id.enroll(pcm)
    _log({"event": "speaker_enroll", "ok": ok, "samples": st["samples"], "auto_threshold": st.get("auto_threshold")})
    return jsonify({"ok": ok, "message": msg, "status": st})


@voice_bp.post("/api/voice/speaker/clear")
def api_speaker_clear():
    if not _authorized():
        return _deny()
    _log({"event": "speaker_clear"})
    return jsonify(speaker_id.clear())


@voice_bp.post("/api/voice/reload_persona")
def api_reload_persona():
    """Re-read persona/albert_core.md and persona/albert_learned.md into the
    system prompt. File changes are also picked up on the next Qwen turn."""
    if not _authorized():
        return _deny()
    text = reload_persona()
    _log({"event": "persona_reload", "chars": len(text)})
    return jsonify({"ok": True, "chars": len(text)})


@voice_bp.post("/api/voice/speaker/settings")
def api_speaker_settings():
    """{"enabled": bool, "drop_noise": bool, "threshold": number | "auto"}"""
    if not _authorized():
        return _deny()
    b = request.get_json(silent=True) or {}
    try:
        st = speaker_id.settings(enabled=b.get("enabled"), drop_noise=b.get("drop_noise"),
                                 threshold_value=b["threshold"] if "threshold" in b else "keep")
    except (TypeError, ValueError):
        return jsonify({"error": "threshold must be a number or 'auto'"}), 400
    _log({"event": "speaker_settings", "enabled": st["enabled"], "drop_noise": st["drop_noise"], "threshold": st["threshold"]})
    return jsonify(st)


@voice_bp.post("/api/voice/speaker/check")
def api_speaker_check():
    """For clients that do their own speech to text (voice_client.py): is this
    clip the user? Same answer the page's turns get."""
    if not _authorized():
        return _deny()
    try:
        pcm = _speaker_pcm()
    except Exception as e:                                        # noqa: BLE001
        return jsonify({"ok": True, "reason": "error", "error": f"bad audio: {e}"}), 400
    if pcm is None:
        return jsonify({"ok": True, "reason": "error", "error": "no audio"}), 400
    return jsonify(speaker_id.check(pcm, source=(request.form.get("source") or "client")[:40]))


@voice_bp.post("/api/voice/tts")
def api_tts():
    """One sentence -> WAV. Lets a client pipeline: play sentence n while
    sentence n+1 synthesizes (Step 6 rule, applied to the browser too)."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or request.form or {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "text is required"}), 400
    short = len(text) <= 60
    try:
        wav = _tts_cached(text) if short else synthesize([text])
        if data.get("fmt") == "opus":
            ogg = _opus_cached(text, wav) if short else wav_to_opus(wav)
            if ogg:
                return Response(ogg, mimetype="audio/ogg")
    except Exception as e:                                        # noqa: BLE001
        return jsonify({"error": f"tts failed: {e}"}), 502
    return Response(wav, mimetype="audio/wav")


@voice_bp.post("/api/voice/cancel")
def api_cancel():
    """The page's talk button was tapped while Albert was thinking. The server
    may still finish the work (a Slack post already made stays made), but what
    the turn leaves pending is dropped now and again when it finishes."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    sid = (data.get("session_id") or request.remote_addr or "default").strip()
    s = _session(sid)
    s["cancel_at"] = time.time()
    _drop_cancelled(s)
    _log({"event": "client_cancel", "why": str(data.get("why") or "")[:20]})
    return jsonify({"ok": True})


@voice_bp.post("/api/voice/clientlog")
def api_clientlog():
    """Timings only the browser can see (audio download, playback, mic open)."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    rec = {"event": "client", "what": str(data.get("what") or "")[:40]}
    if data.get("why"):
        rec["why"] = str(data["why"])[:20]                  # why a capture ended (silence / away / tap ...)
    for k in ("ms", "fetch_ms", "play_ms", "mic_ms", "voice_ms", "quiet_ms", "silence_ms", "orphans"):
        if isinstance(data.get(k), (int, float)):
            rec[k] = round(data[k])
    _log(rec)
    return jsonify({"ok": True})


# QUEUE-FLOW (disabled 2026-09-25): inbox peek / ack / read. The page no longer polls.
# ------------------------------------------------------------------ Local = the Ask screen in My Data mode
# The page's Local button (and Enter in the typed box). Same code as Ask's
# My Data "Ask" button (blueprints.ask.my_data_lookup): cache candidates,
# notes, saved conversations, lab reports -- shown for review, nothing spoken,
# nothing sent off the box. "Use" on a cache match runs it the way Ask's
# "Use this query" / "Use cached answer" does (blueprints.ask.run_cached_entry).
def _json_resp(obj, status=200):
    return Response(json.dumps(obj, default=str), status=status, mimetype="application/json")


@voice_bp.post("/api/voice/local")
def api_local():
    if not _authorized():
        return _deny()
    from blueprints import ask as ask_mod
    data = request.get_json(silent=True) or request.form or {}
    q = (data.get("text") or data.get("question") or "").strip()
    q = split_do_it(q)[0].strip()              # "..., do it" typed here is just the go signal
    if not q:
        return jsonify({"error": "text is required"}), 400
    s = _session(data.get("session_id") or "default")
    _sync_labs_screen(s, data)
    # Typed in the box (this endpoint, not /api/voice/turn): open the page
    # instead of searching My Data.
    nq = speech_normalize.normalize_input(q)
    t_local = time.perf_counter()
    timings0 = {"route": 0, "llm": 0, "tools": 0, "total": 0}
    rec = _workout_calendar_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _drug_calendar_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _med_taken_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _purchasing_nav_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _money_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _note_nav_turn(s, nq, [], timings0, t_local, q)
    if rec is None:
        rec = _page_nav_turn(s, nq, [], timings0, t_local, q)
    if rec is not None:
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _lab_records_turn(s, speech_normalize.normalize_input(q), [], {"route": 0, "llm": 0, "tools": 0, "total": 0},
                     time.perf_counter(), q)
    if rec is not None:
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _labs_turn(s, speech_normalize.normalize_input(q), [], {"route": 0, "llm": 0, "tools": 0, "total": 0},
                     time.perf_counter(), q)
    if rec is not None:                        # "List my lab reports", next, edit / print id number, typed
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _expense_report_turn(s, speech_normalize.normalize_input(q), [],
                               {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:                        # "List all my expenses", typed
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _purchase_month_turn(s, speech_normalize.normalize_input(q), [],
                               {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:                        # "List my paid purchases for November 2026", typed
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _receipt_range_turn(s, speech_normalize.normalize_input(q), [],
                              {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _receipt_month_turn(s, speech_normalize.normalize_input(q), [],
                              {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:                        # "List my receipts for December 2026", typed
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    rec = _catalog_list_turn(s, speech_normalize.normalize_input(q), [],
                             {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:                        # "List my playlists / vendors ...", next, typed
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    if _LIST_NOTES.match(speech_normalize.normalize_input(q)):
        # "List my notes" typed and sent with Local: the list, not a search.
        s = _session(data.get("session_id") or "default")
        p = notes_page(0)
        s["notes_list"] = {"offset": p["offset"], "total": p["total"], "at": time.time()} if p["total"] else None
        p["display_text"] = notes_page_line(p)
        _log({"event": "local", "text": q, "kind": "notes_page", "total": p["total"]})
        return _json_resp({"question": q, "kind": "notes_page", "notes_page": p,
                           "display_text": p["display_text"], "speech": [p["display_text"]]})
    nq = speech_normalize.normalize_input(q)
    rec = _mail_turn(_session(data.get("session_id") or "default"), nq, [],
                     {"route": 0, "llm": 0, "tools": 0, "total": 0}, time.perf_counter(), q)
    if rec is not None:                        # send / reply / delete / rules, typed with Local
        _log({"event": "local", "text": q, "kind": rec.get("kind")})
        return _json_resp({"question": q, **rec})
    if email_trigger(nq) or _email_active(_session(data.get("session_id") or "default")):
        # "List my email" / "List my daily mail updates" / "start first message"
        # typed with Local: the email list or reader, not a My Data search.
        s = _session(data.get("session_id") or "default")
        rec = _email_turn(s, nq, [], {"route": 0, "llm": 0, "tools": 0, "total": 0},
                          time.perf_counter(), q)
        if rec is not None:
            _log({"event": "local", "text": q, "kind": rec.get("kind")})
            return _json_resp({"question": q, **rec})
    t = time.perf_counter()
    found = ask_mod.my_data_lookup(q)
    ms = round((time.perf_counter() - t) * 1000)
    _log({"event": "local", "text": q, "timings_ms": {"total": ms},
          "counts": {k: len(found[k]) for k in ("candidates", "note_hits", "conv_hits", "lab_hits")}})
    out = {"question": q, "min_sim": ask_mod.MIN_SIM, "timings_ms": {"total": ms}}
    if any(found.get(k) for k in ("candidates", "note_hits", "conv_hits", "lab_hits", "purchasing")):
        _local_cards(out, _session(data.get("session_id") or "default"), q, found, source="albert_local")
    out.update(found)
    return _json_resp(out)


# ------------------------------------------------------------------ edit the note on screen
# Albert reads a note aloud; the title on screen opens it here. Same store and
# the same re-embedding as the Notes screen -- the page keeps the microphone
# session alive instead of navigating away from it.
@voice_bp.get("/api/voice/note/<int:note_id>")
def api_note_get(note_id):
    if not _authorized():
        return _deny()
    with connect() as conn, conn.cursor() as cur:
        n = note_store.get_note(cur, note_id)
    if not n:
        return jsonify({"error": "That note no longer exists."}), 404
    return _json_resp({"note_id": n["note_id"], "title": n["title"], "body": n["body"] or "",
                       "aliases": list(n.get("aliases") or []),
                       "note_date": str(n["note_date"]) if n["note_date"] else "",
                       "url": _notes_url(n["note_id"])})


@voice_bp.post("/api/voice/note/<int:note_id>")
def api_note_save(note_id):
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or request.form or {}
    title = (data.get("title") or "").strip()
    if not title:
        return jsonify({"error": "A note needs a title."}), 400
    try:
        with connect() as conn, conn.cursor() as cur:
            if not note_store.get_note(cur, note_id):
                return jsonify({"error": "That note no longer exists."}), 404
            note_store.update_note(cur, note_id, title, data.get("body") or "",
                                   (data.get("note_date") or "").strip() or None,
                                   model=headless().eng._model,
                                   aliases=data.get("aliases"))      # absent: kept as they are
            conn.commit()
            aliases = list((note_store.get_note(cur, note_id) or {}).get("aliases") or [])
    except psycopg.errors.UniqueViolation:
        return jsonify({"error": "Another note already has that title."}), 409
    except ValueError as e:                                       # a date that is not a date
        return jsonify({"error": str(e)}), 400
    _log({"event": "note_edited", "note_id": note_id, "title": title})
    return _json_resp({"saved": True, "note_id": note_id, "title": title,
                       "body": data.get("body") or "", "aliases": aliases,
                       "note_date": (data.get("note_date") or "").strip()})


@voice_bp.get("/api/voice/email")
def api_email_page():
    """Email list for the page buttons. group=unread|daily loads it fresh;
    offset pages the one held in the session; stop=1 closes it."""
    if not _authorized():
        return _deny()
    s = _session(request.args.get("session_id") or "default")
    if request.args.get("stop"):
        s.pop("email", None)
        return _json_resp({"closed": True, "speech": ["OK"]})
    try:
        offset = int(request.args.get("offset") or 0)
    except ValueError:
        return jsonify({"error": "offset must be a number"}), 400
    group = request.args.get("group")
    try:
        if group:
            if group not in gmail_reader.GROUPS:
                return jsonify({"error": "group must be unread or daily"}), 400
            e = email_load(s, group)
        else:
            e = _email_active(s)
            if not e:
                return jsonify({"error": "No email list is open."}), 404
    except gmail_reader.NotConnected:
        return _json_resp({"error": EMAIL_OFF, "speech": [EMAIL_OFF], "kind": "email_off"})
    p = email_page(e["items"], offset, e["group"])
    e["offset"], e["at"] = p["offset"], time.time()
    p["display_text"] = email_page_line(p)
    return _json_resp(p)


@voice_bp.get("/api/voice/email/<int:index>")
def api_email_read(index):
    """One message of the open list (tap a row): text plus the sentences to speak."""
    if not _authorized():
        return _deny()
    s = _session(request.args.get("session_id") or "default")
    e = _email_active(s)
    if not e or not 0 <= index < len(e["items"]):
        return jsonify({"error": "That message isn't in the open list."}), 404
    try:
        msg, speech = email_read(s, index)
    except gmail_reader.NotConnected:
        return _json_resp({"error": EMAIL_OFF, "speech": [EMAIL_OFF], "kind": "email_off"})
    if msg["is_last"] and len(e["items"]) > 1:
        speech.append("That was the last message.")
    return _json_resp({"kind": "email_msg", "email_msg": msg, "speech": speech,
                       "display_text": msg["subject"]})


@voice_bp.post("/api/voice/mail/confirm")
def api_mail_confirm():
    """The Send / Delete / Cancel buttons. yes must be true to do anything."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    s = _session(data.get("session_id") or "default")
    try:
        line, kind = mail_execute(s, data.get("token") or "", data.get("yes") is True)
    except gmail_reader.NotConnected:
        line, kind = EMAIL_OFF, "email_off"
    except Exception as e:                                        # noqa: BLE001
        _log({"event": "mail_error", "error": str(e)})
        line, kind = "That didn't work: nothing was sent or deleted.", "mail_error"
    out = {"kind": kind, "display_text": line, "speech": [line]}
    e = _email_active(s)
    if e and kind == "mail_trashed":
        out["email_page"] = email_page(e["items"], e["offset"], e["group"])
    return _json_resp(out)


@voice_bp.post("/api/voice/email/<int:index>/delete")
def api_email_delete_ask(index):
    """Row Delete button: asks first (mail_confirm), never deletes here."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    s = _session(data.get("session_id") or "default")
    e = _email_active(s)
    if not e or not 0 <= index < len(e["items"]):
        return jsonify({"error": "That message isn't in the open list."}), 404
    p = _new_trash(s, [e["items"][index]], "delete button")
    line = _trash_line(p)
    return _json_resp({"kind": "mail_confirm", "mail_confirm": _confirm_payload(p),
                       "display_text": line, "speech": [line]})


@voice_bp.get("/api/voice/mail_rules")
def api_rules_list():
    if not _authorized():
        return _deny()
    rules = gmail_actions.load_rules()
    return _json_resp({"rules": [{**r, "query": gmail_actions.rule_query(r)} for r in rules],
                       "cap": gmail_actions.BATCH_CAP})


@voice_bp.post("/api/voice/mail_rules")
def api_rules_save():
    """Create (no id) or update (id) a rule."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    rules = gmail_actions.load_rules()
    try:
        r = gmail_actions.clean_rule(data, data.get("id"))
    except (ValueError, TypeError) as e:
        return jsonify({"error": str(e)}), 400
    if any(x["name"].lower() == r["name"].lower() and x["id"] != r["id"] for x in rules):
        return jsonify({"error": "Another rule has that name."}), 409
    rules = [x for x in rules if x["id"] != r["id"]] + [r] if any(x["id"] == r["id"] for x in rules) else rules + [r]
    gmail_actions.save_rules(rules)
    _log({"event": "mail_rule_saved", "rule": r["name"]})
    return _json_resp({"saved": True, "rule": {**r, "query": gmail_actions.rule_query(r)}})


@voice_bp.delete("/api/voice/mail_rules/<rid>")
def api_rules_delete(rid):
    if not _authorized():
        return _deny()
    rules = gmail_actions.load_rules()
    left = [x for x in rules if x["id"] != rid]
    if len(left) == len(rules):
        return jsonify({"error": "No such rule."}), 404
    gmail_actions.save_rules(left)
    return _json_resp({"deleted": True})


@voice_bp.post("/api/voice/mail_rules/<rid>/preview")
def api_rules_preview(rid):
    """Preview: count and first 10 matches, held for one confirmation."""
    if not _authorized():
        return _deny()
    data = request.get_json(silent=True) or {}
    s = _session(data.get("session_id") or "default")
    found = [x for x in gmail_actions.load_rules() if x["id"] == rid]
    if not found:
        return jsonify({"error": "No such rule."}), 404
    try:
        items, capped, _ = _rule_batch(found)
    except gmail_reader.NotConnected:
        return _json_resp({"error": EMAIL_OFF, "speech": [EMAIL_OFF], "kind": "email_off"})
    p = _new_trash(s, items, "rule", rule=found[0]["name"], capped=capped)
    line = _trash_line(p)
    if not items:
        s.pop("mail_pending", None)
        return _json_resp({"kind": "mail_none", "display_text": line, "speech": [line]})
    return _json_resp({"kind": "mail_confirm", "mail_confirm": _confirm_payload(p),
                       "display_text": line, "speech": [line]})


@voice_bp.get("/api/voice/notes")
def api_notes_page():
    """A page of note titles for the List notes view. session_id keeps the
    spoken "next" in step with the buttons; stop=1 closes the list."""
    if not _authorized():
        return _deny()
    s = _session(request.args.get("session_id") or "default")
    if request.args.get("stop"):
        s.pop("notes_list", None)
        return _json_resp({"closed": True, "speech": ["OK"]})
    try:
        offset = int(request.args.get("offset") or 0)
    except ValueError:
        return jsonify({"error": "offset must be a number"}), 400
    p = notes_page(offset)
    s["notes_list"] = {"offset": p["offset"], "total": p["total"], "at": time.time()} if p["total"] else None
    p["display_text"] = notes_page_line(p)
    return _json_resp(p)


@voice_bp.get("/api/voice/labs")
def api_labs_page():
    """A page of lab reports for the Previous 10 / List next 10 buttons and the
    read-only report's Exit. The ids it puts on screen reach the session with the
    next turn (lab_ids), so nothing is kept here."""
    if not _authorized():
        return _deny()
    try:
        offset = int(request.args.get("offset") or 0)
    except ValueError:
        return jsonify({"error": "offset must be a number"}), 400
    p = labs_page(offset)
    p["display_text"] = labs_page_line(p)
    return _json_resp(p)


def _notes_url(note_id, return_to=None):
    try:
        if return_to:
            return url_for("notes.edit", note_id=note_id, return_to=return_to)
        return url_for("notes.edit", note_id=note_id)
    except Exception:                                             # noqa: BLE001 -- no request context
        path = f"/notes/{note_id}"
        return f"{path}?return_to={return_to}" if return_to else path


@voice_bp.post("/api/voice/local/use")
def api_local_use():
    if not _authorized():
        return _deny()
    from blueprints import ask as ask_mod
    data = request.get_json(silent=True) or {}
    try:
        entry_id = int(data.get("entry_id") or 0)
    except (TypeError, ValueError):
        entry_id = 0
    entry = ask_mod.get_cached_entry(entry_id) if entry_id else None
    if entry is None:
        return jsonify({"error": "That cache entry no longer exists."}), 404
    if entry["entry_type"] == "answer":
        ask_mod._eng().record_use(entry["id"])
        return _json_resp({"kind": "answer", "display_text": entry["answer_text"] or "",
                           "label": f"Cached answer · saved {entry['created_date']} "
                                    f"(from {entry['source_ai'] or 'manual'})"})
    spec = entry.get("param_spec") or []
    values = [str(v).strip() for v in (data.get("values") or [])]
    if len(values) != len(spec) or any(not v for v in values):
        return jsonify({"error": "Fill in the parameters first.", "param_spec": spec}), 400
    try:
        cols, rows, trunc = ask_mod.run_cached_entry(entry, values)
    except ask_mod.AskError as e:
        if getattr(e, "invalidated", False):
            return jsonify({"error": "That cached query was built against an older schema and no "
                                     "longer runs; it has been invalidated. Re-ask it on the Ask screen."}), 409
        return jsonify({"error": str(e)}), 422
    return _json_resp({"kind": "sql", "summary": entry["summary"], "sql": entry["sql_template"],
                       "label": f"Cached query · used {entry['use_count'] + 1}×",
                       "table": {"cols": cols, "rows": rows, "truncated": trunc}})


# @voice_bp.get("/api/voice/inbox")
# def api_inbox():
#     """Peek: the 'Grok answered ...' notice, if any, without marking it said.
#     The page speaks it only while nobody is talking, then POSTs the ids back."""
#     if not _authorized():
#         return _deny()
#     try:
#         import slack_inbox
#         rows = slack_inbox.unannounced()
#     except Exception:
#         rows = []
#     speech = slack_inbox.notice(rows) if rows else []
#     return jsonify({"ids": [r["inbox_id"] for r in rows],
#                     "speech": [speech_normalize.normalize(x) for x in speech],
#                     "display_text": " ".join(speech)})
#
#
# @voice_bp.post("/api/voice/inbox/ack")
# def api_inbox_ack():
#     if not _authorized():
#         return _deny()
#     ids = [int(i) for i in ((request.get_json(silent=True) or {}).get("ids") or []) if str(i).isdigit()]
#     import slack_inbox
#     slack_inbox.mark_announced(ids)
#     return jsonify({"ok": True, "count": len(ids)})
#
#
# @voice_bp.post("/api/voice/inbox/read")
# def api_inbox_read():
#     """Read every arrived answer aloud. Used when the microphone is open or
#     Albert is waiting, so he speaks the answer instead of 'say play'."""
#     if not _authorized():
#         return _deny()
#     s = _session(sid)
#     speech, display = _speak_arrived(s)
#     return jsonify({"speech": [speech_normalize.normalize(x) for x in speech if x.strip()],
#                     "display_text": display, "mute": bool(s.get("muted"))})
#
#



def _voice_edition():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "windows", "installer", "edition.json")
    try:
        import json
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("edition")
    except (OSError, ValueError):
        return None


def _voice_root():
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Albert")


def _speech_listening():
    import socket
    for port in (10300, 10200):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except OSError:
            pass
    return False


def _stop_speech_processes():
    import subprocess
    script = (
        "$needles = @('windows_services.py','wyoming_faster_whisper','wyoming_kokoro', 'windows_kokoro','Start-Voice.ps1'); "
        "Get-CimInstance Win32_Process | Where-Object { $cmd = $_.CommandLine; "
        "$cmd -and ($needles | Where-Object { $cmd.Contains($_) }) } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        timeout=30, check=False,
        creationflags=getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0),
    )



def _voice_processes_running():
    import subprocess
    script = (
        "$needles = @('windows_services.py','wyoming_faster_whisper','wyoming_kokoro', 'windows_kokoro','Start-Voice.ps1'); "
        "$found = @(Get-CimInstance Win32_Process | Where-Object { $cmd = $_.CommandLine; "
        "$cmd -and $cmd -notlike '*Get-CimInstance*' -and ($needles | Where-Object { $cmd.Contains($_) }) }); "
        "if ($found.Count) { 'yes' } else { 'no' }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=20, check=False, capture_output=True, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "yes" in (result.stdout or "")


def _whisper_download_bytes():
    folder = os.path.join(os.path.expanduser("~"), "voice", "models", "whisper")
    total = 0
    if not os.path.isdir(folder):
        return 0
    for dirpath, _dirs, files in os.walk(folder):
        for name in files:
            if name.endswith(".incomplete") or name == "model.bin":
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    pass
    return total


def _voice_failure_message():
    log = os.path.join(_voice_root(), "voice-start.log")
    try:
        text = open(log, encoding="utf-8", errors="replace").read()
    except OSError:
        text = ""
    downloaded = _whisper_download_bytes()
    if "NotImplementedError" in text or "TTS exited" in text:
        reason = "Voice failed. Speech output crashed on Windows."
    elif "Voice servers stopped" in text or "Traceback" in text:
        reason = "Voice failed. The speech servers stopped."
    else:
        reason = "Voice failed. It stopped before it was ready."
    if downloaded <= 0:
        return reason + " The Whisper download did not finish."
    return reason + " The Whisper download stopped before voice was ready."


def _voice_power_state():
    root = _voice_root()
    if os.path.isfile(os.path.join(root, "voice-stopped")):
        return {"state": "stopped", "message": "Voice is stopped. Albert is still running."}
    if _speech_listening():
        return {"state": "running", "message": "Voice is running."}
    running = _voice_processes_running()
    status = ""
    try:
        status = open(os.path.join(root, "voice-start.status"), encoding="utf-8").read().strip()
    except OSError:
        status = ""
    if running:
        size = _whisper_download_bytes()
        if size <= 0:
            message = "Voice is starting. The Whisper download has not saved any data yet."
        else:
            message = "Voice is starting. Whisper downloaded so far: %.1f MB." % (size / (1024 * 1024))
        return {"state": "starting", "message": message}
    if status in ("failed", "starting"):
        return {"state": "failed", "message": _voice_failure_message()}
    return {"state": "off", "message": ""}


@voice_bp.post("/api/voice/start")
def api_voice_start():
    if not _authorized():
        return _deny()
    if os.name != "nt" or _voice_edition() != "VL-4B":
        return jsonify({"ok": False, "message": "Voice start from this page is only set up for VL-4B on Windows."}), 400
    root = _voice_root()
    if not os.path.isfile(os.path.join(root, "speech-installed")):
        return jsonify({"ok": False, "message": "Voice is not installed."}), 409
    marker = os.path.join(root, "voice-stopped")
    try:
        os.remove(marker)
    except FileNotFoundError:
        pass
    if _speech_listening():
        return jsonify({"ok": True, "message": "Voice is already running."})
    import subprocess
    pwsh = os.path.join(root, "pwsh", "pwsh.exe")
    if not os.path.isfile(pwsh):
        pwsh = "pwsh"
    script = os.path.join(root, "app", "windows", "Start-Voice.ps1")
    subprocess.Popen(
        [pwsh, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-File", script, "-Fast"],
        cwd=os.path.join(root, "app"),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    return jsonify({"ok": True, "message": "Voice is starting. The first start downloads Whisper, about 1.5 GB."})



@voice_bp.get("/api/voice/power")
def api_voice_power():
    if not _authorized():
        return _deny()
    if os.name != "nt" or _voice_edition() != "VL-4B":
        return jsonify({"state": "off", "message": ""})
    return jsonify(_voice_power_state())


@voice_bp.post("/api/voice/stop")
def api_voice_stop():
    if not _authorized():
        return _deny()
    if os.name != "nt" or _voice_edition() != "VL-4B":
        return jsonify({"ok": False, "message": "Voice stop from this page is only set up for VL-4B on Windows."}), 400
    _stop_speech_processes()
    marker = os.path.join(_voice_root(), "voice-stopped")
    with open(marker, "w", encoding="utf-8") as f:
        f.write("stopped\n")
    return jsonify({"ok": True, "message": "Voice stopped. Albert is still running."})


@voice_bp.get("/api/voice/health")
def api_health():
    if not _authorized():
        return _deny()
    import socket

    def up(host, port):
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            return False
    ok_ollama = False
    try:
        import urllib.request
        with urllib.request.urlopen(CFG["ollama"] + "/api/tags", timeout=2) as r:
            ok_ollama = r.status == 200
    except Exception:                                             # noqa: BLE001
        pass
    return jsonify({"name": NAME, "ollama": ok_ollama, "model": CFG["model"],
                    "stt": up(*CFG["stt"]), "tts": up(*CFG["tts"]), "stt_fast": up(*CFG["stt_fast"]),
                    "headless_warm": _HEADLESS is not None and _HEADLESS.eng._model is not None,
                    "token_required": bool(CFG["token"]), "fast_path": CFG["fast_path"]})


# ------------------------------------------------------------------ the browser client
PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<script>/* A screen opened over Albert (Workout Calendar...) came back here inside its frame: close the frame, do not start a second Albert. */
if(window.self!==window.top){try{if(window.parent.albertScreenDone){window.__albertFramed=true;window.parent.albertScreenDone();window.stop()}}catch(e){}}</script>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=theme-color content="#1d3b2f">
<link rel=manifest href="/voice/manifest.json">
<link rel=icon href="/voice/icon.svg">
<link rel=apple-touch-icon href="/voice/icon.svg">
<title>{{ name }}</title>
<style>
:root{--bg:#0f1a15;--card:#16241d;--ink:#e9f1ec;--mut:#8fa79b;--green:#2f9e63;--red:#c4483f;--amber:#c99a2e}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid #223529}
header h1{font-size:18px;margin:0;flex:1}header a{color:var(--mut);text-decoration:none;font-size:14px}
#voicepower{display:flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap;padding:10px 18px;border-bottom:1px solid #223529}
#voicepower button{padding:9px 16px;border-radius:9px;border:none;background:#2a4034;color:var(--ink);font:inherit;font-weight:700;cursor:pointer}
#voicestop{background:#5a3030}
#install{display:flex;gap:10px;align-items:center;justify-content:center;flex-wrap:wrap;padding:10px 18px;border-bottom:1px solid #223529;font-size:14px;color:var(--mut)}
#install[hidden]{display:none}
#installbtn{padding:9px 18px;border-radius:9px;border:none;background:var(--green);color:#fff;font:inherit;font-weight:700;cursor:pointer}
main{flex:1;display:flex;flex-direction:column;gap:14px;padding:16px;max-width:720px;width:100%;margin:0 auto}
.talk{display:flex;flex-direction:column;align-items:center;gap:10px;padding:10px 0}
#btn{width:170px;height:170px;border-radius:50%;border:none;background:var(--green);color:#fff;font-size:22px;font-weight:700;
     box-shadow:0 10px 30px rgba(47,158,99,.35);transition:transform .08s,background .2s;cursor:pointer;-webkit-tap-highlight-color:transparent}
#btn:active{transform:scale(.96)}#btn.rec{background:var(--red);box-shadow:0 10px 30px rgba(196,72,63,.45);animation:pulse 1.2s infinite}
#btn.busy{background:var(--amber);animation:none}#btn:disabled{opacity:.6}
#btn.live{box-shadow:0 0 0 6px rgba(47,158,99,.25),0 10px 30px rgba(47,158,99,.35)}#btn.live.rec{box-shadow:0 0 0 6px rgba(196,72,63,.25),0 10px 30px rgba(196,72,63,.45)}
@keyframes pulse{0%{transform:scale(1)}50%{transform:scale(1.04)}100%{transform:scale(1)}}
#status{color:var(--mut);min-height:22px;font-size:14px}
.card{background:var(--card);border:1px solid #223529;border-radius:12px;padding:12px 14px}
.card .k{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);margin-bottom:4px}
.card .v{white-space:pre-wrap}
.tag{display:inline-block;font-size:11px;padding:2px 7px;border-radius:9px;background:#223529;color:var(--mut);margin-left:6px}
.tag.ok{color:#9fe0b8}.tag.no{color:#f0b5b0}
form.type{display:flex;flex-direction:column;align-items:stretch;gap:8px}
form.type textarea{width:100%;resize:none;overflow:auto;line-height:1.4;padding:11px 12px;border-radius:9px;border:1px solid #2a4034;background:#0c1511;color:var(--ink);font:inherit}
form.type button{align-self:flex-start;padding:11px 16px;border-radius:9px;border:none;background:#2a4034;color:var(--ink);font:inherit;cursor:pointer}
.small{font-size:13px;color:var(--mut)}
#tok{width:100%;padding:8px;border-radius:8px;border:1px solid #2a4034;background:#0c1511;color:var(--ink);font:inherit}
#micbtn{margin-top:4px;padding:8px 16px;border-radius:9px;border:1px solid #2a4034;background:#16241d;color:var(--ink);font:600 14px inherit;cursor:pointer}
#micbtn.off{background:#5a3030;border-color:#c4483f}
#answer.rich{white-space:normal}
#np{display:none;gap:12px;align-items:center;margin-bottom:12px}#np.on{display:flex}#ytbox{flex:0 0 160px;width:160px;height:90px;border-radius:8px;overflow:hidden;background:#000}
#ytbox iframe{width:160px;height:90px;border:0}.npinfo{flex:1;min-width:0}#nptitle{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.nprow{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:6px}.nprow button{padding:6px 10px;border-radius:8px;border:none;background:#2a4034;color:var(--ink);font:inherit;font-size:13px;cursor:pointer}
#nptap{background:#2f6f4f!important}#npvol{width:90px}
#npbgl{display:inline-flex;align-items:center;gap:4px;font-size:13px;padding:4px 8px;border-radius:8px;background:#2a4034;cursor:pointer;user-select:none}#npbgl input{margin:0}
#ytbox{background:#000 center/cover no-repeat}#ytbox.aud iframe,#ytbox.aud #yt{visibility:hidden}
@media(max-width:480px){ #ytbox,#ytbox iframe{flex-basis:112px;width:112px;height:63px}}
#answer .nsec{border-left:3px solid transparent;padding:2px 0 2px 10px;margin:6px 0}#answer .nsec.cur{border-left-color:#9fe0b8;background:#16241c}
#answer .nwbtns{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}#answer .nwbtns button{padding:6px 10px;border-radius:8px;border:none;background:#2a4034;color:var(--ink);font:inherit;font-size:13px;cursor:pointer}
#answer .newswarn{color:var(--amber);margin-top:4px}
#train .phrase{font-size:19px;margin:8px 0;padding:10px 12px;border-radius:9px;background:#0c1511;color:var(--ink)}
#train button{margin:4px 6px 4px 0;padding:8px 14px;border-radius:9px;border:none;background:#2a4034;color:var(--ink);font:inherit;cursor:pointer}
#train button.rec{background:var(--red)}#train input[type=number]{width:80px;padding:6px;border-radius:8px;border:1px solid #2a4034;background:#0c1511;color:var(--ink);font:inherit}
#answer .lh{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);margin:14px 0 4px}#answer .lh:first-child{margin-top:0}
#answer .cand{border:1px solid #2a4034;border-radius:10px;padding:10px 12px;margin:8px 0}#answer .cand.sens{border-color:var(--amber)}
#answer .lb{white-space:pre-wrap;margin-top:6px}#answer .scroll{max-height:220px;overflow:auto}
#answer .cand.picked{border-color:#9fe0b8;box-shadow:0 0 0 1px #9fe0b8}#answer .cand{overflow-wrap:anywhere}
#answer .pq{margin-top:6px;white-space:pre-wrap;max-height:4.5em;overflow:auto}
#answer a.openbtn{display:inline-block;padding:7px 12px;border-radius:9px;border:1px solid #2a4034;text-decoration:none;min-height:20px}
#answer pre{background:#0c1511;border-radius:8px;padding:8px;overflow:auto;font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap;margin:6px 0}
#answer button{margin-top:8px;padding:8px 14px;border-radius:9px;border:none;background:#2a4034;color:var(--ink);font:inherit;cursor:pointer}
#answer a{color:#9fe0b8}#answer label{display:block;margin-top:6px}
#answer .pv{display:block;width:100%;margin:4px 0;padding:8px;border-radius:8px;border:1px solid #2a4034;background:#0c1511;color:var(--ink);font:inherit}
#answer .tw{overflow:auto}#answer table.res{border-collapse:collapse;font-size:13px;width:100%}
#answer table.res th{text-align:left;color:var(--mut);font-size:11px;padding:3px 5px}#answer table.res td{padding:4px 5px;border-top:1px solid #223529}
#answer table.labs{min-width:600px}#answer table.labs td{vertical-align:top}#answer table.labs .nw{white-space:nowrap}
#answer a.labid{display:inline-block;padding:2px 4px;font-weight:700}
#answer table.lv th{vertical-align:top;white-space:nowrap}
/* A note Albert just read out: its title opens the editor below. */
.nt{font-weight:700;color:#9fe0b8;cursor:pointer;border-bottom:1px dashed #3d6b52}
.nt:hover,.nt:focus{color:#d8f5e3;outline:none}.nt:after{content:" \270E";font-weight:400;opacity:.6}
#notecard{display:none}#notecard.on{display:block}
#notecard input,#notecard textarea{width:100%;margin-top:6px;padding:8px;border-radius:8px;
 border:1px solid #2a4034;background:#0c1511;color:var(--ink);font:inherit}
#notecard textarea{resize:vertical;white-space:pre-wrap}
#notecard .nrow{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}
#notecard button{padding:8px 14px;border-radius:9px;border:none;background:#2a4034;color:var(--ink);font:inherit;cursor:pointer}
#notecard #nsave{background:#2f6f4f}#notecard a{color:#9fe0b8;font-size:12px}
#notemsg{font-weight:400;text-transform:none;letter-spacing:0;color:var(--mut)}
/* Dark screen (battery): pure black over everything; tap to wake. The page underneath is hidden
   (nothing to paint) except the YouTube box, which stays "visible" under the black so playback is untouched. */
#darkov{position:fixed;inset:0;z-index:2147483647;background:#000;display:none;touch-action:none;cursor:pointer;
 -webkit-tap-highlight-color:transparent;user-select:none;-webkit-user-select:none}
#darkov.on{display:block}
#darkhint{position:absolute;left:0;right:0;bottom:12%;text-align:center;color:#333;font-size:14px;opacity:1;transition:opacity 1.5s}
#darkhint.fade{opacity:0}
body.dark{background:#000}
body.dark *{visibility:hidden;animation:none!important;transition:none!important}
body.dark #darkov,body.dark #darkov *,body.dark #ytbox,body.dark #ytbox *{visibility:visible}
body.dark #darkhint{transition:opacity 1.5s!important}
/* Another screen over Albert while the Player is up (2026-11-24): Albert's page and its player stay loaded underneath. */
#scrov{position:fixed;inset:0;z-index:2147483000;display:none;flex-direction:column;background:var(--bg)}
#scrov.on{display:flex}
#scrbar{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 10px;padding-top:max(6px,env(safe-area-inset-top));background:#1d3b2f;color:var(--ink)}
#scrnote{min-width:0;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
#scrclose{flex:0 0 auto}
#scrframe{flex:1 1 auto;width:100%;border:0;background:#fff}
body.scr{overflow:hidden}
</style></head><body>
<header><h1>{{ name }}</h1><span id=health class=small></span><a href="/">Hippocampus</a></header>
{% if voice_controls %}
<div id=voicepower>
  <button type=button id=voicestart>Start Albert Voice</button>
  <button type=button id=voicestop>Stop Albert Voice</button>
  <span id=voicepowermsg class=small></span>
</div>
{% endif %}
<div id=install hidden><button type=button id=installbtn hidden>Install {{ name }}</button><span id=installhint></span></div>
<main>
 <div class=talk>
  <button id=btn>Tap to talk</button>
  <button type=button id=micbtn>Mic on</button>
  <div id=status>Tap to start. I stay on until you tap again, say goodbye, or go quiet for 2 minutes.</div>
 </div>
 <div id=np class=card><div id=ytbox><div id=yt></div></div><div class=npinfo><div class=k>Now playing</div><div id=nptitle>—</div><div id=npsub class=small></div>
  <div class=nprow><button type=button id=npback title="Back: replay this song, or (in a playlist or album, in the first 3 seconds) the one before">&#x23EE; Back</button><button type=button id=nppp>&#x23F8; Pause</button><button type=button id=npstop>&#x23F9; Stop</button><button type=button id=npnext>&#x23ED; Next</button><button type=button id=npdark title="Black screen to save battery; the music keeps playing. Tap the screen to come back.">&#x1F319; Dark</button>
  <input type=range id=npvol min=0 max=100 value=70 title="Volume"><button type=button id=nptap hidden>Tap to play</button><label id=npbgl title="On: the music keeps playing while another Albert screen is open, and when you switch to another app or lock the phone (plain audio instead of the YouTube video, with lock-screen controls). Off: the song pauses while another screen is open and plays on when you come back."><input type=checkbox id=npbg> Background play</label></div></div></div>
 <div class=card><div class=k>You said</div><div class=v id=heard>—</div></div>
 <div class=card><div class=k>{{ name }} <span id=meta></span></div><div class=v id=answer>—</div></div>
 <div class=card id=notecard><div class=k>Edit note <span id=notemsg></span></div>
  <input id=ntitle type=text placeholder="title" autocomplete=off>
  <input id=nalias type=text placeholder="also known as — other titles, separated by ; (optional)" autocomplete=off>
  <input id=ndate type=text placeholder="date — YYYY-MM-DD, optional" autocomplete=off>
  <textarea id=nbody rows=7 placeholder="body"></textarea>
  <div class=nrow><button type=button id=nsave>Save</button><button type=button id=ncancel>Close</button>
   <a id=nopen href="/notes/" target=_blank rel=noopener>Open in Notes &rarr;</a></div>
 </div>
 <form class=type id=typed><textarea id=text rows=2 placeholder="…or type to {{ name }}" autocomplete=off
  onkeydown="if(event.key==='Enter'&&!event.shiftKey){event.preventDefault();this.form.requestSubmit();}"></textarea><div style="display:flex;gap:8px;flex-wrap:wrap"><button id=localbtn title="Search My Data like the Ask screen: query cache, notes, saved conversations, lab reports. Stays on this box.">Local</button><button type=button id=slackgrokbtn title="Skip local: ask Grok through Slack">SlackGrok</button><button type=button id=grokbtn title="Skip local: ask Grok through the API (web search)">Grok</button><button type=button id=playerbtn title="Send straight to the music player: a song (John Denver Annie's Song), an album (The Eagles Greatest Hits Volume 1), or a Playlist name, including an Also Known As">Player</button><button type=button id=savebtn title="Save the last Grok question and answer to the database">Save</button><button type=button id=darkbtn title="Black screen to save battery; the music keeps playing. Tap the screen to come back.">&#x1F319; Dark</button></div></form>
 <details class=small id=rules><summary>Mail rules</summary>
  <p>Named rules for clearing out mail. Preview shows how many match and the first 10; nothing moves until you press Delete (or say &ldquo;yes, delete them&rdquo;). Matches go to Gmail Trash, at most 500 per run. Rules never run on their own. Say &ldquo;Run rule &lt;name&gt;&rdquo; or &ldquo;Run my mail rules&rdquo; (all enabled rules).</p>
  <form id=ruleform onsubmit="return false">
   <input name=name placeholder="Rule name (e.g. Promotions)"> <input name=from_contains placeholder="From contains"> <input name=subject_contains placeholder="Subject contains">
   <input name=older_than_days type=number min=0 placeholder="Older than N days" style="width:150px"> <input name=label placeholder="Label / folder (e.g. inbox, Promotions)">
   <label><input type=checkbox name=unread_only> unread only</label> <label><input type=checkbox name=exclude_self checked> skip mail from me</label> <label><input type=checkbox name=enabled checked> enabled</label>
   <button type=button id=rulesave>Save rule</button> <button type=button id=rulenew>New</button> <span id=rulemsg></span>
  </form><div id=rulelist></div>
 </details>
 <details class=small><summary>Settings</summary>
  <p>Access token (stored on this device only):</p><input id=tok type=password placeholder="X-Albert-Token">
  <p>Session: <code id=sid></code> · <label><input type=checkbox id=session checked> stay on until I tap again (2-min idle timeout)</label>
  · <label><input type=checkbox id=autostop checked> stop on silence</label>
  · <label title="End a request with &quot;do it&quot; and I start at once instead of waiting for silence"><input type=checkbox id=doit checked> &ldquo;do it&rdquo; sends at once</label>
  · <label><input type=checkbox id=speak checked> speak replies</label>
  · <label title="When nothing is found locally, ask &ldquo;Push it? A) Grok or B) Qwen&rdquo; before sending the question to Grok or Qwen. Off: send it to Grok automatically."><input type=checkbox id=pushask checked> ask &ldquo;Push it? A) Grok or B) Qwen&rdquo; before pushing</label></p>
 </details>
 <details class=small id=train><summary>Train my voice</summary>
  <p>Teach {{ name }} your voice so he answers you and skips everyone else. In a noisy room he keeps the parts that are you and leaves other people out of what he hears. Read each phrase in your normal voice, where you usually talk to him.</p>
  <p id=spkinfo>…</p>
  <div class=phrase id=phrase>—</div>
  <div><button type=button id=trainrec>Record this phrase</button><button type=button id=trainskip>Next phrase</button></div>
  <p id=trainmsg></p>
  <p><button type=button id=retrain>Re-train (start over)</button><button type=button id=spkclear>Clear voiceprint</button></p>
  <p><label><input type=checkbox id=spkon> Only answer my voice</label>
   · <label><input type=checkbox id=spknoise> Ignore clips with no speech</label></p>
  <p>Match threshold <input type=number id=spkthr min=0.3 max=0.99 step=0.01> <button type=button id=spkthrset>Set</button><button type=button id=spkauto>Auto</button>
   <br><span id=spkscore></span></p>
 </details>
</main>
<script>
if(window.__albertFramed)throw new Error('Albert inside the screen frame');
const $=s=>document.querySelector(s);
const btn=$('#btn'),status=$('#status'),heard=$('#heard'),answer=$('#answer'),meta=$('#meta');
const sid=localStorage.sid||(localStorage.sid='web-'+Math.random().toString(36).slice(2,8));$('#sid').textContent=sid;
$('#tok').value=localStorage.albertToken||'';$('#tok').onchange=e=>{localStorage.albertToken=e.target.value.trim();say('');health();preload()};
const hdr=()=>({'X-Albert-Token':localStorage.albertToken||''});
let ctx,stream,proc,src,chunks=[],recording=false,silentSince=0,spokeYet=false,player=new Audio();
const GREETING={{ greeting|tojson }},PRELOAD_LINES={{ preload|tojson }},IDLE_MS={{ idle_ms }},SILENCE_MS={{ silence_ms }},PUSH_MS={{ push_ms }};
/* Gap scheduled between spoken clips. Kokoro's own silent head/tail are trimmed
   on the server; this is the only pause the page adds between sentences. */
const SPEECH_GAP_S={{ '%.3f'|format(speech_gap_s) }};
/* Dictating a note: the pause that ends a field is short, so end-of-speech is
   shorter too (the server says so with note_mode on every reply). */
let noteMode=false,noteSilence={{ note_silence_ms }},NOTE_WINDOW_MS=20000;
const endSilence=()=>noteMode?noteSilence:SILENCE_MS;
/* How long to wait for the first word before giving up on this capture. Longer
   mid-note: thinking of the next line is not the end of the note. */
const waitWindow=()=>pushWait?PUSH_MS:(live?IDLE_MS:(noteMode?NOTE_WINDOW_MS:8000));
/* "Push it, sir?": nothing found locally. pushWait = listening for yes/no; silence for PUSH_MS counts as no. */
let pushWait=false;
$('#pushask').checked=localStorage.albertPushAsk!=='0';$('#pushask').onchange=e=>{localStorage.albertPushAsk=e.target.checked?'1':'0'};
const SLACK_CLIENT_MS={{ slack_wait_ms }};   // longer than SLACK_WAIT_S so this fetch outlasts the thread wait
/* AGC off: the browser must not turn the room and other people up to your level.
   voiceIsolation (Chrome) keeps the near voice. Retries if a browser rejects one of those. */
async function openMic(){
 const tries=[
  {channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:false,voiceIsolation:true},
  {channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:false},
  {channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true}];
 let err;
 for(const audio of tries){
  try{return await navigator.mediaDevices.getUserMedia({audio})}
  catch(e){err=e;if(e.name!=='OverconstrainedError'&&e.name!=='ConstraintNotSatisfiedError')throw e}}
 throw err}
/* TV and other people used to count as talking, so a turn stayed open for a
   minute or more. The floor creeps up to any sound that keeps going and drops
   at once in a quiet moment. Once you have spoken, only sound near your own
   level counts, so a farther voice cannot hold the turn open. */
function makeGate(){
 let floor=0.008,peak=0,lvl=0;
 /* 2026-11-22: the bar is 30% of a SMOOTHED level, not 40% of the loudest
    single chunk. One spike (the tail of Albert's own voice, a knock, a loud
    first word) used to set the bar so high that the rest of the question
    read as silence and the turn ended after two or three words. */
 const g=function(rms){
  if(rms<floor)floor=floor*0.5+rms*0.5;else floor+=(rms-floor)*0.01;
  if(floor<0.004)floor=0.004;
  const on=rms>Math.max(0.015,floor*2.5,peak*0.3);
  if(on){lvl=lvl*0.6+rms*0.4;peak=Math.max(peak,lvl)}else lvl=0;
  peak*=0.998;
  return on};
 g.reset=()=>{peak=0;lvl=0};
 g.state=()=>({floor,peak});
 return g}
const hear=makeGate(),trainHear=makeGate();
const MAX_TURN_MS=30000,PRE_ROLL_S=1.5;   /* one question, not the room for a minute; idle audio is not uploaded */
/* A TV as loud as a third of your voice keeps the level gate open. Every few
   seconds of sound the last seconds go to /api/voice/peek; twice in a row with
   none of your voice in them means you have finished. */
const TAIL_CHECK_MS=3000;
let capId=0,lastPeek=0,awayCount=0;
/* End of a turn (2026-11-22). Later turns used to end early:
   - the mic opened the instant Albert stopped talking, so the tail of his own
     voice counted as "you spoke" and set the level bar; the user's real words
     then read as silence and the turn ended after SILENCE_MS;
   - a start() racing another start() opened a second microphone whose
     processor kept running after it lost its globals, and its stale clock
     called stop() on later turns.
   Now: wait POST_TTS_MS after any speech, ignore the first DEAF_MS of a
   capture, need ONSET_CHUNKS loud chunks in a row before "spoke", one start
   at a time, and a processor that is not the current capture tears itself down. */
/* 2026-11-22 (the user): after each answer the mic stays fully OFF for 2 s, then
   listening resumes with the normal voice check (pass mark unchanged). */
const POST_TTS_MS=2000,DEAF_MS=300,ONSET_CHUNKS=2,AWAY_PEEKS=3;
let starting=false,lastTalkEnd=0,stopWhy='',capT0=0,orphans=0;
let live=false,aborted=false,slackBusy=false,micOff=false;       // slackBusy: mic stays shut until that turn finishes
/* Music player is up: continuous session listening is suspended. musicHeldLive
   is restored when the player stops. talkPaused: this tap already paused playback. */
let musicHold=false,musicHeldLive=false,pendingSessionRestore=false,talkPaused=false,musicPauseInflight=null,listenGen=0;
/* talkResume: Tap to talk paused a playing song, so it plays again once Albert has answered (and spoken),
   unless the request was itself a player command (play / next / pause / stop / resume). A song paused
   with the Pause button stays paused. */
let talkResume=false;
/* speaking: Albert's voice is playing (a tap stops it). hushed: tapped quiet, so the rest of this turn is shown, not spoken. */
let speaking=0,hushed=false;
/* "..., do it": at each short pause the last few seconds go to /api/voice/peek (a small fast
   Whisper); if it heard "do it" as the last words, stop listening now instead of after SILENCE_MS. */
const PEEK_MS=450,PEEK_TAIL_S=4;
let peekSeq=0,peekArmed=false,peekBusy=false;
const inSession=()=>$('#session').checked;
function say(t){status.textContent=t}
async function health(){
 if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){say('No microphone on http:// — open the https:// address (Tailscale) or use the typed box below.')}
 try{const r=await fetch('/api/voice/health',{headers:hdr()});if(r.status===401){$('#health').textContent='token needed';$('details').open=true;
  say('Paste the access token below (on this computer:  cat ~/voice/albert_token).');return}
 const h=await r.json();$('#health').textContent=(h.stt?'STT ':'no STT ')+(h.tts?'TTS ':'no TTS ')+(h.ollama?'Qwen':'no Qwen')}catch(e){$('#health').textContent='offline'}}
health();
if($('#voicestart')){
 async function voicePower(action){
  const msg=$('#voicepowermsg');
  msg.textContent=action==='start'?'Starting voice…':'Stopping voice…';
  try{
   const r=await fetch('/api/voice/'+action,{method:'POST',headers:hdr()});
   const d=await r.json().catch(()=>({}));
   if(r.status===401){msg.textContent='token needed';return}
   msg.textContent=d.message|| (r.ok?'Done.':'Voice control failed.');
  }catch(e){msg.textContent='Voice control failed.'}
  health();
 }
 $('#voicestart').onclick=()=>voicePower('start');
 $('#voicestop').onclick=()=>voicePower('stop');
 async function voiceWatch(){
  const msg=$('#voicepowermsg');
  try{
   const r=await fetch('/api/voice/power',{headers:hdr()});
   if(r.status===401){return}
   const d=await r.json().catch(()=>({}));
   if((d.state==='failed'||d.state==='starting'||d.state==='running'||d.state==='stopped') && d.message){
    msg.textContent=d.message;
   }
  }catch(e){}
 }
 voiceWatch();
 setInterval(voiceWatch, 3000);
}

/* Installing as an app: Chrome fires beforeinstallprompt when it can install the
   page; in-app viewers and other browsers never do, so name the menu item instead. */
let installEvt=null;
addEventListener('beforeinstallprompt',e=>{e.preventDefault();installEvt=e;$('#installbtn').hidden=false;$('#installhint').textContent='';$('#install').hidden=false});
addEventListener('appinstalled',()=>{$('#install').hidden=true});
$('#installbtn').onclick=async()=>{const e=installEvt;if(!e)return;installEvt=null;e.prompt();await e.userChoice;$('#install').hidden=true};
{const ua=navigator.userAgent,ios=/iPhone|iPad/.test(ua)||(/Macintosh/.test(ua)&&navigator.maxTouchPoints>1),
  app=matchMedia('(display-mode: standalone)').matches||matchMedia('(display-mode: fullscreen)').matches||navigator.standalone===true;
 if(!app&&(ios||/Android/.test(ua)))setTimeout(()=>{if(installEvt)return;
  $('#installhint').textContent=ios?'To install: tap Share, then Add to Home Screen.'
   :/SamsungBrowser/.test(ua)?'To install: tap the \u2261 menu, then Add page to \u2192 Home screen.'
   :'To install: tap \u22EE at the top right, then Install app or Add to Home screen. Not there? Tap \u22EE \u2192 Open in Chrome first.';
  $('#install').hidden=false},4000)}
function wavFrom(f32,rate){const n=f32.length,buf=new ArrayBuffer(44+n*2),v=new DataView(buf);
 const w=(o,s)=>{for(let i=0;i<s.length;i++)v.setUint8(o+i,s.charCodeAt(i))};
 w(0,'RIFF');v.setUint32(4,36+n*2,true);w(8,'WAVE');w(12,'fmt ');v.setUint32(16,16,true);v.setUint16(20,1,true);v.setUint16(22,1,true);
 v.setUint32(24,rate,true);v.setUint32(28,rate*2,true);v.setUint16(32,2,true);v.setUint16(34,16,true);w(36,'data');v.setUint32(40,n*2,true);
 for(let i=0;i<n;i++){let s=Math.max(-1,Math.min(1,f32[i]));v.setInt16(44+i*2,s<0?s*32768:s*32767,true)}return new Blob([buf],{type:'audio/wav'})}
async function start(){if(starting)return;starting=true;try{return await startMic()}finally{starting=false}}
async function startMic(){if(recording||slackBusy||micOff||speaking>0)return;
 const gap=POST_TTS_MS-(performance.now()-lastTalkEnd);
 if(gap>0){say('One moment\u2026');await new Promise(r=>setTimeout(r,gap));if(recording||slackBusy||micOff||speaking>0)return}   /* the room still rings with Albert's voice */
 if(typeof MUS!=='undefined'&&MUS&&MUS.status==='playing'&&!talkPaused)return;   /* no mic over the music; Tap to talk pauses first */
 const wasLive=live;
 if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){const m='Microphone needs HTTPS. Open the https:// address, or type below.';say(m);if(live)endSession(m);return}
 let newStream;try{const m0=performance.now();newStream=await openMic();const micMs=performance.now()-m0;if(micMs>1500)clog('slow_mic',{mic_ms:micMs})}
 catch(e){const m=/denied|permission/i.test(e.message||e.name)?'Microphone permission denied — allow it for this site in the browser settings.':'Microphone blocked: '+(e.message||e.name);
  say(m);if(live)endSession(m);return}
 if((wasLive&&!live)||recording||slackBusy||micOff||speaking>0){newStream.getTracks().forEach(t=>t.stop());return}
 stream=newStream;   /* session ended / something else took over while the mic was opening */
 ctx=new (window.AudioContext||window.webkitAudioContext)();src=ctx.createMediaStreamSource(stream);
 proc=ctx.createScriptProcessor(4096,1,1);chunks=[];recording=true;spokeYet=false;silentSince=performance.now();peekSeq++;peekArmed=false;
 hear.reset();capId++;awayCount=0;stopWhy='';capT0=performance.now();let spokeAt=0,run=0;const preChunks=Math.ceil(PRE_ROLL_S*ctx.sampleRate/4096);
 const myCap=capId,myCtx=ctx,mySrc=src,myProc=proc,myStream=stream;
 proc.onaudioprocess=e=>{
  if(myCap!==capId||!recording){   /* an old capture still ticking: tear it down, never let it end this one */
   myProc.onaudioprocess=null;if(myCap!==capId){orphans++;try{myProc.disconnect();mySrc.disconnect();myStream.getTracks().forEach(t=>t.stop());myCtx.close()}catch(_){}}return}
  const d=e.inputBuffer.getChannelData(0);chunks.push(new Float32Array(d));
  if(!spokeYet&&chunks.length>preChunks)chunks.shift();
  let rms=0;for(let i=0;i<d.length;i++)rms+=d[i]*d[i];rms=Math.sqrt(rms/d.length);const now=performance.now();
  if(now-capT0<DEAF_MS){silentSince=now;return}   /* the first moments after the mic opens are the room, not you */
  if(hear(rms)){run++;
   if(spokeYet||run>=ONSET_CHUNKS){if(now-silentSince>PEEK_MS)peekSeq++;   /* talking again: an answer to an earlier peek is stale */
    if(!spokeYet)spokeAt=now;spokeYet=true;silentSince=now;peekArmed=true}}
  else run=0;
  if(peekArmed&&!peekBusy&&$('#doit').checked&&now-silentSince>PEEK_MS){peekArmed=false;peek()}
  else if(live&&spokeYet&&!noteMode&&!peekBusy&&now-spokeAt>TAIL_CHECK_MS&&now-lastPeek>TAIL_CHECK_MS)peek();
  if(($('#autostop').checked||live)&&spokeYet&&now-silentSince>endSilence())stopBy('silence');
  else if(spokeYet&&!noteMode&&now-spokeAt>MAX_TURN_MS)stopBy('max');
  if(now-silentSince>waitWindow()&&!spokeYet)stopBy('nothing')};
 src.connect(proc);proc.connect(ctx.destination);btn.classList.add('rec');
 btn.textContent=live?'Listening… tap to end':'Listening…';
 say(noteMode?'Dictating a note — say “end note” when you’re done.':(live?'Go ahead.':'Speak now. Tap again to stop.'))}
function to16k(x,rate){if(rate===16000)return x;const k=rate/16000,n=Math.floor(x.length/k),y=new Float32Array(n);
 for(let i=0;i<n;i++){const a=Math.floor(i*k),b=Math.min(x.length,Math.floor((i+1)*k));let s=0;for(let j=a;j<b;j++)s+=x[j];y[i]=b>a?s/(b-a):0}return y}
async function peek(){if(!recording||!ctx)return;const seq=++peekSeq,cap=capId;peekBusy=true;lastPeek=performance.now();
 try{const rate=ctx.sampleRate,want=Math.floor(rate*PEEK_TAIL_S),parts=[];let n=0;
  for(let i=chunks.length-1;i>=0&&n<want;i--){parts.unshift(chunks[i]);n+=chunks[i].length}
  const all=new Float32Array(n);let o=0;parts.forEach(c=>{all.set(c,o);o+=c.length});
  const fd=new FormData();fd.append('audio',wavFrom(to16k(all,rate),16000),'tail.wav');
  const r=await fetch('/api/voice/peek',{method:'POST',headers:hdr(),body:fd,signal:abortAfter(8000)});if(!r.ok)return;const j=await r.json();
  if(j.do_it&&recording&&seq===peekSeq){say('\u201cDo it\u201d \u2014 on it.');stopBy('do_it')}
  else if(recording&&cap===capId&&!noteMode&&live){
   if(j.ignored==='not_you'||j.ignored==='no_speech'){if(++awayCount>=AWAY_PEEKS)stopBy('away')}else if(!j.error)awayCount=0}
 }catch(e){}finally{peekBusy=false}}
function closeMic(){if(!recording)return null;recording=false;proc.disconnect();src.disconnect();stream.getTracks().forEach(t=>t.stop());
 const rate=ctx.sampleRate;ctx.close();let n=0;chunks.forEach(c=>n+=c.length);const all=new Float32Array(n);let o=0;chunks.forEach(c=>{all.set(c,o);o+=c.length});
 btn.classList.remove('rec');return {all,rate,n}}
function stopBy(why){stopWhy=why;return stop()}
async function stop(){listenGen++;const why=stopWhy||'tap';stopWhy='';const quiet=performance.now()-silentSince;const r=closeMic();if(!r)return;const {all,rate,n}=r;
 if(spokeYet)clog('capture',{why,ms:performance.now()-capT0,voice_ms:n/rate*1000,quiet_ms:quiet,silence_ms:endSilence(),orphans});
 if(pushWait&&(!spokeYet||n<rate*0.3)){pushTimeout();return}   /* no answer to "Push?" = no */
 if(!spokeYet||n<rate*0.3){
  if(live){if(!spokeYet){endSession('No question for '+Math.round(IDLE_MS/60000)+' minutes — session ended.')}else{start()}return}
  btn.textContent='Tap to talk';
  if(noteMode){noteMode=false;say('Closing the note…');await flushNote();return}   /* the pause that ends a note */
  say('I didn\'t hear anything.');resumeAfterTalk();return}   /* said nothing: a tap-paused song plays on */
 await send(wavFrom(all,rate),null)}
async function beginSession(){if(live)return;live=true;aborted=false;btn.classList.add('live');btn.textContent='Starting…';say('Session on — tap to end.');
 const t0=performance.now();
 if($('#speak').checked){   /* the greeting is a nicety: if its audio is not here in a few seconds, listen without it */
  let url=null;try{url=await within(audioFor(GREETING),GREETING_WAIT_MS)}catch(e){}
  if(url&&live){btn.textContent='Speaking…';await playUrl(url);if(!KEEP.has(url))URL.revokeObjectURL(url)}
  else answer.textContent=GREETING;
  clog(url?'greeting':'greeting_skipped',{ms:performance.now()-t0})}
 if(live&&!micOff)start()}
function pushTimeout(){pushWait=false;send(null,'no','(no reply \u2014 taken as no)')}
function pushReply(t){if(!pushWait||slackBusy)return;pushWait=false;send(null,t)}
function endSession(msg){const wasNote=noteMode;musicHeldLive=false;pendingSessionRestore=false;live=false;slackBusy=false;aborted=true;pushWait=false;noteMode=false;closeMic();stopSpeech();
 if(wasNote)flushNote();   /* a draft was open: save it server-side rather than strand it */
 btn.classList.remove('live','rec','busy');btn.disabled=false;btn.textContent='Tap to talk';paintMic();say(msg||(micOff?'Mic off.':'Session ended.'))}
async function flushNote(){/* the server holds the draft: "end note" saves it there */
 const fd=new FormData();fd.append('session_id',sid);fd.append('text','end note');fd.append('want_audio','0');
 try{const r=await fetch('/api/voice/audio_turn',{method:'POST',headers:hdr(),body:fd});const j=await consumeTurn(r);
  if(j){answer.textContent=j.display_text||(j.speech||[]).join(' ');renderNotes(j);say('')}}catch(e){}}
/* Opus is a tenth the size of WAV: over the Tailscale relay a WAV sentence took a minute or more. */
const OPUS=(()=>{try{return !!new Audio().canPlayType('audio/ogg; codecs=opus')}catch(e){return false}})();
/* A request caught in a Wi-Fi/mobile switch can hang for minutes: give up and ask again. */
const TTS_FETCH_MS=15000,GREETING_WAIT_MS=4000;
function abortAfter(ms){try{if(AbortSignal.timeout)return AbortSignal.timeout(ms)}catch(e){}return undefined}
function within(p,ms){return Promise.race([p,new Promise((_,no)=>setTimeout(()=>no(new Error('timeout')),ms))])}
async function ttsBlob(s){const r=await fetch('/api/voice/tts',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},
  body:JSON.stringify({text:s,fmt:OPUS?'opus':'wav'}),signal:abortAfter(TTS_FETCH_MS)});
 if(!r.ok)throw new Error('tts '+r.status);return URL.createObjectURL(await r.blob())}
const PRELOADED={},KEEP=new Set();   /* fixed lines fetched at page load, so the greeting plays the moment you tap */
function preload(){for(const s of PRELOAD_LINES){if(PRELOADED[s])continue;
 PRELOADED[s]=ttsBlob(s).then(u=>{KEEP.add(u);return u},e=>{delete PRELOADED[s];throw e});PRELOADED[s].catch(()=>{})}}
preload();
function clog(what,o){fetch('/api/voice/clientlog',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({what,...o})}).catch(()=>{})}
function audioFor(s){return PRELOADED[s]||ttsBlob(s)}
function playUrl(u){return new Promise(r0=>{const res=()=>{lastTalkEnd=performance.now();r0()};player._res=res;player.src=u;player.onended=res;player.onerror=res;player.play().catch(res)})}
/* Web Audio schedules the next sentence onto the clock, so playback does not
   wait out the gap of tearing down one <audio> element and starting the next.
   talkEnd is when the words finish; the following clip starts SPEECH_GAP_S later. */
let talkCtx=null,talkNodes=[],talkDone=null,talkTimer=null,talkEnd=0;
async function ensureTalkCtx(){const AC=window.AudioContext||window.webkitAudioContext;if(!AC)return null;
 if(!talkCtx||talkCtx.state==='closed')talkCtx=new AC();
 if(talkCtx.state==='suspended'){try{await talkCtx.resume()}catch(e){}}
 return talkCtx.state==='running'?talkCtx:null}
function stopTalkAudio(){talkNodes.forEach(n=>{try{n.stop(0)}catch(e){}});talkNodes=[];
 if(talkTimer){clearTimeout(talkTimer);talkTimer=null}
 if(talkDone){const f=talkDone;talkDone=null;f()}}
function waitTalk(){return new Promise(res=>{
 if(!talkCtx){res();return}
 const left=Math.max(0,(talkEnd-talkCtx.currentTime)*1000+30);
 talkDone=()=>{if(talkTimer){clearTimeout(talkTimer);talkTimer=null}talkDone=null;res()};
 talkTimer=setTimeout(talkDone,left)})}
async function decodeClip(ctx,url){const r=await fetch(url);if(!r.ok)throw new Error('audio');
 const raw=await r.arrayBuffer();return await ctx.decodeAudioData(raw.slice(0))}
async function speak(sentences){speaking++;duck(true);try{return await speakInner(sentences)}finally{speaking=Math.max(0,speaking-1);lastTalkEnd=performance.now();duck(false)}}   /* music ducks while Albert talks */
function stopTalking(){if(slackBusy)hushed=true;stopSpeech();
 btn.classList.remove('busy','rec');btn.disabled=false;btn.textContent='Tap to talk';say('Stopped.')}
async function speakInner(sentences){/* synthesize n+1 while n plays; schedule it to start as the previous ends */
 aborted=false;talkNodes=[];let t=performance.now(),next=audioFor(sentences[0]);
 let ctx=null,cursor=0,web=true;
 try{for(let i=0;i<sentences.length;i++){if(aborted)return;let url;try{url=await next}catch(e){say('(no TTS audio — is the TTS service up?)');return}
  const fetchMs=performance.now()-t;
  if(i+1<sentences.length){t=performance.now();next=audioFor(sentences[i+1])}
  if(aborted){if(!KEEP.has(url))URL.revokeObjectURL(url);return}
  let played=false;
  if(web){try{
    if(!ctx){ctx=await ensureTalkCtx();if(!ctx)throw new Error('ctx');cursor=ctx.currentTime;talkEnd=cursor}
    const buf=await decodeClip(ctx,url);
    if(aborted){if(!KEEP.has(url))URL.revokeObjectURL(url);return}
    const src=ctx.createBufferSource();src.buffer=buf;src.connect(ctx.destination);
    const when=Math.max(ctx.currentTime+0.015,cursor);
    src.start(when);talkNodes.push(src);
    talkEnd=when+buf.duration;cursor=talkEnd+SPEECH_GAP_S;
    const playMs=buf.duration*1000;
    if(fetchMs>1500||playMs>15000)clog('slow_speech',{fetch_ms:Math.round(fetchMs),play_ms:Math.round(playMs)});
    played=true;
   }catch(e){web=false}}
  if(!played){await waitTalk();if(aborted){if(!KEEP.has(url))URL.revokeObjectURL(url);return}
   const p0=performance.now();await playUrl(url);const playMs=performance.now()-p0;
   if(fetchMs>1500||playMs>15000)clog('slow_speech',{fetch_ms:Math.round(fetchMs),play_ms:Math.round(playMs)})}
  if(!KEEP.has(url))URL.revokeObjectURL(url)}}
 finally{if(!aborted&&web)await waitTalk()}}
function turnSignal(){
 try{if(typeof AbortSignal!=='undefined'&&AbortSignal.timeout) return AbortSignal.timeout(SLACK_CLIENT_MS)}catch(e){}
 return undefined}
/* Cancel while thinking (2026-11-22). turnGen numbers each request; a reply,
   partial or error whose number is not current is dropped, so a late answer
   never shows or speaks. THINK_MS: no word from the server for this long ->
   cancelled automatically (a Grok Slack wait, once its holding line arrives,
   runs on its own longer clock). Raised from 60 s to 180 s on 2026-12-19: a
   local Qwen answer took up to about 112 s. STILL_MS: after this long still
   waiting, the answer area says "Still Thinking... Please Wait" (not spoken);
   it is replaced when the answer, an error or a cancel arrives. */
const THINK_MS=window.ALBERT_THINK_MS||180000;
const STILL_MS=window.ALBERT_STILL_MS||30000;
let turnGen=0,inflight=false,turnAbort=null,thinkTimer=null,stillTimer=null,stillShown=false;
function clearThink(){clearTimeout(thinkTimer);clearTimeout(stillTimer);stillShown=false}
function armThink(gen){clearTimeout(thinkTimer);clearTimeout(stillTimer);stillTimer=setTimeout(()=>{if(gen===turnGen&&inflight){stillShown=true;answer.classList.remove('rich');answer.textContent='Still Thinking... Please Wait'}},STILL_MS);thinkTimer=setTimeout(()=>{if(gen===turnGen&&inflight)cancelTurn('Took too long \u2014 cancelled.','timeout')},THINK_MS)}
function turnSignals(){turnAbort=new AbortController();const t=turnSignal();
 if(t&&typeof AbortSignal!=='undefined'&&AbortSignal.any)return AbortSignal.any([turnAbort.signal,t]);
 return turnAbort.signal}
function cancelTurn(msg,why){if(!inflight)return;turnGen++;inflight=false;clearThink();
 try{turnAbort&&turnAbort.abort()}catch(e){}
 stopSpeech();slackBusy=false;pushWait=false;hushed=false;
 fetch('/api/voice/cancel',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid,why:why||'tap'})}).catch(()=>{});
 clog('cancel',{why:why||'tap'});
 answer.classList.remove('rich');answer.textContent=msg;btn.classList.remove('busy','rec');btn.disabled=false;
 resumeAfterTalk();   /* a song Tap to talk paused plays on; the player itself is left alone */
 if(live)endSession(msg);else{btn.textContent='Tap to talk';say(msg)}}
async function onHold(obj,gen){                   /* holding line, then the request stays open */
 if(gen!==undefined&&gen!==turnGen)return;clearThink();   /* the Slack wait has its own clock */
 slackBusy=true;if(recording)closeMic();
 answer.textContent=obj.display_text||(obj.speech||[]).join(' ');
 btn.textContent='Waiting for Grok\u2026 (tap to cancel)';
 say('Asking Grok, one moment.');
 if($('#speak').checked&&obj.speech&&obj.speech.length&&applyMute(obj)&&!hushed){
  btn.textContent=live?'Speaking… tap to end':'Speaking… tap to stop';await speak(obj.speech);
  if(!aborted&&(gen===undefined||gen===turnGen)){btn.textContent='Waiting for Grok\u2026 (tap to cancel)';say('Waiting for Grok.')}}}
async function consumeTurn(r,gen){
 const ct=r.headers.get('content-type')||'';
 if(!ct.includes('ndjson')||!r.body||!r.body.getReader) return await r.json();
 const reader=r.body.getReader();const dec=new TextDecoder();let buf='',last=null;
 while(true){const {done,value}=await reader.read();if(done)break;
  buf+=dec.decode(value,{stream:true});let nl;
  while((nl=buf.indexOf('\n'))>=0){const line=buf.slice(0,nl).trim();buf=buf.slice(nl+1);
   if(!line)continue;const obj=JSON.parse(line);if(obj.partial) await onPartial(obj,gen);else last=obj}}
 if(buf.trim()){const obj=JSON.parse(buf.trim());if(obj.partial) await onPartial(obj,gen);else last=obj}
 return last}
async function onPartial(obj,gen){                /* the spoken question's words arrive before the answer */
 if(gen!==undefined&&gen!==turnGen)return;
 if(obj.kind==='transcript'){if(obj.transcript){heard.textContent=obj.transcript;say('Asking…')}armThink(gen);return}
 if(obj.kind==='warmup'){answer.classList.remove('rich');answer.textContent=obj.display_text||'the system has to warm up, please wait...';return}   /* cold model loading; not spoken */
 await onHold(obj,gen)}
async function send(blob,text,shown){if(recording)closeMic();const wasPush=pushWait;aborted=false;hushed=false;slackBusy=true;pushWait=false;answer.classList.remove('rich');   /* mic stays shut until this turn is spoken */
 const ls=labsScreen(),labsWas=labsOn;labsOn=false;   /* the lab ids on screen go with the turn; the answer replaces them */
 const gen=++turnGen;inflight=true;armThink(gen);
 btn.classList.add('busy');btn.disabled=false;btn.textContent='Thinking\u2026 (tap to cancel)';
 say(text?'Asking…':'Transcribing…');
 const prevHeard=heard.textContent,prevAnswer=answer.textContent;   /* put back if it was only a cough */
 heard.textContent=shown||text||'Transcribing…';answer.textContent='Thinking…';meta.innerHTML='';
 const fd=new FormData();fd.append('session_id',sid);fd.append('want_audio','0');   // audio fetched per sentence below
 fd.append('push_ask',$('#pushask').checked?'1':'0');
 for(const k in ls)fd.append(k,ls[k]);
 if(talkPaused)fd.append('music_hold','paused');   /* server pauses before the lyrics gate */
 if(musicPauseInflight){const p=musicPauseInflight;musicPauseInflight=null;try{await p}catch(e){}}
 if(blob)fd.append('audio',blob,'a.wav');if(text)fd.append('text',text);
 let j;try{const r=await fetch('/api/voice/audio_turn',{method:'POST',headers:hdr(),body:fd,signal:turnSignals()});
  if(gen!==turnGen)return;
  if(r.status===401){slackBusy=false;answer.textContent='Token needed — open Settings.';say('Token needed — open Settings.');if(live)endSession('Token needed — open Settings.');return}
  j=await consumeTurn(r,gen);if(gen!==turnGen)return;inflight=false;clearThink();if(!j){slackBusy=false;answer.textContent='No reply.';say('No reply.');resumeAfterTalk();afterTurn();return}
  if(j.error&&!j.speech){slackBusy=false;answer.textContent='Error: '+j.error;say(j.error);resumeAfterTalk();afterTurn();return}
  if(live&&blob&&!j.transcript){slackBusy=false;pushWait=wasPush;answer.textContent=prevAnswer;if(notesListOn&&lastNotesPage)renderNotesPage(lastNotesPage[0],lastNotesPage[1]);if(emailOn&&lastEmail)renderEmail(lastEmail);if(newsOn&&lastNews)renderNews(lastNews);if(labsWas&&lastLabs)renderLabs(lastLabs);
   heard.textContent=j.ignored==='not_you'?'(that didn\u2019t sound like you \u2014 say it again)':prevHeard;
   say(j.ignored==='not_you'?'(ignored a voice that wasn\'t yours'+(j.speaker&&j.speaker.score!=null?' · '+j.speaker.score.toFixed(2):'')+')':j.ignored==='music'?'(music playing \u2014 start with \u201cAlbert\u201d)':j.ignored?'(ignored noise)':'');
   if(typeof MUS!=='undefined'&&MUS&&MUS.status==='playing'){parkTapToTalk();return}
   start();return}   /* a cough, a door, someone else: nothing to answer, keep listening */   /* a cough, a door: nothing to answer, keep listening */
  heard.textContent=shown||j.transcript||text||'—';if(j.pushed_question)heard.textContent+=' \u2192 '+j.pushed_question;
  answer.textContent=j.display_text||(j.speech||[]).join(' ');
  if(!j.ignored){noteMode=!!j.note_mode;if(j.note_silence_ms)noteSilence=j.note_silence_ms}   /* a cough answered nothing: the draft is still open */
  renderNotes(j);if(j.notes_page)renderNotesPage(j.notes_page,j.display_text);if(j.lab_page||j.lab_view||j.lab_open)renderLabs(j);if(j.email_page||j.email_msg||String(j.kind||'').startsWith('email'))renderEmail(j);if(j.mail_confirm)renderMailConfirm(j);else if(String(j.kind||'').startsWith('mail_')&&!(emailOn&&j.kind==='mail_trashed')){answer.classList.remove('rich');answer.textContent=j.display_text||''}
  if(j.kind==='push_ask'){pushWait=true;answer.classList.add('rich');
   answer.innerHTML='<div class=lb>'+esc(j.display_text)+'</div><div><button type=button id=pushgrok>A) Grok</button> <button type=button id=pushqwen>B) Qwen</button> <button type=button id=pushno>No</button></div>';
   $('#pushgrok').onclick=()=>pushReply('A');$('#pushqwen').onclick=()=>pushReply('B');$('#pushno').onclick=()=>pushReply('no')}
  if(j.local){renderLocal(j.local);answer.insertAdjacentHTML('afterbegin','<div class=lb style="margin-bottom:8px">'+esc(j.display_text)+'</div>')}
  addFull(j);if(j.news)renderNews(j);if(j.music)applyMusic(j.music);
  const t=j.timings_ms||{};meta.innerHTML='<span class="tag">'+(j.route||'')+'</span><span class="tag '+(j.verified?'ok':'no')+'">'+(j.verified?'verified':'unverified')+'</span>'
   +(j.do_it?'<span class="tag ok" title="ended with \u201cdo it\u201d">do it</span>':'')
   +'<span class="tag">'+(t.total||0)+' ms'+(t.stt?' · stt '+t.stt:'')+'</span>'
   +(j.speaker&&j.speaker.score!=null?'<span class="tag ok" title="voice match (threshold '+j.speaker.threshold+')">voice '+j.speaker.score.toFixed(2)+'</span>':'');say('');
  if(j.ignored&&j.speaker&&j.speaker.score!=null)answer.textContent=j.display_text+' · match '+j.speaker.score.toFixed(2)+' (needs '+j.speaker.threshold+')';
 }catch(e){if(gen!==turnGen)return;inflight=false;clearThink();slackBusy=false;answer.textContent=aborted?'Stopped.':'Error: '+e.message;say('Error: '+e.message);resumeAfterTalk();afterTurn();return}finally{if(gen===turnGen){inflight=false;clearThink();btn.classList.remove('busy');btn.disabled=false;if(!recording)btn.textContent=live?'Tap to end':'Tap to talk'}}
 if(gen!==turnGen)return;
 if($('#speak').checked&&j.speech&&j.speech.length&&applyMute(j)&&!hushed){btn.textContent=live?'Speaking… tap to end':'Speaking… tap to stop';await speak(j.speech)}
 slackBusy=false;
 if(j.lab_open&&j.lab_open.url){openScreen(j.lab_open.url);return}   /* the Lab record editor; its Exit comes back here */
 if(j.navigate&&j.navigate.url&&String(j.navigate.url).charAt(0)==='/'&&String(j.navigate.url).charAt(1)!=='/'){openScreen(j.navigate.url);return}   /* same-page open, e.g. Workout Calendar */
 if(aborted){   /* tapped to stop Albert talking: the request is done, so a tap-paused song plays again */
  if(!recording){resumeAfterTalk();if(musicHold&&typeof MUS!=='undefined'&&MUS&&MUS.status!=='stopped')parkTapToTalk();else if(pendingSessionRestore)resumeSessionListening()}
  return}
 if(j.end_session){musicHeldLive=false;pendingSessionRestore=false;talkResume=false;if(live||musicHold)endSession('Session ended.');return}
 resumeAfterTalk();   /* answered and spoken: a song Tap to talk paused plays on */
 afterTurn()}
function afterTurn(){/* QUEUE-FLOW (disabled 2026-09-25) used to wait here. Player up and playing: Tap to talk, mic shut. Player gone: the session from before it, if any. */
 if(musicHold&&typeof MUS!=='undefined'&&MUS&&MUS.status==='playing'){parkTapToTalk();return}
 if(pendingSessionRestore){resumeSessionListening();return}
 if(live&&!micOff){start();return}                          /* session: straight back to listening, no cue */
 btn.textContent='Tap to talk';followUp()}
function followUp(){/* single-turn mode: 8 s follow-up window without tapping (longer mid-note) */
 if(musicHold&&typeof MUS!=='undefined'&&MUS&&MUS.status==='playing'){parkTapToTalk();return}
 if(!$('#autostop').checked)return;say(noteMode?'Go on…':'Listening for a follow-up…');
 const gen=++listenGen;start();
 setTimeout(()=>{if(gen===listenGen&&recording&&!spokeYet)stop()},waitWindow())}
btn.onclick=()=>{
 ensureTalkCtx();
 if(inflight){cancelTurn('Cancelled.','tap');return}   /* "Thinking… (tap to cancel)" */   /* unlock the speech clock on the tap, including tap-to-stop */
 if(speaking>0&&!live){stopTalking();return}   /* "Speaking… tap to stop" */
 if(musicHold&&typeof MUS!=='undefined'&&MUS&&(MUS.status==='playing'||MUS.status==='paused')){
  if(slackBusy)return;if(recording){stop();return}
  pauseMusicForTalk();start();return}   /* pause the song, then one command — not a continuous session */
 if(inSession()||live){live?endSession('Session ended.'):beginSession()}else{recording?stop():start()}};
function paintMic(){const b=$('#micbtn');b.textContent=micOff?'Mic off':'Mic on';b.classList.toggle('off',micOff)}
$('#micbtn').onclick=()=>{
 if(micOff){micOff=false;paintMic();say('Mic on.');if(live&&!slackBusy)start();return}
 micOff=true;if(recording)closeMic();paintMic();
 btn.classList.remove('rec');if(!slackBusy)btn.textContent=live?'Tap to end':'Tap to talk';say('Mic off.')};
let muted=false;
function applyMute(j){ if(j && typeof j.mute==='boolean') muted=j.mute; return $('#speak').checked && !muted; }
/* QUEUE-FLOW (disabled 2026-09-25): quiet 15s poll and "wait" (mic off until a queued answer).
let inboxBusy=false,holding=false;
async function holdForAnswer(){
 holding=true;closeMic();btn.textContent='Waiting for Grok…';
 say('Mike off.');
 while(live&&holding&&!aborted){
  await new Promise(r=>setTimeout(r,5000));
  if(!live||aborted)break;
  let j;try{const r=await fetch('/api/voice/inbox',{headers:hdr()});if(!r.ok)continue;j=await r.json()}catch(e){continue}
  if(!(j.speech&&j.speech.length))continue;
  const note=j.speech.join(' ');
  let p;try{const r=await fetch('/api/voice/inbox/read',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid})});p=await r.json()}catch(e){break}
  const said=(p.speech&&p.speech.length)?p.speech:(/never answered/i.test(note)?j.speech:[]);
  if(!said.length)continue;
  if(/never answered/i.test(note)&&!(p.speech&&p.speech.length))await fetch('/api/voice/inbox/ack',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({ids:j.ids})});
  answer.textContent=p.display_text||j.display_text||said.join(' ');
  if(applyMute(p)){btn.textContent='Speaking… tap to end';await speak(said)}
  break}
 holding=false;
 if(live&&!aborted)start()}
setInterval(async()=>{
 if(!live||holding||inboxBusy||!recording||spokeYet||btn.disabled)return;inboxBusy=true;
 try{const r=await fetch('/api/voice/inbox',{headers:hdr()});if(!r.ok)return;const j=await r.json();
  if(!(j.speech&&j.speech.length)||!live||!recording||spokeYet)return;
  closeMic();meta.innerHTML='<span class="tag">grokslack</span>';
  let p;try{const rr=await fetch('/api/voice/inbox/read',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid})});p=await rr.json()}catch(e){return}
  const said=(p.speech&&p.speech.length)?p.speech:j.speech;
  answer.textContent=p.display_text||j.display_text||'';
  if(!(p.speech&&p.speech.length))await fetch('/api/voice/inbox/ack',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({ids:j.ids})});
  if(applyMute(p)){btn.textContent='Speaking… tap to end';await speak(said)}
  if(live&&!aborted)start()
 }catch(e){}finally{inboxBusy=false}
},15000);
*/
$('#savebtn').onclick=()=>{if(slackBusy)return;send(null,'Save to database')};
function sendVia(prefix){if(slackBusy)return;const t=$('#text').value.trim();if(!t){say('Type a question first.');return}
 $('#text').value='';send(null,prefix+' '+t)}
$('#slackgrokbtn').onclick=()=>sendVia('Ask SlackGrok');
$('#grokbtn').onclick=()=>sendVia('Ask Grok');
$('#playerbtn').onclick=()=>sendVia('Player:');   /* straight to the music player, no Ask / Local routing */
/* Local (was Send): the Ask screen's My Data lookup, shown here for review. Display only, like Ask. */
let localBusy=false,LOCAL=null;
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const pct=x=>Math.round(Number(x)*100)+'%';
async function local(t){if(localBusy||slackBusy)return;localBusy=true;const ls=labsScreen();labsOn=false;
 heard.textContent=t;answer.classList.remove('rich');answer.textContent='Searching My Data…';
 meta.innerHTML='<span class="tag">local</span><span class="tag">My Data</span>';say('Searching My Data…');
 let j;try{const r=await fetch('/api/voice/local',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({text:t,session_id:sid,...ls})});
  if(r.status===401){say('Token needed — open Settings.');answer.textContent='—';return}
  j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));answer.textContent='—';return}
 }catch(e){say('Error: '+e.message);answer.textContent='—';return}finally{localBusy=false}
 if(j.navigate&&j.navigate.url&&String(j.navigate.url).charAt(0)==='/'&&String(j.navigate.url).charAt(1)!=='/'){answer.textContent=j.display_text||'';say('');aborted=false;if($('#speak').checked)try{await speak(j.speech)}catch(e){}openScreen(j.navigate.url);return}
 if(j.lab_page||j.lab_view||j.lab_open||String(j.kind||'').startsWith('lab_')){answer.textContent=j.display_text||'';renderLabs(j);say('');
  if($('#speak').checked)try{await speak(j.speech)}catch(e){}
  if(j.lab_open&&j.lab_open.url)openScreen(j.lab_open.url);return}
 if(j.mail_confirm||String(j.kind||'').startsWith('mail_')){answer.textContent=j.display_text||'';renderMailConfirm(j);say('');aborted=false;if($('#speak').checked)try{await speak(j.speech)}catch(e){}return}
 if(j.email_page||j.email_msg||String(j.kind||'').startsWith('email')){answer.textContent=j.display_text||'';renderEmail(j);say('');if($('#speak').checked)try{await speak(j.speech)}catch(e){}return}
 if(j.notes_page){renderNotesPage(j.notes_page,j.display_text);say('');if($('#speak').checked)try{await speak(j.speech)}catch(e){}return}
 renderLocal(j);addFull(j);meta.innerHTML+='<span class="tag">'+((j.timings_ms||{}).total||0)+' ms</span>';say(j.error||'')}
/* The whole local answer (every row, full text) on the Ask screen; the voice
   summary stays as it is. "Show full answer" also tries to open it. */
function addFull(j){if(!j)return;
 if(j.kind==='open_card'&&LOCAL){renderLocal(LOCAL);answer.insertAdjacentHTML('afterbegin','<div class=lb style="margin-bottom:8px">'+esc(j.display_text)+'</div>');
  const oc=j.open_card||{},el=answer.querySelector('.cand[data-card="'+oc.kind+'-'+oc.n+'"]');if(el){el.classList.add('picked');el.scrollIntoView({block:'nearest'})}}
 if(j.full_url&&String(j.full_url).startsWith('/ask/full/')&&!answer.querySelector('.fulllink'))
  answer.insertAdjacentHTML('beforeend','<div class="fulllink small" style="margin-top:10px"><a href="'+esc(j.full_url)+'" target=_blank rel=noopener>Everything on one page (Ask) &rarr;</a></div>');
 const u=j.open_url?String(j.open_url):'';if(!u||!u.startsWith('/'))return;
 let w=null;try{w=window.open(u,'_blank')}catch(e){}
 if(!w)answer.insertAdjacentHTML('afterbegin','<div class=lb style="margin-bottom:8px"><a class=openbtn href="'+esc(u)+'" target=_blank rel=noopener>Tap to open &rarr;</a></div>')}
function openLink(u,label){return u?'<div class=row style="margin-top:8px"><a class=openbtn href="'+esc(u)+'" target=_blank rel=noopener>'+label+' &rarr;</a></div>':''}
function renderLocal(j){LOCAL=j;const c=j.candidates||[],n=j.note_hits||[],v=j.conv_hits||[],l=j.lab_hits||[],pu=j.purchasing;let h='';
 if(pu){h+='<div class=lh>Purchasing — '+esc(pu.title)+'</div><div class=lb>'+esc(pu.summary)+'</div>'+(pu.caveat?'<div class=small>'+esc(pu.caveat)+'</div>':'')
  +(pu.rows&&pu.rows.length?tableHtml({cols:pu.cols,rows:pu.rows}):'')+openLink(pu.url&&pu.url!=='/purchasing/'?pu.url:'','Open full table')+'<div class=small><a href="/purchasing/" target=_blank rel=noopener>Open Purchasing →</a></div>'}
 h+=c.length?'<div class=lh>'+c.length+' cache match'+(c.length==1?'':'es')+' — use one</div>':(pu&&!n.length&&!v.length&&!l.length?'':'<div class=lh>Query cache: nothing above '+pct(j.min_sim)+' similarity</div>');
 c.forEach((x,i)=>{const sql=x.entry_type==='sql',spec=x.param_spec||[];
  h+='<div class="cand'+(!sql&&x.sensitive?' sens':'')+'" data-card="query-'+(i+1)+'"><div><b>['+(i+1)+']</b> <b>'+pct(x.sim)+'</b> similar <span class="tag">'+(sql?'LIVE QUERY':'SAVED ANSWER')+'</span> <span class=small>· used '+esc(x.use_count)+'× · from '+esc(x.source_ai||'manual')+'</span></div>'
   +'<div class=lb><b>'+esc(x.question)+'</b></div><div class=small>'+esc(x.summary)+'</div>'
   +(sql?'<pre>'+esc(x.sql_template)+'</pre>':'<div class="lb scroll">'+esc(x.answer_text)+'</div><div class=small>Cached answer from '+esc(x.created_date)+(x.sensitive?' — <b>marked time-sensitive: re-asking is recommended.</b>':'')+'</div>')
   +spec.map((p,k)=>'<label class=small>'+esc(p.name)+' ('+esc(p.type)+' — '+esc(p.meaning)+')<input class=pv data-i="'+i+'" data-k="'+k+'" autocomplete=off></label>').join('')
   +'<div><button type=button class=usebtn data-i="'+i+'">'+(sql?(spec.length?'Run':'Use this query'):(x.sensitive?'Use cached answer anyway':'Use cached answer'))+'</button></div>'
   +openLink(x.url,sql?'Open full result':'Open full answer')+'</div>'});
 if(n.length){h+='<div class=lh>'+n.length+' matching note'+(n.length==1?'':'s')+'</div>';
  n.forEach((x,i)=>{h+='<div class=cand data-card="note-'+(i+1)+'"><div><b>['+(i+1)+']</b> <b>'+pct(x.sim)+'</b> similar <span class="tag">NOTE</span> '+titleHtml(x)+(x.note_date?' <span class=small>· '+esc(x.note_date)+'</span>':'')+(x.updated_at?' <span class=small>· edited '+esc(x.updated_at)+'</span>':'')+'</div>'
   +(x.body?'<div class="lb scroll">'+esc(x.body)+'</div>':'')+openLink(x.url,'Open in Notes')+'</div>'})}
 if(v.length){h+='<div class=lh>'+v.length+' match'+(v.length==1?'':'es')+' in your saved conversations</div>';
  v.forEach((x,i)=>{h+='<div class=cand data-card="conversation-'+(i+1)+'"><div><b>['+(i+1)+']</b> <b>'+pct(x.sim)+'</b> similar <span class="tag">'+esc(String(x.source||'').toUpperCase())+'</span> <span class=small>· '+esc(x.title)+(x.created_at?' · '+esc(x.created_at):'')+'</span></div>'
   +'<div class="lb scroll">'+esc(x.chunk_text)+'</div>'+(x.question?'<div class="small pq">Preceding question: '+esc(x.question)+'</div>':'')+openLink(x.url,'Open full conversation')+'</div>'})}
 if(l.length){h+='<div class=lh>'+l.length+' matching lab report'+(l.length==1?'':'s')+'</div>';
  l.forEach((x,i)=>{const lv=x.lab_values||[];h+='<div class=cand data-card="lab-'+(i+1)+'"><div><b>['+(i+1)+']</b> <b>'+pct(x.sim)+'</b> similar <span class="tag">LAB</span> <span class=small>· '+esc(x.panel_category)+' · '+esc(x.facility)+(x.test_date?' · '+esc(x.test_date):'')+'</span></div>'
   +(x.summary?'<div class=lb>'+esc(x.summary)+'</div>':'')
   +(lv.length?'<div class=small>'+lv.length+' value'+(lv.length==1?'':'s')+': '+lv.map(q=>esc(q.test_name)+'='+esc(q.value_text)+(q.unit?' '+esc(q.unit):'')+(q.flag?' ['+esc(q.flag)+']':'')).join(' · ')+'</div>':'')+openLink(x.url,'Open lab report')+(x.original_url?' '+openLink(x.original_url,'View original'):'')+'</div>'})}
 if(!pu&&!c.length&&!n.length&&!v.length&&!l.length)h+='<div class=small>Nothing in your notes, saved conversations or lab reports matched either.</div>';
 answer.classList.add('rich');answer.innerHTML=h;
 answer.querySelectorAll('.usebtn').forEach(b=>b.onclick=()=>useLocal(Number(b.dataset.i)));bindTitles()}
/* ---- a note on screen: its title opens the editor ---- */
const NOTE_ONLY={note:1,notes_list:1,notes_upcoming:1,note_saved:1,note_updated:1};
function titleHtml(n){return n.note_id?'<span class=nt role=button tabindex=0 data-id="'+n.note_id+'">'+esc(n.title||'(untitled)')+'</span>'
 :'<b>'+esc(n.title||'(untitled)')+'</b>'}
function bindTitles(){answer.querySelectorAll('.nt').forEach(e=>{e.onclick=()=>openNote(e.dataset.id);
 e.onkeydown=ev=>{if(ev.key==='Enter'||ev.key===' '){ev.preventDefault();openNote(e.dataset.id)}}})}
function renderNotes(j){const ns=(j.notes||[]).filter(n=>n.note_id);if(!ns.length)return;
 let h=NOTE_ONLY[j.kind]?'':'<div class=lb style="margin-bottom:8px">'+esc(j.display_text||'')+'</div>';
 ns.forEach(n=>{h+='<div class=cand>'+titleHtml(n)+(n.note_date?' <span class=small>· '+esc(n.note_date)+'</span>':'')
  +(n.body?'<div class="lb scroll">'+esc(n.body)+'</div>':'')+'</div>'});
 h+='<div class=small>Tap a title to edit that note.</div>';
 answer.classList.add('rich');answer.innerHTML=h;bindTitles()}
/* ---- "List notes": ten titles at a time, Next / Previous / Stop ---- */
let notesListOn=false,lastNotesPage=null;
function renderNotesPage(p,line){if(p.closed){notesListOn=false;lastNotesPage=null;answer.classList.remove('rich');answer.textContent='OK';return}
 notesListOn=!!p.total;lastNotesPage=[p,line];let h='<div class=lb style="margin-bottom:8px">'+esc(line||p.display_text||'')+'</div>';
 if(p.total){h+='<ol start="'+(p.offset+1)+'" style="margin:0 0 8px;padding-left:28px">'
  +p.notes.map(n=>'<li>'+titleHtml(n)+(n.note_date?' <span class=small>· '+esc(n.note_date)+'</span>':'')+'</li>').join('')+'</ol>'
  +'<div class=small style="margin-bottom:6px">'+esc(p.order)+' · tap a title to edit</div>'}
 h+='<div>'+(p.has_prev?'<button type=button id=nlprev>Previous 10</button> ':'')
  +(p.has_next?'<button type=button id=nlnext>List next 10</button> ':'')+'<button type=button id=nlstop>Stop</button></div>';
 answer.classList.add('rich');answer.innerHTML=h;bindTitles();
 if($('#nlnext'))$('#nlnext').onclick=()=>notesGo(p.offset+p.limit);
 if($('#nlprev'))$('#nlprev').onclick=()=>notesGo(Math.max(0,p.offset-p.limit));
 $('#nlstop').onclick=notesStop}
async function notesGo(off){let j;try{const r=await fetch('/api/voice/notes?session_id='+encodeURIComponent(sid)+'&offset='+off,{headers:hdr()});
 j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 renderNotesPage(j,j.display_text);say('')}
async function notesStop(){try{await fetch('/api/voice/notes?session_id='+encodeURIComponent(sid)+'&stop=1',{headers:hdr()})}catch(e){}
 closeNote();renderNotesPage({closed:true});
 if($('#speak').checked){try{await speak(['OK'])}catch(e){}}
 if(live&&!recording&&!slackBusy)start()}
/* ---- "List my lab reports": ten rows at a time. Tap an id (or say "edit id number 79") for the
   Lab record editor, whose Exit comes back here; "print id number 79" shows the report read-only. ---- */
var labsOn=false,labsPage=null,labsView=null,lastLabs=null;   /* var: send() and local() read these */
function labsScreen(){return labsOn&&labsPage?{lab_ids:labsPage.reports.map(r=>r.id).join(','),lab_offset:labsPage.offset,
 lab_total:labsPage.total,lab_view:labsView||''}:{lab_ids:''}}
function renderLabs(j){const p=j.lab_page,v=j.lab_view;
 if(j.lab_open||(p&&p.closed)){labsOn=false;labsPage=labsView=lastLabs=null;if(p){answer.classList.remove('rich');answer.textContent='OK'}return}
 if(!p&&!v)return;
 notesListOn=false;emailOn=false;newsOn=false;lastLabs=j;let h;
 if(v){labsOn=!!labsPage;labsView=v.id;
  h='<div class=cand><div class=k>Report '+v.id+' \u00b7 view only</div><div class=lb>'+esc(v.title)+'</div><button type=button class=lvexit>Exit</button>'
   +'<div class=tw><table class="res lv">'+v.fields.map(f=>'<tr><th>'+esc(f.label)+'</th><td class=lb>'+esc(f.value)+'</td></tr>').join('')+'</table></div>'
   +(v.results.length?'<div class=lh>'+v.results.length+' result'+(v.results.length==1?'':'s')+'</div><div class=tw><table class=res>'
    +'<tr><th>Test</th><th>Value</th><th>Unit</th><th>Reference</th><th>Flag</th></tr>'
    +v.results.map(r=>'<tr><td>'+esc(r.test_name)+'</td><td>'+esc(r.value_text)+'</td><td>'+esc(r.unit)+'</td><td>'+esc(r.ref_range)+'</td><td>'+esc(r.flag)+'</td></tr>').join('')
    +'</table></div>':'<div class=small>No result rows.</div>')
   +'<button type=button class=lvexit>Exit</button></div>';
  answer.classList.add('rich');answer.innerHTML=h;answer.querySelectorAll('.lvexit').forEach(b=>b.onclick=labsExit);return}
 labsPage=p;labsView=null;labsOn=!!p.total;
 const nav='<div>'+(p.has_prev?'<button type=button class=lbprev>Previous 10</button> ':'')+(p.has_next?'<button type=button class=lbnext>List next 10</button> ':'')
  +'<button type=button class=lbstop>Stop</button></div>';   /* above and below: long summaries push the bottom row far down */
 h='<div class=lb style="margin-bottom:8px">'+esc(j.display_text||p.display_text||'')+'</div>';
 if(p.total)h+=nav+'<div class=tw><table class="res labs"><tr><th>ID</th><th>Facility</th><th>Panel category</th><th>Test date</th><th>Ordering physician</th><th>Summary</th></tr>'
  +p.reports.map(r=>'<tr><td class=nw><a class=labid href="'+esc(r.url)+'" title="Edit report '+r.id+'">'+r.id+'</a></td><td>'+esc(r.facility)+'</td><td>'+esc(r.panel_category)
   +'</td><td class=nw>'+esc(r.test_date)+'</td><td>'+esc(r.ordering_physician)+'</td><td>'+esc(r.summary)+'</td></tr>').join('')+'</table></div>'
  +'<div class=small style="margin:6px 0">'+esc(p.order)+' \u00b7 tap an id to edit it \u00b7 or say \u201cedit id number\u201d or \u201cprint id number\u201d and the number</div>';
 h+=nav;
 answer.classList.add('rich');answer.innerHTML=h;
 answer.querySelectorAll('.lbprev').forEach(b=>b.onclick=()=>labsGo(p.offset-p.limit));
 answer.querySelectorAll('.lbnext').forEach(b=>b.onclick=()=>labsGo(p.offset+p.limit));
 answer.querySelectorAll('.lbstop').forEach(b=>b.onclick=labsStop)}
async function labsGo(off){let j;try{const r=await fetch('/api/voice/labs?offset='+Math.max(0,off),{headers:hdr()});
 j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 renderLabs({lab_page:j,display_text:j.display_text});say('');
 const c=answer.closest('.card');if(c&&c.getBoundingClientRect().top<0)c.scrollIntoView({block:'start'})}   /* tapped at the bottom: start the new ten at the top */
function labsExit(){labsGo(labsPage?labsPage.offset:0)}
async function labsStop(){renderLabs({lab_page:{closed:true}});
 if($('#speak').checked){try{await speak(['OK'])}catch(e){}}
 if(live&&!recording&&!slackBusy)start()}
/* ---- Daily news: one section per turn, the whole text on screen ---- */
var newsOn=false,lastNews=null;
function newsCmd(t){stopSpeech();setTimeout(()=>{if(!slackBusy)send(null,t)},150)}
function renderNews(j){const n=j.news;if(!n)return;
 if(n.closed){newsOn=false;lastNews=null;if(n.missing){answer.classList.remove('rich');answer.textContent=n.missing}else if(j.kind==='news_stop'){answer.classList.remove('rich');answer.textContent='OK'}return}
 newsOn=true;lastNews=j;let h='<div class=lb><b>'+esc(n.label)+'</b> · '+esc(n.title)+'</div><div class=small>'+esc(n.when)+(n.where&&n.where!=='email'?' · '+esc(n.where):'')+'</div>';
 if(!n.is_today)h+='<div class="small newswarn">Today\u2019s isn\u2019t in yet \u2014 this is the latest.</div>';
 h+='<div class=nwbtns><button type=button data-c="repeat">Repeat</button><button type=button data-c="previous section">Previous</button><button type=button data-c="next section">Next section</button><button type=button data-c="read the rest">Read the rest</button><button type=button data-c="stop reading">Stop</button></div>';
 (n.sections||[]).forEach((x,i)=>{h+='<div class="nsec'+(i===n.sec?' cur':'')+'" data-i="'+i+'">'+(x.title?'<div class=lh>'+esc(x.title)+'</div>':'')+'<div class=lb>'+esc(x.text)+'</div></div>'});
 answer.classList.add('rich');answer.innerHTML=h;
 answer.querySelectorAll('.nwbtns button').forEach(b=>b.onclick=()=>newsCmd(b.dataset.c));
 const cur=answer.querySelector('.nsec.cur');if(cur&&n.sec>0)cur.scrollIntoView({block:'nearest'})}
/* ---- Music: YouTube player on this page (whatever device has Albert open) ---- */
const IOS=/iPhone|iPad|iPod/.test(navigator.userAgent)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);
var ytP=null,yt=null,MUS={queue:[],i:0,status:'stopped',volume:70,playlist:null},plGen=0,ducks=0,duckPaused=false,tapTimer=null,musicLoadGen=0,ytSlow=false,hideResume=false;   /* var: speak() may run before this line */
const YT_READY_MS=4000;   /* if the YouTube iframe never comes up (common on some phones), use the audio element */
function ytApi(){return new Promise(res=>{if(window.YT&&YT.Player)return res();const prev=window.onYouTubeIframeAPIReady;window.onYouTubeIframeAPIReady=()=>{if(prev)try{prev()}catch(e){};res()};
 if(!document.querySelector('script[src*="youtube.com/iframe_api"]')){const s=document.createElement('script');s.src='https://www.youtube.com/iframe_api';document.head.appendChild(s)}})}
function ytEnsure(){if(bgOn()||ytSlow){yt=AUD;paintEngine();return Promise.resolve(AUD)}   /* Background play, or YouTube didn't come up: plain audio */
 if(yt&&yt!==AUD)return Promise.resolve(yt);
 if(!ytP){ytP=ytApi().then(()=>new Promise(res=>{const p=new YT.Player('yt',{width:'160',height:'90',
 playerVars:{autoplay:1,playsinline:1,rel:0,modestbranding:1,fs:0},events:{onReady:()=>{res(p)},onStateChange:ytState,onError:ytErr}})}))}
 const ready=ytYT();
 return new Promise(res=>{let settled=false;const done=p=>{if(!settled){settled=true;res(p)}};
  ready.then(p=>done(p),()=>{ytSlow=true;yt=AUD;paintEngine();done(AUD)});
  setTimeout(()=>{if(!settled){ytSlow=true;yt=AUD;paintEngine();done(AUD)}},YT_READY_MS)})}
function ytYT(){return ytP.then(p=>{if(!bgOn()&&!ytSlow)yt=p;paintEngine();return p})}
function musicReport(st){return fetch('/api/voice/music/state',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},
 body:JSON.stringify({session_id:sid,index:MUS.i,status:st||MUS.status,volume:MUS.volume})}).catch(()=>{})}
function npPaint(){try{msPaint()}catch(e){}if(typeof darkOn!=='undefined'&&darkOn)darkLockSync();   /* dark: hold the wake lock only while music is on */
 const bar=$('#np'),it=MUS.queue[MUS.i];
 if(!it||MUS.status==='stopped'){bar.classList.remove('on');if(musicHold)leaveMusicHold();return}
 bar.classList.add('on');$('#nptitle').textContent=it.title;
 $('#npsub').textContent=MUS.playlist?(MUS.playlist.title+' · '+(MUS.i+1)+' of '+MUS.queue.length   /* playlist: name, n of total, album track, repeat pass */
   +(it.album?' · '+it.album+(it.tracks>1?' track '+it.track+'/'+it.tracks:''):(it.channel?' · '+it.channel:''))
   +(MUS.playlist.repeat?' · \u{1F501} '+((MUS.playlist.pass||1)>1?'Pass '+MUS.playlist.pass:'Repeat'):''))
  :(it.channel||'')+(MUS.queue.length>1?' · '+(MUS.i+1)+' of '+MUS.queue.length:'');
 $('#nppp').textContent=MUS.status==='paused'?'\u25B6 Resume':'\u23F8 Pause';$('#npvol').value=MUS.volume;
 ensureMusicHold()}
function effVol(){return ducks>0?Math.min(15,MUS.volume):MUS.volume}
/* Player visible: drop continuous listening. Remember a live session so Stop can put it back. */
function ensureMusicHold(){if(!MUS||MUS.status==='stopped')return;
 if(!musicHold){musicHold=true;musicHeldLive=!!live}
 if(live)live=false;
 btn.classList.remove('live');
 if(recording&&!talkPaused)closeMic();
 if(!recording&&!slackBusy&&!talkPaused&&MUS.status==='playing'){
  btn.classList.remove('rec','busy');btn.disabled=false;btn.textContent='Tap to talk';say('Tap to talk.')}}
function parkTapToTalk(){listenGen++;if(!MUS||MUS.status==='stopped')return;ensureMusicHold();
 if(recording)closeMic();
 btn.classList.remove('live','rec');
 if(!slackBusy){btn.disabled=false;btn.classList.remove('busy');btn.textContent='Tap to talk';say('Tap to talk.')}}
function resumeSessionListening(){if(MUS&&MUS.status!=='stopped')return;
 pendingSessionRestore=false;
 if(!$('#session').checked){live=false;btn.classList.remove('live');if(!recording&&!slackBusy)btn.textContent='Tap to talk';return}
 if(micOff){live=true;aborted=false;btn.classList.add('live');btn.textContent='Tap to end';say('Mic off.');return}
 live=true;aborted=false;btn.classList.add('live');
 if(!slackBusy&&!recording)start()}
function leaveMusicHold(){if(!musicHold)return;
 const restore=musicHeldLive&&$('#session').checked;
 musicHold=false;musicHeldLive=false;talkPaused=false;
 if(!restore){pendingSessionRestore=false;return}
 if(recording||slackBusy){pendingSessionRestore=true;return}
 pendingSessionRestore=false;resumeSessionListening()}
function pauseMusicForTalk(){listenGen++;talkPaused=true;
 if(!MUS||MUS.status!=='playing')return;
 talkResume=true;
 MUS.status='paused';duckPaused=false;
 try{if(yt)yt.pauseVideo()}catch(e){}
 npPaint();musicPauseInflight=musicReport('paused')}
function resumeAfterTalk(){if(!talkResume)return;talkResume=false;
 if(!MUS||MUS.status!=='paused'||!talkPaused||!MUS.queue[MUS.i])return;
 talkPaused=false;MUS.status='playing';
 if(yt){try{yt.playVideo();yt.setVolume(effVol())}catch(e){}}else musicLoad();
 npPaint();musicReport('playing');parkTapToTalk()}
function ytState(e){if(e&&e.target&&yt&&e.target!==yt)return;   /* the engine we just switched away from */
 const S=(window.YT&&YT.PlayerState)||{ENDED:0,PLAYING:1,PAUSED:2,BUFFERING:3,CUED:5};
 if(e.data===S.PLAYING){$('#nptap').hidden=true;
  if(talkPaused){try{yt.pauseVideo()}catch(x){}return}   /* a tap already paused; ignore a late play */
  if(ducks>0&&IOS){duckPaused=true;yt.pauseVideo();return}
  MUS.status='playing';try{yt.setVolume(effVol())}catch(x){}npPaint();parkTapToTalk()}
 else if(e.data===S.PAUSED&&!duckPaused&&!talkPaused&&MUS.status==='playing'){MUS.status='paused';npPaint();musicReport()}
 else if(e.data===S.ENDED){if(MUS.status!=='stopped')musicAdvance()}}
function ytErr(e){if(e&&e.target&&yt&&e.target!==yt)return;clog('music_error',{code:e.data,id:(MUS.queue[MUS.i]||{}).id});if(MUS.status==='stopped')return;
 const it=MUS.queue[MUS.i];if(MUS.playlist&&it&&it.alts&&it.alts.length){const a=it.alts.shift();   /* playlist: same song, next YouTube result */
  Object.assign(it,{id:a.id,title:a.title,channel:a.channel,duration:a.duration,thumb:a.thumb});musicLoad();return}
 musicAdvance()}   /* 101/150: not embeddable here */
/* Playlist: the server finds the next song (skipping any it can't find); at the end, say so and stop. */
/* The next song is decided on the server. The page also sends its own copy of the queue, so a server
   that lost the playlist (restart, forgotten session) rebuilds it and carries on. Only a real end
   (done, with the server's line) stops the list; a network blip is retried, then the page plays its
   own next found song. (2026-11-22: the list used to end after a 5-minute first song.) */
function playlistLocalNext(){const n=MUS.queue.length,rep=MUS.playlist&&MUS.playlist.repeat;
 for(let k=1;k<=n;k++){const j=MUS.i+k;if(j>=n&&!rep)return -1;const x=MUS.queue[j%n];
  if(x&&x.id&&!x.missing&&!x.pending){if(j>=n)MUS.playlist.pass=(MUS.playlist.pass||1)+1;return j%n}}
 return -1}
async function playlistAdvance(){const gen=++plGen;talkPaused=false;let j=null;
 const body=JSON.stringify({session_id:sid,index:MUS.i,playlist_title:MUS.playlist.title,pass:MUS.playlist.pass||1,queue:MUS.queue});
 for(let tries=0;tries<2&&!j;tries++){
  if(tries)await new Promise(r=>setTimeout(r,1500));
  try{const r=await fetch('/api/voice/music/advance',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body});
   j=r.ok?await r.json():null}catch(e){j=null}
  if(gen!==plGen||MUS.status==='stopped'||!MUS.playlist)return}
 if(gen!==plGen||MUS.status==='stopped'||!MUS.playlist)return;
 if(!j||(!j.done&&!j.music)){const k=playlistLocalNext();clog('playlist_local_next',{ms:k});
  if(k>=0){MUS.i=k;musicLoad();musicReport('playing');return}}
 if(!j||j.done||!j.music){const line=(j&&j.line)||('That\u2019s the end of '+MUS.playlist.title+'.');
  MUS.status='stopped';try{yt.stopVideo()}catch(e){}$('#npsub').textContent=line;
  answer.classList.remove('rich');answer.textContent=line;
  if($('#speak').checked){try{await speak([line])}catch(e){}}
  MUS.playlist=null;npPaint();return}
 MUS.queue=j.music.queue||MUS.queue;MUS.i=j.music.index;if(j.music.playlist)Object.assign(MUS.playlist,j.music.playlist);musicLoad()}   /* pass number too */
/* Back (2026-11-22): a single song, the first track, or more than 3 s in -> this track from the top;
   otherwise (playlist / album) the track before, skipping songs that weren't found. The page tells the
   server the new index, as it does after each song, so Next and repeat carry on from there. */
const BACK_RESTART_S=3;
function musicBackTarget(t){if(!MUS.playlist||MUS.i<=0||t>BACK_RESTART_S)return MUS.i;
 let j=MUS.i-1;while(j>0&&MUS.queue[j]&&MUS.queue[j].missing)j--;
 return (MUS.queue[j]&&!MUS.queue[j].missing&&MUS.queue[j].id)?j:MUS.i}
function musicRestart(){talkPaused=false;talkResume=false;MUS.status='playing';
 try{yt.seekTo(0,true);if(!(ducks>0&&IOS))yt.playVideo();else duckPaused=true}catch(e){musicLoad()}
 npPaint();musicReport('playing');parkTapToTalk()}
function musicBack(){if(!MUS.queue[MUS.i])return;let t=0;try{t=yt?yt.getCurrentTime()||0:0}catch(e){}
 const j=musicBackTarget(t);plGen++;   /* a playlist advance still in flight must not override this */
 if(j===MUS.i||!yt){if(MUS.status==='stopped'||!yt){MUS.i=j;talkPaused=false;talkResume=false;musicLoad();musicReport('playing');return}musicRestart();return}
 MUS.i=j;talkPaused=false;talkResume=false;musicLoad();musicReport('playing')}
function musicAdvance(){if(MUS.status==='stopped')return;if(MUS.playlist){playlistAdvance();return}
 if(MUS.i+1<MUS.queue.length){MUS.i++;talkPaused=false;musicLoad();musicReport('playing')}
 else{MUS.status='stopped';try{yt.stopVideo()}catch(e){}npPaint();musicReport('ended')}}
async function musicLoad(){const it=MUS.queue[MUS.i];if(!it)return;const gen=++musicLoadGen;
 if(!talkPaused)MUS.status='playing';npPaint();
 const p=await ytEnsure();if(gen!==musicLoadGen)return;
 duckPaused=false;p.loadVideoById(it.id);try{p.setVolume(effVol())}catch(e){}
 if(talkPaused){MUS.status='paused';try{p.pauseVideo()}catch(e){}npPaint()}   /* tapped while the player was still loading */
 clearTimeout(tapTimer);tapTimer=setTimeout(()=>{let st=-1;try{st=p.getPlayerState()}catch(e){}if(gen===musicLoadGen&&MUS.status==='playing'&&st!==1&&st!==3&&!(ducks>0&&IOS))$('#nptap').hidden=false},3500)}
function applyMusic(m){if(!m)return;if(m.volume!=null)MUS.volume=m.volume;
 if(['play','next','pause','stop','resume','back','restart'].includes(m.action))talkResume=false;   /* a player command: do that, no auto-resume */
 if(m.action==='play'||m.action==='next'){talkPaused=false;plGen++;MUS.queue=m.queue||[];MUS.i=m.index||0;MUS.playlist=m.playlist||null;musicLoad();return}
 if(m.action==='back'||(m.action==='restart'&&!yt)){talkPaused=false;plGen++;MUS.queue=m.queue||MUS.queue;MUS.i=m.index||0;MUS.playlist=m.playlist||MUS.playlist;musicLoad();return}
 if(m.action==='restart'){musicRestart();return}
 if(!yt){if(m.action==='resume'&&MUS.queue.length){talkPaused=false;musicLoad()}return}
 if(m.action==='pause'){MUS.status='paused';duckPaused=false;talkPaused=true;yt.pauseVideo()}
 else if(m.action==='resume'){talkPaused=false;MUS.status='playing';if(!(ducks>0&&IOS))yt.playVideo();else duckPaused=true}
 else if(m.action==='stop'){MUS.status='stopped';duckPaused=false;talkPaused=false;try{yt.stopVideo()}catch(e){}npPaint();return}
 else if(m.action==='volume'){try{yt.setVolume(effVol())}catch(e){}}

 npPaint()}
function duck(on){ducks=Math.max(0,(ducks||0)+(on?1:-1));if(!yt||MUS.status!=='playing')return;
 if(ducks>0){if(IOS){let st=-1;try{st=yt.getPlayerState()}catch(e){}if(st===1||st===3){duckPaused=true;yt.pauseVideo()}}else try{yt.setVolume(effVol())}catch(e){}}
 else{if(duckPaused){duckPaused=false;yt.playVideo()}try{yt.setVolume(MUS.volume)}catch(e){}}}
function usePlayer(fn){Promise.resolve(yt||ytEnsure()).then(p=>{if(p)fn(p)})}   /* don't no-op while YouTube is still loading */
$('#nppp').onclick=()=>{talkResume=false;usePlayer(p=>{
 if(MUS.status==='paused'){talkPaused=false;MUS.status='playing';try{p.playVideo()}catch(e){}npPaint();musicReport('playing');parkTapToTalk()}
 else{MUS.status='paused';duckPaused=false;talkPaused=true;try{p.pauseVideo()}catch(e){}npPaint();musicReport('paused');parkTapToTalk()}})};
$('#npstop').onclick=()=>{talkResume=false;MUS.status='stopped';duckPaused=false;talkPaused=false;usePlayer(p=>{try{p.stopVideo()}catch(e){}});npPaint();musicReport('stopped')};
$('#npnext').onclick=()=>musicAdvance();
$('#npback').onclick=()=>musicBack();
$('#nptap').onclick=()=>{talkPaused=false;$('#nptap').hidden=true;usePlayer(p=>{try{p.playVideo()}catch(e){}})};
$('#npvol').oninput=e=>{MUS.volume=Number(e.target.value);try{if(yt)yt.setVolume(effVol())}catch(x){}};
$('#npvol').onchange=()=>musicReport();
/* ---- Other screens while the Player is up (2026-11-24, the user). Workout Calendar, Drug Calendar, Money Machine,
   a lab record, any same-site link on this page: with the Player up they open in a full-screen frame over
   Albert's page instead of replacing it, so the YouTube player is never unloaded. The song is held (paused)
   while that screen is up; when the screen's Exit comes back to Albert (or Back to Albert is tapped) the frame
   closes and the same song carries on from the same second -- playing again only if it was playing before.
   The Background play switch (2026-11-24) decides at run time: on, it keeps playing underneath; off
   (SCREEN_HOLD_PAUSES, the default), it is held. With no Player up, screens open as
   before (the whole page). A real page change (reload, the Hippocampus link) saves the Player in
   sessionStorage and this page picks it back up, paused or playing, at the same second. */
const SCREEN_HOLD_PAUSES=true;
var scrOn=false,scrResume=false;
const scrov=document.createElement('div');scrov.id='scrov';
scrov.innerHTML='<div id=scrbar><span id=scrnote class=small></span><button type=button id=scrclose>\u2190 Back to Albert</button></div><iframe id=scrframe title="Screen" allow="autoplay; microphone"></iframe>';
document.body.appendChild(scrov);
function playerUp(){return typeof MUS!=='undefined'&&!!MUS&&MUS.status!=='stopped'&&!!MUS.queue[MUS.i]}
function sameSitePath(u){u=String(u||'');return u.charAt(0)==='/'&&u.charAt(1)!=='/'&&u.charAt(1)!=='\\'}
function isAlbertPath(p){return p==='/voice'||p==='/voice/'||p==='/'}
function openScreen(u){if(!sameSitePath(u))return;
 if(!playerUp()){location.href=u;return}   /* no Player: the whole page, as before */
 if(!scrOn){scrOn=true;scrResume=false;
  if(!bgOn()&&MUS.status==='playing'){scrResume=true;talkResume=false;MUS.status='paused';duckPaused=false;talkPaused=true;
   try{if(yt)yt.pauseVideo()}catch(e){}musicReport('paused')}
  if(recording)closeMic();
  npPaint()}
 $('#scrnote').textContent='\u266B '+(scrResume?'Held: ':'')+((MUS.queue[MUS.i]||{}).title||'');
 scrov.classList.add('on');document.body.classList.add('scr');$('#scrframe').src=u;clog('screen_open',{url:u,held:scrResume})}
function closeScreen(){if(!scrOn)return;scrOn=false;const back=scrResume;scrResume=false;
 scrov.classList.remove('on');document.body.classList.remove('scr');
 try{$('#scrframe').src='about:blank'}catch(e){}
 if(back&&MUS.status==='paused'&&MUS.queue[MUS.i]){talkPaused=false;MUS.status='playing';   /* held by the screen: play on from the same second */
  if(yt){try{yt.playVideo();yt.setVolume(effVol())}catch(e){}}else musicLoad();
  musicReport('playing')}
 npPaint();if(playerUp())parkTapToTalk();clog('screen_close',{resumed:back})}
window.albertScreenDone=()=>setTimeout(closeScreen,0);   /* called by Albert's page when a screen's Exit lands on it inside the frame */
$('#scrframe').addEventListener('load',()=>{if(!scrOn)return;let p='';try{p=$('#scrframe').contentWindow.location.pathname}catch(e){return}
 if(isAlbertPath(p))closeScreen()});   /* Exit back to Albert (or to Hippocampus home): Albert again, not a page inside a page */
$('#scrclose').onclick=()=>closeScreen();
document.addEventListener('click',e=>{if(e.defaultPrevented||e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;
 const a=e.target&&e.target.closest?e.target.closest('a[href]'):null;if(!a||(a.target&&a.target!=='_self')||a.hasAttribute('download'))return;
 const h=a.getAttribute('href');if(!sameSitePath(h)||isAlbertPath(h.split(/[?#]/)[0])||!playerUp())return;
 e.preventDefault();openScreen(h)});   /* a same-site link (a lab report id...) with the Player up: over Albert, not instead of it */
const MUS_SAVE='albertPlayer',MUS_SAVE_MAX_MS=6*3600*1000;
function musicSave(){try{if(!playerUp()){sessionStorage.removeItem(MUS_SAVE);return}
 let t=0;try{t=yt&&yt.getCurrentTime?(yt.getCurrentTime()||0):0}catch(e){}
 const on=MUS.status==='playing'||scrResume||hideResume||(talkResume&&talkPaused);   /* paused only by Albert (a tap, a screen, leaving the app) counts as playing */
 sessionStorage.setItem(MUS_SAVE,JSON.stringify({queue:MUS.queue,i:MUS.i,playlist:MUS.playlist,volume:MUS.volume,status:on?'playing':'paused',t,ts:Date.now()}))}catch(e){}}
window.addEventListener('pagehide',musicSave);
window.addEventListener('pageshow',e=>{if(e.persisted)try{sessionStorage.removeItem(MUS_SAVE)}catch(x){}});   /* back/forward cache: the live page came back as it was */
async function musicRestore(){let s=null;try{s=JSON.parse(sessionStorage.getItem(MUS_SAVE)||'null')}catch(e){s=null}
 try{sessionStorage.removeItem(MUS_SAVE)}catch(e){}
 if(!s||!Array.isArray(s.queue)||!Number.isInteger(s.i)||!s.queue[s.i]||!s.queue[s.i].id||playerUp())return false;
 if(!(Date.now()-(Number(s.ts)||0)<MUS_SAVE_MAX_MS))return false;
 MUS.queue=s.queue;MUS.i=s.i;MUS.playlist=s.playlist||null;if(typeof s.volume==='number')MUS.volume=s.volume;
 const play=s.status==='playing',at=Math.max(0,Math.floor(Number(s.t)||0)),it=MUS.queue[MUS.i],gen=++musicLoadGen;
 talkPaused=!play;talkResume=false;MUS.status=play?'playing':'paused';npPaint();clog('player_restore',{play,at});
 const p=await ytEnsure();if(gen!==musicLoadGen)return true;duckPaused=false;
 if(play){p.loadVideoById({videoId:it.id,startSeconds:at});
  clearTimeout(tapTimer);tapTimer=setTimeout(()=>{let st=-1;try{st=p.getPlayerState()}catch(e){}if(gen===musicLoadGen&&MUS.status==='playing'&&st!==1&&st!==3)$('#nptap').hidden=false},3500)}   /* browser wants a tap first */
 else p.cueVideoById({videoId:it.id,startSeconds:at});   /* paused: Resume starts at that second */
 try{p.setVolume(effVol())}catch(e){}
 musicReport(MUS.status);return true}
/* ---- Dark screen (battery saver, 2026-11-21). A black overlay over everything (OLED: black pixels are off).
   The music keeps playing: the YouTube player is untouched, and its end-of-song event still advances the
   playlist. While dark and music is playing a screen wake lock keeps the page alive (a locked phone would
   stop the player); with nothing playing the lock is let go so the phone can sleep as usual. Fullscreen hides
   the status and navigation bars. The page under the black is hidden, so nothing repaints or animates.
   A tap anywhere wakes it; the tap is swallowed so it never presses a button underneath. */
var darkOn=false,darkLock=null,darkHintT=null,darkWokeAt=0;
const darkov=document.createElement('div');darkov.id='darkov';darkov.innerHTML='<div id=darkhint>Tap to wake</div>';document.body.appendChild(darkov);
async function darkLockSync(){const want=darkOn&&typeof MUS!=='undefined'&&MUS&&MUS.status!=='stopped'&&document.visibilityState==='visible';
 if(want&&!darkLock&&navigator.wakeLock){try{darkLock=await navigator.wakeLock.request('screen');darkLock.addEventListener('release',()=>{darkLock=null})}catch(e){darkLock=null}}
 else if(!want&&darkLock){try{await darkLock.release()}catch(e){}darkLock=null}}
function darkEnter(){if(darkOn)return;darkOn=true;document.body.classList.add('dark');darkov.classList.add('on');
 const h=$('#darkhint');h.classList.remove('fade');clearTimeout(darkHintT);darkHintT=setTimeout(()=>h.classList.add('fade'),2000);
 try{const d=document.documentElement;if(d.requestFullscreen&&!document.fullscreenElement)d.requestFullscreen({navigationUI:'hide'}).catch(()=>{})}catch(e){}
 darkLockSync();clog('dark',{on:true})}
function darkExit(){if(!darkOn)return;darkOn=false;darkWokeAt=performance.now();clearTimeout(darkHintT);
 darkov.classList.remove('on');document.body.classList.remove('dark');
 try{if(document.fullscreenElement&&document.exitFullscreen)document.exitFullscreen().catch(()=>{})}catch(e){}
 darkLockSync();try{npPaint()}catch(e){}clog('dark',{on:false})}
function darkSwallow(e){e.preventDefault();e.stopPropagation()}
['pointerdown','touchstart','touchend','mousedown','mouseup','click','contextmenu'].forEach(t=>darkov.addEventListener(t,darkSwallow,{passive:false}));
darkov.addEventListener('pointerup',e=>{darkSwallow(e);darkExit()});   /* wake on lift; a click that follows is eaten below */
/* a click synthesized right after waking (some Android browsers) must not land on a button */
document.addEventListener('click',e=>{if(performance.now()-darkWokeAt<400){e.preventDefault();e.stopPropagation()}},true);
document.addEventListener('visibilitychange',()=>{if(darkOn)darkLockSync()});
$('#darkbtn').onclick=e=>{e.preventDefault();darkEnter()};
$('#npdark').onclick=e=>{e.preventDefault();darkEnter()};
/* ---- Email (read-only Gmail): list, tap to read and hear, Next / Repeat / Stop ---- */
let emailOn=false,lastEmail=null;
function stopSpeech(){aborted=true;stopTalkAudio();try{player.pause()}catch(e){}if(player._res)player._res()}
function resumeListen(){setTimeout(()=>{if(live&&!recording&&!slackBusy)start()},80)}
function renderEmail(j,note){const p=j.email_page,m=j.email_msg;
 if(p&&p.closed){emailOn=false;lastEmail=null;answer.classList.remove('rich');answer.textContent='OK';return}
 if(!p&&!m){if(lastEmail&&emailOn){renderEmail(lastEmail,j.display_text)}return}
 emailOn=true;lastEmail={email_page:p||(lastEmail&&lastEmail.email_page),email_msg:m,display_text:j.display_text};
 const pg=lastEmail.email_page;let h='';
 if(note)h+='<div class=lb style="margin-bottom:8px">'+esc(note)+'</div>';
 if(m){h+='<div class=cand style="margin-bottom:10px"><div class=small>Message '+m.number+' of '+m.total+' · '+esc(m.date)+'</div>'
  +'<div><b>'+esc(m.from)+'</b></div><div class=lb>'+esc(m.subject)+'</div>'
  +'<div class="lb scroll" style="white-space:pre-wrap;margin-top:6px">'+esc(m.body)+'</div>'
  +'<div style="margin-top:6px"><button type=button id=emstopr>Stop reading</button> <button type=button id=emrep>Repeat</button>'
  +(m.is_last?'':' <button type=button id=emnextm>Next message</button>')+' <button type=button id=emdelm>Delete</button>'+'</div></div>'}
 else if(!note)h+='<div class=lb style="margin-bottom:8px">'+esc(j.display_text||(pg&&pg.display_text)||'')+'</div>';
 if(pg&&pg.total){h+='<ol start="'+(pg.offset+1)+'" style="margin:0 0 8px;padding-left:28px">'
  +pg.items.map(x=>'<li><a href="#" class=emrow data-i="'+x.index+'"'+(m&&m.index===x.index?' style="font-weight:bold"':'')+'>'
   +esc(x.from)+' — '+esc(x.subject)+'</a> <span class=small>· '+esc(x.date)+'</span> <button type=button class=emdel data-i="'+x.index+'" title="Move to Trash (asks first)">Delete</button></li>').join('')+'</ol>'
  +'<div class=small style="margin-bottom:6px">'+esc(pg.label)+' · '+esc(pg.order)+' · tap one to read it aloud · say \u201cstart first message\u201d, \u201cnext\u201d, \u201crepeat\u201d, \u201cstop\u201d</div>'
  +'<div>'+(pg.has_prev?'<button type=button id=emprev>Previous 10</button> ':'')
  +(pg.has_next?'<button type=button id=emnext>List next 10</button> ':'')+'<button type=button id=emstop>Stop</button></div>'}
 answer.classList.add('rich');answer.innerHTML=h;
 answer.querySelectorAll('.emrow').forEach(a=>a.onclick=ev=>{ev.preventDefault();emailOpen(+a.dataset.i)});
 answer.querySelectorAll('.emdel').forEach(b=>b.onclick=()=>emailDeleteAsk(+b.dataset.i));if($('#emdelm'))$('#emdelm').onclick=()=>emailDeleteAsk(m.index);
 if($('#emprev'))$('#emprev').onclick=()=>emailGo(pg.offset-pg.limit);
 if($('#emnext'))$('#emnext').onclick=()=>emailGo(pg.offset+pg.limit);
 if($('#emstop'))$('#emstop').onclick=emailStop;
 if($('#emstopr'))$('#emstopr').onclick=()=>{stopSpeech();say('Stopped.');resumeListen()};
 if($('#emrep'))$('#emrep').onclick=()=>emailOpen(m.index);
 if($('#emnextm'))$('#emnextm').onclick=()=>emailOpen(m.index+1)}
async function emailGo(off){let j;try{const r=await fetch('/api/voice/email?session_id='+encodeURIComponent(sid)+'&offset='+Math.max(0,off),{headers:hdr()});
 j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 renderEmail({email_page:j,display_text:j.display_text});say('')}
async function emailOpen(i){stopSpeech();let j;
 try{const r=await fetch('/api/voice/email/'+i+'?session_id='+encodeURIComponent(sid),{headers:hdr()});
  j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 if(j.error){answer.textContent=j.error;if($('#speak').checked)try{await speak(j.speech)}catch(e){}return}
 renderEmail(j);say('');if(recording)closeMic();
 if($('#speak').checked){try{await speak(j.speech)}catch(e){}}
 if(!aborted)resumeListen()}
async function emailStop(){stopSpeech();try{await fetch('/api/voice/email?session_id='+encodeURIComponent(sid)+'&stop=1',{headers:hdr()})}catch(e){}
 renderEmail({email_page:{closed:true}});aborted=false;
 if($('#speak').checked){try{await speak(['OK'])}catch(e){}}
 resumeListen()}
/* ---- Mail writes: every send / delete waits for Send or Delete here (or a spoken yes) ---- */
let mailTok=null,mailTimer=null;
function renderMailConfirm(j){const c=j.mail_confirm;if(!c)return;mailTok=c.token;let h='<div class=cand>';
 if(c.kind==='send'){h+='<div class=k>Draft — not sent</div><div><b>To:</b> '+esc(c.to)+'</div><div><b>Subject:</b> '+esc(c.subject)+'</div>'
  +'<div class="lb scroll" style="white-space:pre-wrap;margin:6px 0">'+esc(c.body||'(empty)')+'</div>'
  +'<button type=button id=mcyes>Send</button> <button type=button id=mcno>Cancel</button>'}
 else if(c.kind==='trash'){h+='<div class=lb>'+esc(j.display_text||'')+'</div>'
  +(c.count>1||c.rule?'<ol style="margin:4px 0 6px;padding-left:24px">'+(c.items||[]).map(x=>'<li>'+esc(x.from)+' — '+esc(x.subject)+' <span class=small>· '+esc(x.date)+'</span></li>').join('')+'</ol>'
   +(c.count>10?'<div class=small>…and '+(c.count-10)+' more.</div>':''):'')
  +(c.capped?'<div class=small>Capped at the batch limit; run it again for the rest.</div>':'')
  +'<div class=small>Delete moves to Gmail Trash (recoverable for 30 days).</div>'
  +'<button type=button id=mcyes>Delete'+(c.count>1?' '+c.count:'')+'</button> <button type=button id=mcno>Cancel</button>'}
 else if(c.kind==='choose_to'){h+='<div class=lb>Which one?</div>'+(c.choices||[]).map((x,i)=>'<div><button type=button class=mcpick data-i="'+(i+1)+'">'+(i+1)+'. '+esc(x.name||x.address)+' &lt;'+esc(x.address)+'&gt;</button></div>').join('')
  +'<button type=button id=mcno>Cancel</button>'}
 h+='</div>';answer.classList.add('rich');answer.innerHTML=h;
 if($('#mcyes'))$('#mcyes').onclick=()=>mailConfirm(true);
 $('#mcno').onclick=()=>mailConfirm(false);
 answer.querySelectorAll('.mcpick').forEach(b=>b.onclick=()=>{stopSpeech();mailTok=null;local('number '+b.dataset.i)});
 clearTimeout(mailTimer);const tok=c.token;mailTimer=setTimeout(()=>{if(mailTok===tok)mailConfirm(false)},115000)}   /* silence = cancel */
async function mailConfirm(yes){const tok=mailTok;mailTok=null;clearTimeout(mailTimer);stopSpeech();if(!tok)return;let j;
 try{const r=await fetch('/api/voice/mail/confirm',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid,token:tok,yes:yes===true})});
  j=await r.json()}catch(e){say('Error: '+e.message);return}
 if(j.email_page&&emailOn){renderEmail({email_page:j.email_page},j.display_text)}else{answer.classList.remove('rich');answer.textContent=j.display_text||''}
 aborted=false;if($('#speak').checked)try{await speak(j.speech||[])}catch(e){}
 resumeListen()}
async function emailDeleteAsk(i){stopSpeech();let j;
 try{const r=await fetch('/api/voice/email/'+i+'/delete',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid})});
  j=await r.json();if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 renderMailConfirm(j);aborted=false;if($('#speak').checked)try{await speak(j.speech||[])}catch(e){}}
/* ---- Mail rules (Settings-like panel): create, edit, disable, delete, preview + one confirmation ---- */
let RULES=[];
async function rulesLoad(){try{const r=await fetch('/api/voice/mail_rules',{headers:hdr()});const j=await r.json();RULES=j.rules||[];rulesPaint()}catch(e){$('#rulemsg').textContent='Error: '+e.message}}
function rulesPaint(){$('#rulelist').innerHTML=RULES.length?RULES.map(r=>'<div class=cand style="margin:4px 0">'
  +'<b>'+esc(r.name)+'</b>'+(r.enabled?'':' <span class=small>(disabled)</span>')+'<div class=small><code>'+esc(r.query)+'</code></div>'
  +'<button type=button data-a=prev data-id="'+r.id+'">Preview</button> <button type=button data-a=edit data-id="'+r.id+'">Edit</button> '
  +'<button type=button data-a=tog data-id="'+r.id+'">'+(r.enabled?'Disable':'Enable')+'</button> <button type=button data-a=del data-id="'+r.id+'">Delete rule</button></div>').join(''):'<div class=small>No rules yet.</div>';
 $('#rulelist').querySelectorAll('button').forEach(b=>b.onclick=()=>ruleAct(b.dataset.a,b.dataset.id))}
function ruleForm(r){r=r||{exclude_self:true,enabled:true};const f=$('#ruleform');f.dataset.id=r.id||'';
 ['name','from_contains','subject_contains','older_than_days','label'].forEach(k=>f.elements[k].value=r[k]||'');
 f.elements.unread_only.checked=!!r.unread_only;f.elements.exclude_self.checked=r.exclude_self!==false;f.elements.enabled.checked=r.enabled!==false}
async function ruleAct(a,id){const r=RULES.find(x=>x.id===id);
 if(a==='edit'){ruleForm(r);$('#rules').open=true;return}
 if(a==='del'){if(!confirm('Delete the rule "'+r.name+'"? (No mail is touched.)'))return;await fetch('/api/voice/mail_rules/'+id,{method:'DELETE',headers:hdr()});return rulesLoad()}
 if(a==='tog'){await fetch('/api/voice/mail_rules',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({...r,enabled:!r.enabled})});return rulesLoad()}
 if(a==='prev'){$('#rulemsg').textContent='Searching…';let j;try{const x=await fetch('/api/voice/mail_rules/'+id+'/preview',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({session_id:sid})});j=await x.json()}catch(e){$('#rulemsg').textContent='Error: '+e.message;return}
  $('#rulemsg').textContent=j.error||'';if(j.mail_confirm){renderMailConfirm(j);answer.scrollIntoView({behavior:'smooth'})}else{answer.classList.remove('rich');answer.textContent=j.display_text||j.error||''}}}
$('#rules').addEventListener('toggle',()=>{if($('#rules').open)rulesLoad()});
$('#rulenew').onclick=()=>ruleForm(null);
$('#rulesave').onclick=async()=>{const f=$('#ruleform'),b={id:f.dataset.id||undefined,name:f.elements.name.value,from_contains:f.elements.from_contains.value,
 subject_contains:f.elements.subject_contains.value,older_than_days:+f.elements.older_than_days.value||0,label:f.elements.label.value,
 unread_only:f.elements.unread_only.checked,exclude_self:f.elements.exclude_self.checked,enabled:f.elements.enabled.checked};
 const r=await fetch('/api/voice/mail_rules',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify(b)});const j=await r.json();
 $('#rulemsg').textContent=j.error||'Saved.';if(r.ok){ruleForm(null);rulesLoad()}};
let noteId=null;
function noteMsg(t){$('#notemsg').textContent=t?'· '+t:''}
function closeNote(){noteId=null;$('#notecard').classList.remove('on')}
async function openNote(id){
 let j;try{const r=await fetch('/api/voice/note/'+id,{headers:hdr()});j=await r.json();
  if(!r.ok){say(j.error||('Error '+r.status));return}}catch(e){say('Error: '+e.message);return}
 noteId=j.note_id;$('#ntitle').value=j.title||'';$('#nalias').value=(j.aliases||[]).join('; ');$('#ndate').value=j.note_date||'';$('#nbody').value=j.body||'';
 $('#nopen').href=j.url||('/notes/'+j.note_id);noteMsg('');$('#notecard').classList.add('on');
 $('#notecard').scrollIntoView({block:'nearest'});$('#nbody').focus()}
async function saveNote(){if(!noteId)return;noteMsg('saving…');
 const body={title:$('#ntitle').value.trim(),aliases:$('#nalias').value,body:$('#nbody').value,note_date:$('#ndate').value.trim()};
 let j;try{const r=await fetch('/api/voice/note/'+noteId,{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify(body)});
  j=await r.json();if(!r.ok){noteMsg(j.error||('error '+r.status));return}}catch(e){noteMsg('error: '+e.message);return}
 if(j.aliases)$('#nalias').value=j.aliases.join('; ');noteMsg('saved');setTimeout(()=>{if(noteId===j.note_id)noteMsg('')},2500)}
$('#nsave').onclick=saveNote;$('#ncancel').onclick=closeNote;
function tableHtml(t){if(!t||!t.rows||!t.rows.length)return '<div class=small>(no rows)</div>';
 return '<div class=tw><table class=res><thead><tr>'+t.cols.map(c=>'<th>'+esc(c)+'</th>').join('')+'</tr></thead><tbody>'
  +t.rows.map(r=>'<tr>'+t.cols.map(c=>'<td>'+esc(r[c])+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>'
  +'<div class=small>'+t.rows.length+' row'+(t.rows.length==1?'':'s')+(t.truncated?' (capped)':'')+'</div>'}
async function useLocal(i){const x=((LOCAL&&LOCAL.candidates)||[])[i];if(!x||localBusy)return;
 const vals=[...answer.querySelectorAll('.pv[data-i="'+i+'"]')].map(e=>e.value.trim());
 if(vals.some(q=>!q)){say('Fill in the parameters first.');return}
 localBusy=true;say('Running…');let j;
 try{const r=await fetch('/api/voice/local/use',{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify({entry_id:x.id,values:vals})});
  j=await r.json();if(!r.ok||j.error){say(j.error||('Error '+r.status));return}
 }catch(e){say('Error: '+e.message);return}finally{localBusy=false}
 let h='<div class=lh>'+esc(j.label||'')+'</div>';
 h+=j.kind==='answer'?'<div class=lb>'+esc(j.display_text)+'</div>':'<div class=lb>'+esc(j.summary)+'</div><pre>'+esc(j.sql)+'</pre>'+tableHtml(j.table);
 h+='<div><button type=button id=backbtn>Back to matches</button></div>';
 answer.classList.add('rich');answer.innerHTML=h;$('#backbtn').onclick=()=>renderLocal(LOCAL);
 meta.innerHTML='<span class="tag">local</span><span class="tag ok">'+(j.kind==='answer'?'cached answer':'cached query')+'</span>';say('')}
/* ---- Train my voice ---- */
let SPK=null,trainIdx=0,tRec=null;
async function spkStatus(){try{const r=await fetch('/api/voice/speaker',{headers:hdr()});if(r.ok){SPK=await r.json();paintSpk()}}catch(e){}}
function paintSpk(){if(!SPK)return;const n=SPK.phrases.length;
 $('#spkinfo').textContent=SPK.samples+' sample'+(SPK.samples===1?'':'s')+' saved · '
  +(SPK.enrolled?(SPK.enabled?'on: only your voice is answered':'off: everyone is answered'):'not trained yet (needs 3+): everyone is answered')
  +' · threshold '+SPK.threshold.toFixed(2)+(SPK.threshold_manual==null?(SPK.auto_threshold==null?' (default)':' (auto)'):' (manual)');
 $('#spkon').checked=SPK.enabled;$('#spknoise').checked=SPK.drop_noise;$('#spkthr').value=SPK.threshold.toFixed(2);
 $('#phrase').textContent='Phrase '+(trainIdx%n+1)+' of '+n+':  “'+SPK.phrases[trainIdx%n]+'”';
 $('#spkscore').textContent=SPK.loo&&SPK.loo.length?'Your samples match each other at '+Math.min(...SPK.loo).toFixed(2)+'–'+Math.max(...SPK.loo).toFixed(2)
  +(SPK.cohort_max!=null?'; other people reach '+SPK.cohort_max.toFixed(2):''):''}
async function spkPost(url,body){const r=await fetch(url,{method:'POST',headers:{...hdr(),'Content-Type':'application/json'},body:JSON.stringify(body||{})});
 if(r.ok){SPK=await r.json();paintSpk()}else $('#trainmsg').textContent='Error '+r.status}
function trainStopRec(){if(!tRec)return;const R=tRec;tRec=null;try{R.proc.disconnect();R.src.disconnect()}catch(e){}R.stream.getTracks().forEach(t=>t.stop());
 const rate=R.ctx.sampleRate;R.ctx.close();let n=0;R.chunks.forEach(c=>n+=c.length);const all=new Float32Array(n);let o=0;R.chunks.forEach(c=>{all.set(c,o);o+=c.length});
 $('#trainrec').classList.remove('rec');$('#trainrec').textContent='Record this phrase';
 if(!R.spoke||n<rate*0.8){$('#trainmsg').textContent='I didn\'t hear the phrase. Try again, a little closer.';return}
 trainUpload(wavFrom(all,rate))}
async function trainUpload(blob){$('#trainmsg').textContent='Saving…';const fd=new FormData();fd.append('audio',blob,'enroll.wav');
 try{const r=await fetch('/api/voice/speaker/enroll',{method:'POST',headers:hdr(),body:fd});const j=await r.json();
  $('#trainmsg').textContent=j.message||('Error '+r.status);if(j.status){SPK=j.status}
  if(j.ok){trainIdx++;if(SPK&&trainIdx>=SPK.phrases.length&&trainIdx%SPK.phrases.length===0)$('#trainmsg').textContent=j.message+' All phrases done — your voiceprint is ready. More samples (another round) make it steadier.'}
  paintSpk()}catch(e){$('#trainmsg').textContent='Error: '+e.message}}
async function trainStartRec(){if(tRec){trainStopRec();return}
 if(live||recording){$('#trainmsg').textContent='End the conversation first (tap the big button).';return}
 if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){$('#trainmsg').textContent='Microphone needs HTTPS.';return}
 let stream;try{stream=await openMic()}catch(e){$('#trainmsg').textContent='Microphone blocked: '+(e.message||e.name);return}
 const ctx=new (window.AudioContext||window.webkitAudioContext)(),src=ctx.createMediaStreamSource(stream),proc=ctx.createScriptProcessor(4096,1,1);
 const R={stream,ctx,src,proc,chunks:[],spoke:false,quiet:performance.now(),t0:performance.now()};tRec=R;trainHear.reset();
 proc.onaudioprocess=e=>{if(tRec!==R)return;const d=e.inputBuffer.getChannelData(0);R.chunks.push(new Float32Array(d));
  let s=0;for(let i=0;i<d.length;i++)s+=d[i]*d[i];const now=performance.now();if(trainHear(Math.sqrt(s/d.length),now)){R.spoke=true;R.quiet=now}
  if((R.spoke&&now-R.quiet>1500)||now-R.t0>15000||(!R.spoke&&now-R.t0>8000))trainStopRec()};
 src.connect(proc);proc.connect(ctx.destination);
 $('#trainrec').classList.add('rec');$('#trainrec').textContent='Recording… (stops when you pause)';$('#trainmsg').textContent='Read the phrase now.'}
$('#trainrec').onclick=trainStartRec;
$('#trainskip').onclick=()=>{trainIdx++;paintSpk()};
$('#retrain').onclick=async()=>{if(!confirm('Delete your saved voice samples and start training again?'))return;trainIdx=0;await spkPost('/api/voice/speaker/clear');$('#trainmsg').textContent='Cleared. Record phrase 1.'};
$('#spkclear').onclick=async()=>{if(!confirm('Delete your voiceprint? Albert will answer anyone again.'))return;trainIdx=0;await spkPost('/api/voice/speaker/clear');$('#trainmsg').textContent='Voiceprint cleared.'};
$('#spkon').onchange=e=>spkPost('/api/voice/speaker/settings',{enabled:e.target.checked});
$('#spknoise').onchange=e=>spkPost('/api/voice/speaker/settings',{drop_noise:e.target.checked});
$('#spkthrset').onclick=()=>{const v=parseFloat($('#spkthr').value);if(isNaN(v))return;spkPost('/api/voice/speaker/settings',{threshold:v})};
$('#spkauto').onclick=()=>spkPost('/api/voice/speaker/settings',{threshold:'auto'});
$('#train').addEventListener('toggle',()=>{if($('#train').open)spkStatus()});
spkStatus();
$('#typed').onsubmit=e=>{e.preventDefault();const t=$('#text').value.trim();if(!t)return;$('#text').value='';
 if(pushWait&&!slackBusy){pushWait=false;send(null,t);return}   /* a typed answer to "Push?" */
 local(t)};
/* ---- Background play (2026-11-24, the user). The switch in the Player bar. On: the song is played as plain
   audio through an <audio> element (the server fetches it from YouTube with yt-dlp and keeps a cache), so it
   keeps playing while another Albert screen is open and when the tab is hidden, another app is in front or
   the phone is locked -- a YouTube video in a page is paused by the browser / YouTube when the page goes to
   the background. Lock-screen / notification controls (Media Session) work in either mode. Off (default,
   SCREEN_HOLD_PAUSES): the YouTube player, and the song is held while another screen is up. The choice is
   kept in localStorage.albertBgPlay. Two audio failures in a row fall back to the YouTube player. */
var bgBroken=false,audFail=0,msId='',msBound=false;
function bgOn(){if(bgBroken)return false;const v=localStorage.albertBgPlay;return v==null?!SCREEN_HOLD_PAUSES:v==='1'}
const AUD=(()=>{const a=document.createElement('audio');a.id='bgaud';a.preload='auto';a.setAttribute('playsinline','');
 document.body.appendChild(a);let st=-1;const E={el:a,isAud:true,last:null};
 const emit=d=>{st=d;ytState({data:d,target:E})};
 a.addEventListener('playing',()=>{audFail=0;emit(1);audPrefetch();msPos()});
 a.addEventListener('pause',()=>{if(!a.ended)emit(2)});
 a.addEventListener('ended',()=>emit(0));
 a.addEventListener('waiting',()=>{st=3});
 a.addEventListener('loadedmetadata',()=>msPos());
 a.addEventListener('error',()=>{if(!a.getAttribute('src')||yt!==E)return;audFail++;clog('bg_audio_error',{id:(E.last||{}).id,n:audFail});
  if(audFail>=2){bgBroken=true;audFail=0;$('#npbg').checked=false;$('#npsub').textContent='Background play could not fetch the audio \u2014 using the YouTube player.';
   E.stopVideo();yt=null;musicLoad();return}
  ytErr({data:'audio',target:E})});
 E.src=id=>'/api/voice/music/audio/'+encodeURIComponent(id)+(localStorage.albertToken?'?token='+encodeURIComponent(localStorage.albertToken):'');
 E._load=(x,play)=>{const id=typeof x==='string'?x:x.videoId,at=Math.max(0,Number(typeof x==='object'&&x.startSeconds)||0);
  E.last={id,at,play};st=play?3:5;a.src=E.src(id)+(at?'#t='+at:'');
  if(at){const seek=()=>{a.removeEventListener('loadedmetadata',seek);try{if(Math.abs(a.currentTime-at)>1)a.currentTime=at}catch(e){}};a.addEventListener('loadedmetadata',seek)}
  if(play){const pr=a.play();if(pr&&pr.catch)pr.catch(()=>{st=-1})}};
 E.loadVideoById=x=>E._load(x,true);E.cueVideoById=x=>E._load(x,false);
 E.playVideo=()=>{const pr=a.play();if(pr&&pr.catch)pr.catch(()=>{})};
 E.pauseVideo=()=>{try{a.pause()}catch(e){}};
 E.stopVideo=()=>{try{a.pause()}catch(e){}a.removeAttribute('src');try{a.load()}catch(e){}st=5;E.last=null};
 E.seekTo=t=>{try{a.currentTime=Math.max(0,Number(t)||0)}catch(e){}};
 E.setVolume=v=>{try{a.volume=Math.max(0,Math.min(1,(Number(v)||0)/100))}catch(e){}};
 E.getCurrentTime=()=>Number(a.currentTime)||0;
 E.getDuration=()=>Number(a.duration)||0;
 E.getPlayerState=()=>a.ended?0:(!a.paused?(a.readyState<3?3:1):(st===1||st===3?2:st));
 return E})();
/* The next song is fetched on the server while this one plays, so the gap between songs stays short. */
function audNextIndex(){const n=MUS.queue.length,rep=!!(MUS.playlist&&MUS.playlist.repeat);
 for(let k=1;k<=n;k++){const j=MUS.i+k;if(j>=n&&!rep)return -1;const x=MUS.queue[j%n];if(x&&x.id&&!x.missing&&!x.pending)return j%n}return -1}
function audPrefetch(){const k=audNextIndex();if(k<0||k===MUS.i)return;const id=MUS.queue[k].id;
 fetch(AUD.src(id)+(localStorage.albertToken?'&':'?')+'prefetch=1',{headers:hdr()}).catch(()=>{})}
function paintEngine(){const box=$('#ytbox'),it=MUS.queue[MUS.i],aud=yt?yt===AUD:bgOn();box.classList.toggle('aud',aud);
 box.style.backgroundImage=aud&&it&&it.thumb?'url("'+String(it.thumb).replace(/["\\]/g,'')+'")':''}
/* Flip engines mid-song: same song, same second, same play/pause. */
async function musicSwitchEngine(){paintEngine();if(!playerUp())return;
 const want=bgOn();if(yt&&(yt===AUD)===want)return;
 let at=0;try{at=yt?Math.floor(yt.getCurrentTime()||0):0}catch(e){}
 const old=yt,it=MUS.queue[MUS.i],play=MUS.status==='playing',gen=++musicLoadGen;
 const p=await ytEnsure();if(gen!==musicLoadGen)return;duckPaused=false;   /* yt is the new engine now: the old one's events are ignored */
 if(p===old){paintEngine();npPaint();clog('bg_switch',{on:want,at,play,same:true});return}   /* still the audio element: pause-on-hide follows bgOn() live */
 try{if(old){if(old===AUD)old.stopVideo();else old.pauseVideo()}}catch(e){}
 const go=play&&!hideResume;
 if(go)p.loadVideoById({videoId:it.id,startSeconds:at});else p.cueVideoById({videoId:it.id,startSeconds:at});
 try{p.setVolume(effVol())}catch(e){}paintEngine();npPaint();clog('bg_switch',{on:want,at,play:go})}
$('#npbg').checked=bgOn();   /* restore the last choice from localStorage.albertBgPlay */
$('#npbg').onchange=e=>{localStorage.albertBgPlay=e.target.checked?'1':'0';
 if(e.target.checked){bgBroken=false;ytSlow=false}else ytSlow=false;   /* off: try YouTube again; if it isn't there, stay on audio and pause when the app is hidden */
 musicSwitchEngine();musicOnShow();if(!e.target.checked&&document.hidden)musicOnHide()};
function musicOnHide(){if(bgOn()||!playerUp()||MUS.status!=='playing')return;   /* Background play off: pause when he leaves the app or locks the phone */
 hideResume=true;talkResume=false;MUS.status='paused';duckPaused=false;talkPaused=true;
 try{if(yt)yt.pauseVideo()}catch(e){}npPaint();musicReport('paused')}
function musicOnShow(){if(!hideResume)return;hideResume=false;
 if(bgOn()||!playerUp()||MUS.status!=='paused')return;
 talkPaused=false;MUS.status='playing';
 if(yt){try{yt.playVideo();yt.setVolume(effVol())}catch(e){}}else musicLoad();
 npPaint();musicReport('playing')}
document.addEventListener('visibilitychange',()=>{if(document.hidden)musicOnHide();else musicOnShow()});
window.addEventListener('pagehide',musicOnHide);
window.addEventListener('pageshow',()=>{if(!document.hidden)musicOnShow()});
/* Media Session: title on the lock screen / notification / Mac media keys, and its play, pause, next, back, stop. */
function msPaint(){if(!('mediaSession' in navigator))return;const ms=navigator.mediaSession,it=MUS.queue[MUS.i];msBind();
 if(!it||MUS.status==='stopped'){msId='';try{ms.metadata=null;ms.playbackState='none'}catch(e){}return}
 const key=MUS.i+'|'+it.id;
 if(key!==msId&&typeof MediaMetadata!=='undefined'){msId=key;try{ms.metadata=new MediaMetadata({title:it.title||'',artist:it.channel||it.album_artist||'',
  album:(MUS.playlist&&MUS.playlist.title)||it.album||'Albert',artwork:it.thumb?[{src:it.thumb,sizes:'480x360',type:'image/jpeg'}]:[]})}catch(e){}}
 try{ms.playbackState=MUS.status==='playing'?'playing':'paused'}catch(e){}
 paintEngine()}
function msPos(){try{if(yt===AUD&&navigator.mediaSession&&navigator.mediaSession.setPositionState){const d=AUD.getDuration();
 if(d&&isFinite(d))navigator.mediaSession.setPositionState({duration:d,position:Math.min(d,AUD.getCurrentTime()),playbackRate:1})}}catch(e){}}
function msBind(){if(msBound||!('mediaSession' in navigator))return;msBound=true;const ms=navigator.mediaSession;
 const on=(a,f)=>{try{ms.setActionHandler(a,f)}catch(e){}};
 on('play',()=>{if(MUS.status==='paused')$('#nppp').onclick()});
 on('pause',()=>{if(MUS.status==='playing')$('#nppp').onclick()});
 on('nexttrack',()=>musicAdvance());
 on('previoustrack',()=>musicBack());
 on('stop',()=>$('#npstop').onclick());
 on('seekto',d=>{if(yt===AUD&&d&&d.seekTime!=null){AUD.seekTo(d.seekTime);msPos()}})}
musicRestore();   /* the Player from before a real page change, if any */
</script></body></html>"""

MANIFEST = {"name": NAME, "short_name": NAME, "start_url": "/voice", "display": "standalone",
            "background_color": "#0f1a15", "theme_color": "#1d3b2f",
            "icons": [{"src": "/voice/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]}

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><rect width="128" height="128" rx="28" fill="#1d3b2f"/>
<text x="64" y="86" font-family="Georgia,serif" font-size="72" font-weight="700" text-anchor="middle" fill="#e9f1ec">A</text></svg>"""


SCREEN_DONE_PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8><title>Albert</title></head>
<body style="background:#0f1a15;color:#e9f1ec;font-family:sans-serif">
<script>try{if(window.parent&&window.parent!==window&&window.parent.albertScreenDone)window.parent.albertScreenDone()}catch(e){}</script>
<p>Back to Albert&hellip; <a href="/voice" target=_top style="color:#9fe0b8">Open Albert</a></p></body></html>"""


def _framed():
    """Albert's page asked for inside a frame: a screen opened over Albert (2026-11-24) has
    Exited back here. The page underneath closes the frame; never a second Albert."""
    return (request.headers.get("Sec-Fetch-Dest") or "").lower() in ("iframe", "frame")


@voice_bp.get("/voice")
def page():
    import slack_bridge
    if _framed():
        resp = Response(SCREEN_DONE_PAGE, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    # The browser aborts only after the server's Slack wait plus margin, so a
    # Grok reply (SLACK_WAIT_S, default 300) is not cut off. The mic stays
    # closed until that response is spoken (slackBusy in the page script).
    html = render_template_string(PAGE, name=NAME, greeting=GREETING, idle_ms=IDLE_S * 1000,
                                  preload=[speech_normalize.ensure_phrase(p) for p in (GREETING, PUSH_PROMPT, PUSH_NO_LINE)],
                                  silence_ms=SILENCE_MS, push_ms=PUSH_TIMEOUT_MS,
                                  note_silence_ms=NOTE_SILENCE_MS,
                                  speech_gap_s=tts_pace.BROWSER_GAP_S,
                                  slack_wait_ms=int((slack_bridge.WAIT_S + 180) * 1000),
                                  voice_controls=(_voice_edition() == "VL-4B"))
    # no-store: the page carries its whole script, so a cached copy would
    # miss new features after a restart (List notes, 2026-10-15).
    if "gzip" not in request.headers.get("Accept-Encoding", ""):
        resp = Response(html, mimetype="text/html")
    else:
        resp = Response(gzip.compress(html.encode()), mimetype="text/html")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@voice_bp.get("/voice/manifest.json")
def manifest():
    return jsonify(MANIFEST)


@voice_bp.get("/voice/icon.svg")
def icon():
    return Response(ICON, mimetype="image/svg+xml")


# ------------------------------------------------------------------ CLI (typed acceptance without Flask)
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=f"Talk to {NAME} by text (no server needed)")
    ap.add_argument("text", nargs="*")
    ap.add_argument("--session", default="cli")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    warm()
    if a.text:
        r = turn(a.session, " ".join(a.text))
        print(json.dumps(r, indent=2, default=str) if a.json else "\n".join(r["speech"]))
    else:
        print(f"{NAME} (typed). Ctrl-D to quit.")
        while True:
            try:
                line = input("> ").strip()
            except EOFError:
                break
            if line:
                r = turn(a.session, line)
                print(f"  [{r['route']} · {r['kind']} · {'verified' if r['verified'] else 'UNVERIFIED'} · {r['timings_ms']['total']} ms]")
                for s in r["speech"]:
                    print("  " + s)
