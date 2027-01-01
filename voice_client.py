#!/usr/bin/env python3
"""voice_client.py -- Albert's microphone and speaker for Linux, Mac and Windows.

One script, all three platforms (voice_spec.md Steps 6-7):

  push-to-talk   press Enter, speak, stop -- Silero VAD ends the capture
  dictation      "take a note ..." -- the server holds the draft and takes the
                 title, then the body; here that only shortens the pause
  wake word      openWakeWord model (--wake-model albert.onnx); hands-free
  follow-up      after Albert answers, 8 s of listening with no wake word
  half-duplex    the mic is ignored while Albert speaks (+300 ms)
  pipelining     sentence n+1 is synthesized while sentence n plays

Audio goes: mic -> STT (wyoming-faster-whisper) -> text -> POST /api/voice/turn
-> speech sentences -> TTS (wyoming-kokoro) -> speaker. All thinking is on the
server; this script never touches the database.

    python voice_client.py --server http://127.0.0.1:5001 --token $ALBERT_TOKEN
    python voice_client.py --server https://albert.example.ts.net --wake-model ~/voice/models/albert.onnx
    python voice_client.py --typed            # keyboard in, speaker out (no mic needed)

Linux needs: sudo apt install libportaudio2. Mac/Windows: sounddevice wheels include PortAudio.
Windows: see windows/Setup-Voice.ps1 and windows/Start-Voice.ps1.
Python deps: wyoming sounddevice numpy pysilero-vad httpx [openwakeword onnxruntime]
"""
import argparse
import asyncio
import json
import os
import socket
import sys
import time

import httpx
import numpy as np

import tts_pace

RATE = 16000
CHUNK = 512                       # samples per VAD frame (32 ms)
SILENCE_END_S = float(os.environ.get("ALBERT_SILENCE_S", "2.0"))   # end of speech; 1.0 cut questions off mid-sentence
MIN_SPEECH_S = 0.3
# Dictating a note: the pause is the delimiter between the title and the body,
# so end-of-speech is shorter while the server has a draft open (it says so
# with note_mode / note_silence_ms on every reply).
NOTE_SILENCE_S = float(os.environ.get("ALBERT_NOTE_SILENCE_S", "1.5"))
DICTATION_SILENCE_S = 20.0        # how long to wait for the next piece of a note
DICTATION_MAX_S = 60.0
FOLLOWUP_S = 8.0
NO_SPEECH_TIMEOUT_S = 8.0
POST_PLAY_GUARD_S = 0.3
IDLE_S = float(os.environ.get("ALBERT_IDLE_S", "120"))      # session mode: end after this long with no question
GREETING = os.environ.get("ALBERT_GREETING", "Yes sir, how can I help you?")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def _apply_keep(pcm, keep):
    """Join the voiceprint's kept sample ranges (16 kHz) with a short silence
    where someone else was cut out. Same gap the server uses."""
    x = np.frombuffer(pcm, dtype=np.int16)
    gap = np.zeros(int(0.15 * RATE), dtype=np.int16)
    parts = []
    for pair in keep:
        if not pair or len(pair) < 2:
            continue
        a, b = max(0, int(pair[0])), min(len(x), int(pair[1]))
        if b <= a:
            continue
        if parts:
            parts.append(gap)
        parts.append(x[a:b])
    if not parts:
        return pcm
    return np.concatenate(parts).tobytes()


# ------------------------------------------------------------------ wyoming clients
async def _stt(pcm, host, port):
    from wyoming.client import AsyncTcpClient
    from wyoming.asr import Transcribe, Transcript
    from wyoming.audio import AudioStart, AudioChunk, AudioStop
    fmt = dict(rate=RATE, width=2, channels=1)
    async with AsyncTcpClient(host, port) as c:
        await c.write_event(Transcribe(language="en").event())
        await c.write_event(AudioStart(**fmt).event())
        for i in range(0, len(pcm), 3200):
            await c.write_event(AudioChunk(audio=pcm[i:i + 3200], **fmt).event())
        await c.write_event(AudioStop().event())
        while True:
            ev = await c.read_event()
            if ev is None:
                raise RuntimeError("STT closed")
            if Transcript.is_type(ev.type):
                return Transcript.from_event(ev).text


async def _tts(text, host, port, voice):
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
    # Same edge trim the server applies (tts_pace): Kokoro's silent head and
    # tail, so the next sentence is not waiting out half a second of quiet.
    raw = tts_pace.trim_pcm(bytes(audio), rate, width, ch)
    return np.frombuffer(raw, dtype=np.int16), rate


# ------------------------------------------------------------------ the client
class Client:
    def __init__(self, a):
        self.a = a
        self.stt = a.stt.split(":"); self.stt = (self.stt[0], int(self.stt[1]))
        self.tts = a.tts.split(":"); self.tts = (self.tts[0], int(self.tts[1]))
        # Applies to the read between chunks, so it must outlast a synchronous
        # GrokSlack wait (SLACK_WAIT_S, default 300). ALBERT_HTTP_TIMEOUT overrides.
        # The mic is not captured again until this request returns.
        self.http = httpx.Client(
            base_url=a.server, headers={"X-Albert-Token": a.token or ""},
            timeout=float(os.environ.get("ALBERT_HTTP_TIMEOUT", "600")))
        self.muted_until = 0.0
        self.room = 0.008              # noise floor, so a fan or a far voice is not "you talking"
        self.sd = None
        self.vad = None
        self.wake = None
        self.enter = None                                     # queue of Enter presses (one stdin reader)
        self.last = None                                      # last server reply (end_session flag)
        self.note_on = False                                  # a note draft is open on the server
        self.note_silence = NOTE_SILENCE_S
        if not a.typed:
            import sounddevice as sd
            from pysilero_vad import SileroVoiceActivityDetector
            self.sd = sd
            self.vad = SileroVoiceActivityDetector()
            if a.wake_model:
                try:
                    from openwakeword.model import Model
                    self.wake = Model(wakeword_models=[a.wake_model], inference_framework="onnx")
                    log("wake word model loaded:", os.path.basename(a.wake_model))
                except Exception as e:                        # noqa: BLE001
                    log("wake word unavailable, push-to-talk only:", e)
        elif a.speak:
            import sounddevice as sd
            self.sd = sd

    # -- audio in ----------------------------------------------------------
    def _open_mic(self):
        return self.sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=CHUNK)

    def capture(self, stream, silence_end=SILENCE_END_S, no_speech_timeout=NO_SPEECH_TIMEOUT_S,
                already_speaking=False, stop_check=None):
        """Read until `silence_end` seconds of silence after speech. Returns
        int16 PCM bytes, or b'' if nobody spoke within the timeout (or
        `stop_check()` turned true -- the session's Enter key)."""
        buf, spoke, last_voice, t0 = [], already_speaking, time.time(), time.time()
        pre = []                                              # 300 ms of pre-roll
        while True:
            data, _ = stream.read(CHUNK)
            now = time.time()
            if stop_check and stop_check():
                return b""
            if now < self.muted_until:
                continue
            frame = bytes(data)
            prob = self.vad(frame)
            near = self._near(frame, prob)
            if prob >= 0.5 and near:
                if not spoke:
                    buf.extend(pre)
                spoke, last_voice = True, now
                buf.append(frame)
            else:
                if spoke:
                    buf.append(frame)
                    if now - last_voice >= silence_end:
                        break
                else:
                    pre.append(frame); pre = pre[-10:]
                    if now - t0 >= no_speech_timeout:
                        return b""
        pcm = b"".join(buf)
        return pcm if len(pcm) >= RATE * 2 * MIN_SPEECH_S else b""

    def _near(self, frame, prob):
        """True when this frame is louder than the room. Silero marks any
        voice; the level is what separates the person at the mic from talk
        across the room. The floor moves only while Silero hears silence, so
        the user's own voice does not become the new room."""
        x = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(x * x) + 1e-12))
        if prob < 0.5:
            self.room = self.room * 0.90 + rms * 0.10
        elif rms < self.room:
            self.room = rms
        self.room = max(0.004, self.room)
        return rms >= max(0.01, self.room * 2.6)

    def _start_enter_reader(self):
        """One thread reads stdin for the life of the process and queues each
        Enter. (One thread per wait left a stale reader that swallowed the
        next press after an idle timeout.)"""
        import queue
        import threading
        self.enter = queue.Queue()

        def reader():
            while True:
                try:
                    input()
                except EOFError:
                    return
                self.enter.put(time.time())
        threading.Thread(target=reader, daemon=True).start()

    def enter_pressed(self):
        """True if Enter was pressed since the last call (drains the queue)."""
        hit = False
        while self.enter is not None and not self.enter.empty():
            self.enter.get_nowait(); hit = True
        return hit

    def wait_for_wake(self, stream):
        """Block until the wake word fires or Enter is pressed."""
        self.enter_pressed()                                  # drop anything stale
        if self.wake:
            self.wake.reset()
        acc = np.zeros(0, dtype=np.int16)
        while not self.enter_pressed():
            data, _ = stream.read(CHUNK)
            if time.time() < self.muted_until or not self.wake:
                continue
            acc = np.concatenate([acc, np.frombuffer(bytes(data), dtype=np.int16)])
            while len(acc) >= 1280:
                scores = self.wake.predict(acc[:1280]); acc = acc[1280:]
                if max(scores.values()) >= self.a.wake_threshold:
                    self.beep(880)
                    return True
        return True

    # -- audio out ---------------------------------------------------------
    def play(self, pcm, rate):
        if self.sd is None or not self.a.speak:
            return
        self.sd.play(pcm, rate); self.sd.wait()
        self.muted_until = time.time() + POST_PLAY_GUARD_S

    def beep(self, freq=660, ms=90):
        if self.sd is None or not self.a.speak:
            return
        t = np.linspace(0, ms / 1000, int(RATE * ms / 1000), False)
        tone = (np.sin(2 * np.pi * freq * t) * 0.2 * 32767 * np.hanning(len(t))).astype(np.int16)
        self.play(tone, RATE)

    def speak(self, sentences):
        """Synthesize n+1 while n plays."""
        import concurrent.futures as cf
        if not sentences:
            return
        with cf.ThreadPoolExecutor(max_workers=1) as ex:
            nxt = ex.submit(asyncio.run, _tts(sentences[0], *self.tts, self.a.voice))
            for i, s in enumerate(sentences):
                try:
                    pcm, rate = nxt.result()
                except Exception as e:                        # noqa: BLE001
                    log("tts failed:", e); print("   ", s); continue
                if i + 1 < len(sentences):
                    nxt = ex.submit(asyncio.run, _tts(sentences[i + 1], *self.tts, self.a.voice))
                self.muted_until = time.time() + len(pcm) / rate + POST_PLAY_GUARD_S
                self.play(pcm, rate)

    # -- the turn ----------------------------------------------------------
    def speaker_gate(self, pcm):
        """Ask the server whether this clip is the user (voiceprint + voice
        activity, same check as the page). Not the user / only noise -> b''.
        When other people share the clip, `keep` is the sample ranges that
        are him; those are what gets transcribed. Server unreachable, or no
        voiceprint enrolled -> the clip goes through unchanged."""
        import io
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)
        try:
            r = self.http.post("/api/voice/speaker/check", timeout=20,
                               files={"audio": ("clip.wav", buf.getvalue(), "audio/wav")},
                               data={"source": f"client-{socket.gethostname()}"})
            if r.status_code != 200:
                return pcm
            j = r.json()
        except (httpx.HTTPError, ValueError):
            return pcm
        if not j.get("ok", True):
            log(f"(ignored: {j.get('reason')} score={j.get('score')} threshold={j.get('threshold')})")
            return b""
        keep = j.get("keep")
        if keep:
            pcm = _apply_keep(pcm, keep)
            log(f"(kept your voice, score={j.get('score')})")
        return pcm

    def transcribe(self, pcm):
        t = time.perf_counter()
        pcm = self.speaker_gate(pcm)                 # someone else, or just noise: no transcript
        if not pcm:
            return "", (time.perf_counter() - t) * 1000
        text = asyncio.run(_stt(pcm, *self.stt)).strip()
        return text, (time.perf_counter() - t) * 1000

    def turn(self, text, on_partial=None):
        """POST /api/voice/turn. A GrokSlack ask streams a holding line first;
        `on_partial` speaks it while this call stays open for the thread reply.
        The next subject is not captured until the caller returns."""
        t = time.perf_counter()
        final = None
        with self.http.stream("POST", "/api/voice/turn",
                              json={"session_id": self.a.session, "text": text}) as r:
            if r.status_code == 401:
                raise SystemExit("401: bad or missing --token (ALBERT_TOKEN)")
            r.raise_for_status()
            for line in r.iter_lines():
                if isinstance(line, bytes):
                    line = line.decode()
                if not line or not line.strip():
                    continue
                obj = json.loads(line)
                if obj.get("partial"):
                    if on_partial:
                        on_partial(obj)
                else:
                    final = obj
        if final is None:
            raise httpx.HTTPError("empty voice response")
        return final, (time.perf_counter() - t) * 1000

    def silence_end(self):
        """End-of-speech silence. Shorter mid-note: there, the pause is what
        separates the title from the body and what closes the body."""
        return self.note_silence if self.note_on else SILENCE_END_S

    def flush_note(self):
        """We are done listening while the server still holds a draft (Enter,
        the idle timeout, a closed follow-up window). Close it there rather
        than leave it to swallow the first thing said next time."""
        if not self.note_on:
            return
        self.note_on = False
        try:
            r, _ = self.turn("end note")
        except httpx.HTTPError as e:
            log("note not closed:", e); return
        log(f"note closed: {r.get('display_text', '')[:200]}")

    def one_exchange(self, stream, already_speaking=False, pcm=None):
        """Capture -> STT -> turn -> speak. Returns True if a turn happened.

        A dictated note is taken field by field by the server, which holds the
        draft and says so (note_mode). Nothing is merged or stripped here:
        "end note" has to reach the server for it to close the note."""
        if pcm is None:
            pcm = self.capture(stream, silence_end=self.silence_end(),
                               no_speech_timeout=DICTATION_SILENCE_S if self.note_on else NO_SPEECH_TIMEOUT_S,
                               already_speaking=already_speaking)
        if not pcm:
            return False
        text, stt_ms = self.transcribe(pcm)
        if not text:
            return False
        log(f"you: {text}")
        return self.respond(text, stt_ms)

    def respond(self, text, stt_ms=0.0):
        def on_partial(obj):
            speech = obj.get("speech") or []
            if not speech:
                return
            log("albert:", " ".join(speech)[:300])
            self.speak(speech)                         # mic is not capturing during this

        try:
            r, brain_ms = self.turn(text, on_partial=on_partial)
        except httpx.HTTPError as e:
            log("server error:", e); self.speak(["I couldn't reach the server."]); return True
        t = time.perf_counter()
        log(f"albert [{r.get('route')} · {r.get('kind')} · {'verified' if r.get('verified') else 'UNVERIFIED'}]: {r.get('display_text', '')[:300]}")
        speech = r.get("speech") or []
        first_audio_ms = None
        if speech:
            first_audio_ms = (time.perf_counter() - t) * 1000
            self.speak(speech)
        log(f"timings stt_ms={stt_ms:.0f} brain_ms={brain_ms:.0f} first_audio_ms={first_audio_ms or 0:.0f} server={json.dumps(r.get('timings_ms'))}")
        self.last = r
        self.note_on = bool(r.get("note_mode"))
        self.note_silence = (r.get("note_silence_ms") or 0) / 1000.0 or NOTE_SILENCE_S
        return True

    # -- main loops --------------------------------------------------------
    def run(self):
        if self.a.typed:
            return self.run_typed()
        self._start_enter_reader()
        how = "Say the wake word or press Enter" if self.wake else "Press Enter"
        if self.a.follow_up:
            log(f"Albert client. {how} to talk; {FOLLOWUP_S:.0f} s follow-up window. Ctrl-C quits.")
        else:
            log(f"Albert client. {how} to start a session; Enter again, 'that's all', or "
                f"{IDLE_S / 60:.0f} min of silence ends it. Ctrl-C quits.")
        with self._open_mic() as stream:
            while True:
                self.wait_for_wake(stream)
                if not self.a.follow_up:
                    self.run_session(stream)
                    continue
                if not self.wake:
                    self.beep(880)
                did = self.one_exchange(stream)
                # follow-up window: keep listening without the wake word
                while did:
                    wait = DICTATION_SILENCE_S if self.note_on else FOLLOWUP_S
                    log(f"(follow-up window {wait:.0f}s)")
                    pcm = self.capture(stream, silence_end=self.silence_end(), no_speech_timeout=wait)
                    if not pcm:
                        self.beep(440, 60); break
                    text, stt_ms = self.transcribe(pcm)
                    if not text:
                        break
                    log(f"you: {text}")
                    did = self.respond(text, stt_ms)
                self.flush_note()      # back to the wake word: leave no draft open

    def run_session(self, stream):
        """Toggle mode. Greet once, then take turns through any pause until
        Enter, a goodbye phrase (the server answers it with end_session), or
        IDLE_S with no question. No cue between turns."""
        log("session on")
        self.speak([GREETING])
        self.enter_pressed()                                  # the Enter that started us
        # The next capture starts only after one_exchange returns, so a GrokSlack
        # wait (holding line, then the answer) is not interrupted by a new subject.
        while True:
            pcm = self.capture(stream, silence_end=self.silence_end(),
                               no_speech_timeout=IDLE_S, stop_check=self.enter_pressed)
            if not pcm:
                log(f"session ended (Enter, or {IDLE_S / 60:.0f} min without a question)")
                self.flush_note()
                self.beep(440, 60)
                return
            self.last = None
            self.one_exchange(stream, pcm=pcm)
            if self.last and self.last.get("end_session"):
                log("session ended (goodbye)")
                self.note_on = False              # the server closed the draft with the farewell
                return

    def run_typed(self):
        eof = "Ctrl-Z then Enter" if os.name == "nt" else "Ctrl-D"
        log(f"Albert client (typed). {eof} quits." + (" Replies are spoken." if self.a.speak else ""))
        while True:
            try:
                text = input("> ").strip()
            except EOFError:
                print(); return
            if text:
                self.respond(text)


def main():
    ap = argparse.ArgumentParser(description="Albert voice client (Linux / Mac / Windows)")
    ap.add_argument("--server", default=os.environ.get("ALBERT_SERVER", "http://127.0.0.1:5001"))
    ap.add_argument("--token", default=os.environ.get("ALBERT_TOKEN", ""))
    ap.add_argument("--stt", default=os.environ.get("ALBERT_STT", "127.0.0.1:10300"), help="host:port")
    ap.add_argument("--tts", default=os.environ.get("ALBERT_TTS", "127.0.0.1:10200"), help="host:port")
    ap.add_argument("--voice", default=os.environ.get("ALBERT_VOICE", "bm_george"))
    ap.add_argument("--session", default=os.environ.get("ALBERT_SESSION", f"client-{socket.gethostname()}"))
    ap.add_argument("--wake-model", default=os.environ.get("ALBERT_WAKE_MODEL", ""), help="openWakeWord .onnx; omit for push-to-talk")
    ap.add_argument("--wake-threshold", type=float, default=0.5)
    ap.add_argument("--typed", action="store_true", help="keyboard in instead of mic")
    ap.add_argument("--follow-up", action="store_true",
                    help="old behaviour: one turn per Enter plus an 8 s follow-up window (default is a toggled session)")
    ap.add_argument("--no-speak", dest="speak", action="store_false", help="print replies, don't play them")
    a = ap.parse_args()
    if a.wake_model:
        a.wake_model = os.path.expanduser(a.wake_model)
        if not os.path.exists(a.wake_model):
            log("wake model not found, push-to-talk only:", a.wake_model); a.wake_model = ""
    try:
        Client(a).run()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    sys.exit(main())
