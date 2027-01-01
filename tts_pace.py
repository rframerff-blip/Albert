"""Albert's speaking cadence.

Kokoro (bm_george at speed 1.0) leaves about 260 ms of silence before the
first word of every clip and about 450-550 ms after the last. The browser
speaks one sentence per clip, so those edges stacked into roughly a second
of dead air between sentences, on top of a 250 ms pad synthesize() used to
append. This module trims the edges and names the gaps that remain.

The speak *rate* is Kokoro's --speed flag on albert-tts (ALBERT_TTS_SPEED in
voice/systemd/albert-tts.service). TTS_SPEED_DEFAULT is that same number so a
test can keep the unit file and this module in agreement. It is not sent on
the Wyoming request; the running TTS process is what actually speaks faster.

Waiting for the model to think is a different delay and is not handled here.
"""
import os

# Brisk, still clear. 1.0 is Kokoro's own default; past ~1.3 it sounds rushed.
TTS_SPEED_DEFAULT = 1.15

# Silence kept on each side of a trimmed clip so a consonant is not clipped.
EDGE_PAD_S = float(os.environ.get("ALBERT_TTS_EDGE_PAD_S", "0.04"))
# int16 amplitude. Kokoro's dead air sits at 0-3; speech jumps past this.
SILENCE_THRESHOLD = int(os.environ.get("ALBERT_TTS_SILENCE_THRESHOLD", "80"))
# Extra silence between sentences packed into one WAV. Not added after the
# last sentence, and not added to a one-sentence clip (the browser's case).
SENTENCE_GAP_S = float(os.environ.get("ALBERT_SENTENCE_GAP_S", "0.06"))
# Gap the browser schedules between clips once the edges are already trimmed.
BROWSER_GAP_S = float(os.environ.get("ALBERT_BROWSER_GAP_S", "0.05"))


def trim_pcm(pcm, rate, width=2, channels=1, pad_s=None, threshold=None):
    """Drop leading and trailing near-silence. Internal pauses (a comma, a
    breath) stay. Returns the original bytes when there is nothing to trim
    or the format is not 16-bit PCM."""
    if not pcm or not rate or width != 2 or channels < 1:
        return pcm
    pad_s = EDGE_PAD_S if pad_s is None else pad_s
    threshold = SILENCE_THRESHOLD if threshold is None else threshold
    import numpy as np
    x = np.frombuffer(pcm, dtype=np.int16)
    if channels > 1:
        if len(x) % channels:
            return pcm
        frames = np.abs(x.reshape(-1, channels)).max(axis=1)
    else:
        frames = np.abs(x)
    hot = np.flatnonzero(frames > threshold)
    if hot.size == 0:
        return pcm
    pad = max(0, int(pad_s * rate))
    start = max(0, int(hot[0]) - pad)
    end = min(int(frames.shape[0]), int(hot[-1]) + 1 + pad)
    if start == 0 and end == frames.shape[0]:
        return pcm
    if channels > 1:
        y = x.reshape(-1, channels)[start:end].reshape(-1)
    else:
        y = x[start:end]
    return np.ascontiguousarray(y).tobytes()


def silence(seconds, rate, width, channels):
    n = int(max(0.0, seconds) * rate) * channels * width
    return b"\x00" * n


def join_pcm(parts, rate, width, channels, gap_s):
    """Concatenate clips. `gap_s` of silence goes between them, never after
    the last and never when there is only one."""
    parts = [p for p in parts if p]
    if not parts:
        return b""
    if len(parts) == 1 or gap_s <= 0:
        return b"".join(parts)
    gap = silence(gap_s, rate, width, channels)
    out = bytearray()
    for i, p in enumerate(parts):
        if i:
            out += gap
        out += p
    return bytes(out)
