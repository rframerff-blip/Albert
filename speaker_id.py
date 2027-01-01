"""speaker_id.py -- Albert listens to the user only.

Three local checks on every spoken turn, before speech-to-text:

  1. Voice activity (Silero VAD, pysilero-vad): clips with almost no speech --
     a door, the fan, a cough -- are dropped.
  2. Speaker verification (WeSpeaker ResNet34-LM, VoxCeleb-trained, run as
     ONNX on the CPU): the speech in the clip is embedded and compared (cosine)
     with the user's voiceprint, the average of their enrollment samples.
  3. When the room is mixed -- the user plus someone else, or the user after the TV --
     the whole-clip score is pulled down and used to be rejected. The clip is
     scored again in short windows. Windows that match him are kept; windows
     that are clearly someone else are cut out before transcription. A clip
     that never matches him is ignored, like a cough.

With no voiceprint enrolled (or the check switched off) every clip passes, as
before. Nothing leaves this computer. The voiceprint, settings and enrollment
WAVs live in ~/voice/speaker/ (outside the git repo); every decision is logged
with its score to ~/voice/speaker/scores.jsonl for tuning.
"""
import datetime
import io
import json
import os
import threading
import time
import wave

import numpy as np

MODEL_ID = "wespeaker-voxceleb-resnet34-LM"
MODEL_PATH = os.path.expanduser(os.environ.get(
    "ALBERT_SPK_MODEL", "~/voice/models/wespeaker_voxceleb_resnet34_LM.onnx"))   # from HF Wespeaker/wespeaker-voxceleb-resnet34-LM
HOME = os.path.expanduser(os.environ.get("ALBERT_SPK_DIR", "~/voice/speaker"))
PRINT = os.path.join(HOME, "voiceprint.json")
SAMPLES = os.path.join(HOME, "samples")
COHORT = os.path.join(HOME, "cohort.npy")          # other people's voices, for tuning the threshold
SCORES = os.path.join(HOME, "scores.jsonl")
RATE = 16000

DEFAULT_THRESHOLD = 0.50        # used until enrollment tunes one (cosine; strangers ~0.2-0.45, same person ~0.7-0.9)
MIN_ENROLL_SPEECH_S = 1.0       # an enrollment sample needs at least this much speech
MIN_SPEECH_S = 0.25             # below this the clip is noise, not a question
MAX_SAMPLES = 20
VAD_ON = 0.5                    # Silero speech probability
# A noisy room mixes other people into the same recording. One embedding of
# the whole clip then scores like a stranger (measured: the user alone ~0.75,
# the user with another voice in the gaps ~0.35) even though his own stretches
# still score above the threshold. Windows find those stretches.
WIN_S = 2.0
HOP_S = 1.0
MAX_WINDOWS = 24
MIN_WIN_SPEECH_S = 0.50         # a window with less speech is an edge, not a voice
OTHER_MARGIN = 0.10             # this far under the threshold, and long enough, is someone else
OTHER_MIN_SPEECH_S = 0.90
OTHER_GAP = 0.15                # best-vs-other gap before a passing clip is trimmed
SPLICE_PAD_S = 0.12             # keep a little audio around a kept window so words aren't clipped
SPLICE_GAP_S = 0.15             # silence inserted where someone else was removed

PHRASES = [
    "Albert, what's on my calendar today?",
    "Make a note: call the pharmacy about the refill tomorrow morning.",
    "What drugs do I need to order this week?",
    "Use local: when was my last blood test?",
    "Ask Grok what the weather will be like in Manila on Saturday.",
    "Albert, read me the latest purchasing replies.",
    "Remind me to take my evening medication at nine o'clock.",
    "That's all for now, thank you Albert.",
]

_lock = threading.Lock()
_model = None                   # (feature_extractor, model)
_vad_lock = threading.Lock()
_vad = None


# ------------------------------------------------------------------ audio
def pcm_to_float(pcm16k):
    return np.frombuffer(pcm16k, dtype=np.int16).astype(np.float32) / 32768.0


def wav_bytes(pcm16k):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm16k)
    return buf.getvalue()


def speech_mask(pcm16k):
    """Per-512-sample-frame Silero speech flags (with a little padding)."""
    global _vad
    from pysilero_vad import SileroVoiceActivityDetector
    with _vad_lock:
        if _vad is None:
            _vad = SileroVoiceActivityDetector()
        _vad.reset()
        step = _vad.chunk_bytes()
        probs = []
        for i in range(0, len(pcm16k) - step + 1, step):
            probs.append(_vad(pcm16k[i:i + step]))
    on = np.array(probs) >= VAD_ON
    if on.any():                                  # 3 frames (~100 ms) of padding each side
        pad = np.convolve(on.astype(int), np.ones(7, dtype=int), mode="same") > 0
        on = pad
    return on, 512


def speech_only(pcm16k):
    """(float32 speech-only audio, seconds of speech)."""
    x = pcm_to_float(pcm16k)
    on, step = speech_mask(pcm16k)
    if not len(on):
        return x[:0], 0.0
    keep = np.repeat(on, step)
    x = x[:len(keep)][keep[:len(x)]]
    return x, len(x) / RATE


# ------------------------------------------------------------------ model
def _mel_banks(n_mels=80, n_fft=512, sr=RATE, lo=20.0):
    mel = lambda f: 1127.0 * np.log(1.0 + f / 700.0)                # noqa: E731
    nb = n_fft // 2
    fft_mel = mel(np.arange(nb) * sr / n_fft)
    ml, mh = mel(lo), mel(sr / 2)
    d = (mh - ml) / (n_mels + 1)
    banks = np.zeros((n_mels, nb + 1))
    for m in range(n_mels):
        left, c, r = ml + m * d, ml + (m + 1) * d, ml + (m + 2) * d
        banks[m, :nb] = np.maximum(0, np.minimum((fft_mel - left) / (c - left), (r - fft_mel) / (r - c)))
    return banks


_BANKS = _mel_banks()


def fbank(x):
    """80-bin Kaldi-style log mel filterbank (25 ms / 10 ms, hamming, pre-emphasis
    0.97, DC removed, no dither) with mean normalisation -- what WeSpeaker was
    trained on (torchaudio.compliance.kaldi.fbank), in numpy."""
    x = np.asarray(x, dtype=np.float64) * 32768.0
    fl, fs = 400, 160
    if len(x) < fl:
        x = np.pad(x, (0, fl - len(x)))
    n = 1 + (len(x) - fl) // fs
    fr = x[np.arange(fl)[None, :] + fs * np.arange(n)[:, None]]
    fr = fr - fr.mean(axis=1, keepdims=True)
    fr = np.concatenate([fr[:, :1] * 0.03, fr[:, 1:] - 0.97 * fr[:, :-1]], axis=1)
    fr = fr * np.hamming(fl)[None, :]
    m = np.log(np.maximum((np.abs(np.fft.rfft(fr, n=512, axis=1)) ** 2) @ _BANKS.T, np.finfo(np.float32).eps))
    return (m - m.mean(axis=0, keepdims=True)).astype(np.float32)


def _load():
    global _model
    with _lock:
        if _model is None:
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = int(os.environ.get("ALBERT_SPK_THREADS", "6"))
            _model = ort.InferenceSession(MODEL_PATH, so, providers=["CPUExecutionProvider"])
    return _model


def warm():
    """Load the model and VAD in the background so the first turn is quick."""
    def go():
        try:
            _load(); speech_mask(b"\0" * 2048)
        except Exception:                          # noqa: BLE001
            pass
    threading.Thread(target=go, name="speaker-warm", daemon=True).start()


def embed(x):
    """float32 16 kHz audio -> unit 256-d speaker embedding."""
    s = _load()
    feats = fbank(x)[None]
    with _lock:
        e = s.run(None, {"feats": feats})[0][0]
    return e / (np.linalg.norm(e) + 1e-9)


# ------------------------------------------------------------------ voiceprint store
def _read():
    try:
        with open(PRINT) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {"samples": [], "enabled": True, "threshold": None, "drop_noise": True}
    if d.get("samples") and d.get("model") != MODEL_ID:
        d = _reembed(d)                  # model changed: rebuild the voiceprint from the saved WAVs
    return d


def _reembed(d):
    keep = []
    for s in d["samples"]:
        try:
            with wave.open(os.path.join(SAMPLES, s["id"] + ".wav")) as w:
                x, _ = speech_only(w.readframes(w.getnframes()))
            s["emb"] = [round(float(v), 6) for v in embed(x)]
            keep.append(s)
        except Exception:                          # noqa: BLE001
            pass
    d["samples"], d["model"] = keep, MODEL_ID
    _write(_tune(d))
    return d


def _write(d):
    os.makedirs(HOME, exist_ok=True)
    tmp = PRINT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, PRINT)
    try:
        os.chmod(PRINT, 0o600)
    except OSError:
        pass


def enrolled(d=None):
    d = d or _read()
    return len(d.get("samples") or []) >= 3


def _centroid(embs):
    c = np.mean(np.array(embs), axis=0)
    return c / (np.linalg.norm(c) + 1e-9)


def _tune(d):
    """Pick the threshold from the samples: each sample scored against the
    others (leave-one-out) shows how the user scores; other people's voices
    (cohort) show how strangers score. Sit between, leaning toward the user
    passing."""
    embs = [np.array(s["emb"]) for s in d["samples"]]
    if len(embs) < 3:
        d["auto_threshold"] = None; d["loo"] = []; return d
    loo = [float(np.dot(e, _centroid(embs[:i] + embs[i + 1:]))) for i, e in enumerate(embs)]
    # Tested on LibriSpeech (12 targets, 40 voices): strangers topped out at
    # 0.51, the same person never fell below 0.65. A live mic scores the user a
    # bit lower than their enrollment and a person in the room a bit higher than
    # an audiobook, hence the margins.
    imp_hi = None
    if os.path.exists(COHORT):
        coh = np.load(COHORT)
        if coh.shape[1] == len(embs[0]):
            imp_hi = float(np.max(coh @ _centroid(embs)))
    thr = DEFAULT_THRESHOLD if imp_hi is None else max(DEFAULT_THRESHOLD, imp_hi + 0.08)
    thr = min(thr, min(loo) - 0.15)                 # the user's own weakest sample still clears it
    d["auto_threshold"] = round(float(min(max(thr, 0.40), 0.65)), 3)
    d["loo"] = [round(v, 3) for v in loo]
    d["cohort_max"] = None if imp_hi is None else round(imp_hi, 3)
    return d


def status():
    d = _read()
    thr = threshold(d)
    return {
        "samples": len(d.get("samples") or []), "enrolled": enrolled(d),
        "enabled": bool(d.get("enabled", True)), "drop_noise": bool(d.get("drop_noise", True)),
        "threshold": thr, "threshold_manual": d.get("threshold"),
        "auto_threshold": d.get("auto_threshold"), "loo": d.get("loo") or [],
        "cohort_max": d.get("cohort_max"), "phrases": PHRASES, "model": MODEL_ID,
        "model_ready": os.path.exists(MODEL_PATH),
        "model_loaded": _model is not None,
    }


def threshold(d=None):
    d = d or _read()
    if d.get("threshold") is not None:
        return float(d["threshold"])
    if d.get("auto_threshold") is not None:
        return float(d["auto_threshold"])
    return DEFAULT_THRESHOLD


def enroll(pcm16k):
    """Add one sample. Returns (ok, message, status)."""
    x, speech_s = speech_only(pcm16k)
    if speech_s < MIN_ENROLL_SPEECH_S:
        return False, f"Only {speech_s:.1f} s of speech heard; read the whole phrase a little louder.", status()
    e = embed(x)
    d = _read()
    sid = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    os.makedirs(SAMPLES, exist_ok=True)
    with open(os.path.join(SAMPLES, sid + ".wav"), "wb") as f:
        f.write(wav_bytes(pcm16k))
    d.setdefault("samples", []).append({"id": sid, "speech_s": round(speech_s, 2), "emb": [round(float(v), 6) for v in e]})
    d["samples"] = d["samples"][-MAX_SAMPLES:]
    d["model"] = MODEL_ID
    _write(_tune(d))
    msg = f"Saved ({speech_s:.1f} s of speech)."
    if len(d["samples"]) >= 2:
        others = [np.array(s["emb"]) for s in d["samples"][:-1]]
        msg += f" Matches your other samples at {float(np.dot(e, _centroid(others))):.2f}."
    return True, msg, status()


def clear():
    d = _read()
    for s in d.get("samples") or []:
        try:
            os.remove(os.path.join(SAMPLES, s["id"] + ".wav"))
        except OSError:
            pass
    d.update({"samples": [], "auto_threshold": None, "loo": [], "cohort_max": None})
    _write(d)
    return status()


def settings(enabled=None, threshold_value="keep", drop_noise=None):
    d = _read()
    if enabled is not None:
        d["enabled"] = bool(enabled)
    if drop_noise is not None:
        d["drop_noise"] = bool(drop_noise)
    if threshold_value != "keep":
        d["threshold"] = None if threshold_value in (None, "", "auto") else round(min(max(float(threshold_value), 0.3), 0.99), 3)
    _write(d)
    return status()


# ------------------------------------------------------------------ the check
def _log(rec):
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(SCORES, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _window_grid(n_frames, step):
    """(window length, hop) in frames. Long clips widen both so every moment
    is still covered, without embedding more than MAX_WINDOWS slices."""
    dur = n_frames * step / RATE
    win_s, hop_s = WIN_S, HOP_S
    n = 1 if dur <= win_s else int((dur - win_s) / hop_s) + 1
    if n > MAX_WINDOWS:
        hop_s = (dur - win_s) / max(1, MAX_WINDOWS - 1)
        if hop_s > win_s * 0.75:
            win_s = hop_s / 0.75
    win_f = max(1, int(round(win_s * RATE / step)))
    hop_f = max(1, int(round(hop_s * RATE / step)))
    return min(win_f, n_frames), hop_f


def _candidate_windows(pcm16k, on, step):
    """Slices with enough speech to score. Each is {a, b, speech, speech_s}
    in samples of the original clip (a/b) and float32 speech-only audio."""
    x = pcm_to_float(pcm16k)
    n_frames = len(on)
    if n_frames == 0:
        return []
    win_f, hop_f = _window_grid(n_frames, step)
    starts = list(range(0, max(1, n_frames - win_f + 1), hop_f))
    last = max(0, n_frames - win_f)
    if not starts or starts[-1] != last:
        starts.append(last)
    wins = []
    for i in starts:
        sl = on[i:i + win_f]
        speech_s = float(np.sum(sl)) * step / RATE
        if speech_s < MIN_WIN_SPEECH_S:
            continue
        a = int(i * step)
        b = int(min(len(x), (i + win_f) * step))
        seg = x[a:b]
        keep = np.repeat(sl, step)[:len(seg)]
        speech = np.ascontiguousarray(seg[keep])
        if len(speech) < int(MIN_WIN_SPEECH_S * RATE):
            continue
        wins.append({"a": a, "b": b, "speech": speech, "speech_s": speech_s})
    return wins


def _score_windows(wins, ref):
    for w in wins:
        w["score"] = float(np.dot(embed(w.pop("speech")), ref))
    return wins


def _covered_speech_s(wins, predicate, on, step, n_samples):
    """Seconds of VAD speech that fall inside windows matching predicate."""
    if not wins or not len(on):
        return 0.0
    mask = np.zeros(n_samples, dtype=bool)
    for w in wins:
        if predicate(w):
            mask[w["a"]:min(n_samples, w["b"])] = True
    speech = np.repeat(on, step)
    n = min(len(mask), len(speech))
    if n <= 0:
        return 0.0
    return float(np.count_nonzero(mask[:n] & speech[:n])) / RATE


def _policy(full_score, best, matched_s, other_s, other_hi, threshold):
    """How to treat a clip that already has a voiceprint score.

    'pass'   — the whole clip is him; transcribe it as recorded.
    'strip'  — he is in it, and so is somebody else; cut them out.
    'rescue' — the mixture failed, but his own stretches pass; keep those.
    'reject' — nobody in the clip cleared the voiceprint.
    """
    good = best is not None and best >= threshold and matched_s >= MIN_SPEECH_S
    mixed = (good and other_s >= OTHER_MIN_SPEECH_S and other_hi is not None
             and best - other_hi >= OTHER_GAP)
    if full_score is not None and full_score >= threshold and mixed:
        return "strip"
    if full_score is not None and full_score >= threshold:
        return "pass"
    if good:
        return "rescue"
    return "reject"


def _dilate(mask, pad):
    """Extend each kept run by `pad` samples. A full-convolution kernel of
    this width is far too slow on a multi-second clip."""
    if pad <= 0 or not mask.any():
        return mask
    pad = int(pad)
    idx = np.flatnonzero(mask)
    breaks = np.flatnonzero(np.diff(idx) > 1)
    starts = np.concatenate(([idx[0]], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], [idx[-1]])) + 1
    out = np.zeros(len(mask), dtype=bool)
    for a, b in zip(starts, ends):
        out[max(0, int(a) - pad):min(len(mask), int(b) + pad)] = True
    return out


def _splice(pcm16k, mask):
    """Keep the True stretches of mask (padded slightly) and join them with a
    short silence. Returns (pcm, spans) or (original, None) when almost the
    whole clip would be kept — splicing then only damages the recording."""
    x = np.frombuffer(pcm16k, dtype=np.int16)
    if len(mask) < len(x):
        mask = np.pad(mask, (0, len(x) - len(mask)))
    mask = _dilate(mask[:len(x)], int(SPLICE_PAD_S * RATE))
    if not mask.any() or float(np.count_nonzero(mask)) >= 0.92 * len(x):
        return pcm16k, None
    idx = np.flatnonzero(mask)
    breaks = np.flatnonzero(np.diff(idx) > 1)
    starts = np.concatenate(([idx[0]], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], [idx[-1]])) + 1
    spans, gap_n = [], int(SPLICE_GAP_S * RATE)
    for a, b in zip(starts, ends):
        a, b = int(a), int(b)
        if spans and a <= spans[-1][1] + gap_n:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    gap = np.zeros(gap_n, dtype=np.int16)
    parts = []
    for i, (a, b) in enumerate(spans):
        if i:
            parts.append(gap)
        parts.append(x[a:b])
    return np.concatenate(parts).tobytes(), spans


def _keep_mask(n, wins, predicate):
    mask = np.zeros(n, dtype=bool)
    for w in wins:
        if predicate(w):
            mask[w["a"]:min(n, w["b"])] = True
    return mask


def focus(pcm16k, source="page", log=True):
    """Decide whether a clip goes on to speech-to-text, and return the audio
    to transcribe.

    Returns (rec, pcm). rec is {"ok", "reason": "pass"|"not_you"|"no_speech"|
    "off"|"unenrolled"|"error", "score", "threshold", "speech_s", "ms", ...}.
    pcm is the original recording, or only the stretches that match the
    voiceprint when other people share it. Any unexpected failure passes the
    original clip (Albert keeps working as before)."""
    t0 = time.perf_counter()
    d = _read()
    on = bool(d.get("enabled", True)) and enrolled(d)
    drop_noise = bool(d.get("drop_noise", True))
    rec = {"ok": True, "reason": "off" if enrolled(d) else "unenrolled", "score": None,
           "threshold": threshold(d) if on else None, "speech_s": None,
           "gated": False}
    pcm_out = pcm16k
    if not on and not drop_noise:
        rec["ms"] = round((time.perf_counter() - t0) * 1000)
        if log:
            _log({"at": datetime.datetime.now().isoformat(timespec="seconds"), "source": source,
                  "clip_s": round(len(pcm16k) / 2 / RATE, 2), **rec})
        return rec, pcm_out
    try:
        on_frames, step = speech_mask(pcm16k)
        x = pcm_to_float(pcm16k)
        frame_keep = np.repeat(on_frames, step) if len(on_frames) else np.zeros(0, dtype=bool)
        speech = x[:len(frame_keep)][frame_keep[:len(x)]] if len(frame_keep) else x[:0]
        speech = np.ascontiguousarray(speech, dtype=np.float32)
        speech_s = len(speech) / RATE
        rec["speech_s"] = round(speech_s, 2)
        if drop_noise and speech_s < MIN_SPEECH_S:
            rec.update(ok=False, reason="no_speech")
        elif on:
            ref = _centroid([np.array(s["emb"]) for s in d["samples"]])
            full = float(np.dot(embed(speech), ref))
            thr = rec["threshold"]
            wins = _score_windows(_candidate_windows(pcm16k, on_frames, step), ref)
            n = len(x)
            best = max((w["score"] for w in wins), default=None)
            matched_s = _covered_speech_s(wins, lambda w: w["score"] >= thr, on_frames, step, n)
            # A short edge of his own voice scores low (a 0.6 s scrap is not a
            # second speaker). Only a long, clearly-low window counts as someone else.
            other = [w for w in wins
                     if w["score"] < thr - OTHER_MARGIN and w["speech_s"] >= OTHER_MIN_SPEECH_S]
            other_s = 0.0
            if other:
                other_only = _keep_mask(n, other, lambda w: True)
                kept_w = _keep_mask(n, wins, lambda w: w["score"] >= thr - OTHER_MARGIN)
                speech_m = np.zeros(n, dtype=bool)
                speech_m[:min(n, len(frame_keep))] = frame_keep[:n]
                other_s = float(np.count_nonzero(other_only & ~kept_w & speech_m)) / RATE
            other_hi = max((w["score"] for w in other), default=None)
            action = _policy(full, best, matched_s, other_s, other_hi, thr)
            rec.update(full=round(full, 3), best=None if best is None else round(best, 3),
                       matched_s=round(matched_s, 2), n_win=len(wins))
            if action == "reject":
                rec.update(score=round(full, 3), ok=False, reason="not_you")
            elif action == "pass":
                rec.update(score=round(full, 3), ok=True, reason="pass")
            else:
                # rescue: only his windows. strip: his windows and anything that
                # is not clearly someone else (a borderline scrap stays).
                floor = thr if action == "rescue" else thr - OTHER_MARGIN
                mask = _keep_mask(n, wins, lambda w, floor=floor: w["score"] >= floor)
                pcm_out, spans = _splice(pcm16k, mask)
                good_scores = [w["score"] for w in wins if w["score"] >= thr]
                shown = float(np.mean(good_scores)) if good_scores else full
                if spans is None:
                    rec.update(score=round(shown, 3), ok=True, reason="pass")
                    pcm_out = pcm16k
                else:
                    kept_s = sum(b - a for a, b in spans) / RATE
                    if kept_s < MIN_SPEECH_S:
                        rec.update(score=round(full, 3), ok=False, reason="not_you")
                        pcm_out = pcm16k
                    else:
                        rec.update(score=round(shown, 3), ok=True, reason="pass",
                                   gated=True, keep=spans)
    except Exception as e:                         # noqa: BLE001
        rec.update(ok=True, reason="error", error=str(e)[:200], gated=False)
        pcm_out = pcm16k
    rec["ms"] = round((time.perf_counter() - t0) * 1000)
    if log:
        logged = {k: v for k, v in rec.items() if k != "keep"}
        _log({"at": datetime.datetime.now().isoformat(timespec="seconds"), "source": source,
              "clip_s": round(len(pcm16k) / 2 / RATE, 2), **logged})
    return rec, pcm_out


def check(pcm16k, source="page"):
    """Decide whether a clip goes on to speech-to-text. Same record as
    focus(), without the audio. Clients that transcribe locally use `keep`
    (sample ranges at 16 kHz) to drop everyone else first."""
    rec, _pcm = focus(pcm16k, source=source)
    return rec
