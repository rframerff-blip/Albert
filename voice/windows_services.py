"""Foreground Windows equivalent of voice/systemd. Called by Start-Voice.ps1.

Use argv lists, not PowerShell command strings: the model paths and vocabulary
can contain spaces, quotes and other shell metacharacters.
"""
import argparse
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time


def vocabulary(root):
    if "ALBERT_STT_PROMPT" in os.environ:
        return os.environ["ALBERT_STT_PROMPT"]
    try:
        text = (root / "vocab.env").read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    # Parse the single shlex.quote assignment produced by vocab_bias.py.
    entries = shlex.split(text, comments=True)
    if not entries:
        return ""
    if len(entries) != 1 or not entries[0].startswith("ALBERT_STT_PROMPT="):
        raise ValueError("Invalid vocab.env; regenerate with voice/vocab_bias.py or remove it.")
    return entries[0].partition("=")[2]


def commands(root, fast):
    stt = str(root / "venvs/stt/Scripts/python.exe")
    tts = str(root / "venvs/tts/Scripts/python.exe")
    whisper = str(root / "models/whisper")
    kokoro = str(root / "models/kokoro")

    def endpoint(name, default, directory):
        port = int(os.environ.get(f"ALBERT_{name}_PORT", default))
        if not 1 <= port <= 65535:
            raise ValueError(f"Invalid ALBERT_{name}_PORT")
        return ["--uri", f"tcp://127.0.0.1:{port}", "--data-dir", directory, "--download-dir", directory]

    asr = [stt, "-m", "wyoming_faster_whisper", "--language", "en", "--compute-type", "int8"]
    servers = {
        "STT": [*asr, "--model", "Systran/faster-whisper-medium.en", "--beam-size", "5",
                *endpoint("STT", 10300, whisper)],
        "TTS": [tts, str(Path(__file__).with_name("windows_kokoro.py")), "--voice", os.environ.get("ALBERT_VOICE", "bm_george"),
                "--streaming", "--device", "cpu", "--speed", os.environ.get("ALBERT_TTS_SPEED", "1.15"),
                *endpoint("TTS", 10200, kokoro)],
    }
    prompt = vocabulary(root)
    if prompt:
        servers["STT"].extend(["--initial-prompt", prompt])
    if fast:
        servers["STT fast"] = [*asr, "--model", "base.en", "--beam-size", "1", "--cpu-threads", "4",
                               *endpoint("STT_FAST", 10301, whisper)]
    return servers


def run(root, fast):
    servers = commands(root, fast)
    required = {Path(cmd[0]) for cmd in servers.values()}
    required.update(root / "models/kokoro" / name for name in ("kokoro-v1_0.pth", "config.json"))
    for path in required:
        if not path.is_file():
            raise SystemExit(f"Missing {path}. Run windows/Setup-Voice.ps1 first.")

    processes = {}
    try:
        for name, cmd in servers.items():
            print(f"Starting {name} on {cmd[cmd.index('--uri') + 1]}", flush=True)
            processes[name] = subprocess.Popen(cmd, cwd=root, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        print("Leave this window open; Ctrl+C stops speech.", flush=True)
        while True:
            for name, proc in list(processes.items()):
                if proc.poll() is not None:
                    message = f"{name} exited ({proc.returncode}); check the messages above."
                    if name != "STT fast":
                        raise SystemExit(message)
                    print(message, file=sys.stderr)
                    del processes[name]  # The normal silence timeout still works.
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        # Signal each whole process group, including the venv redirector's child.
        for proc in processes.values():
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                except OSError:  # Already exited or no console attached.
                    proc.terminate()
        for proc in processes.values():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fast", action="store_true")
    run(Path.home() / "voice", parser.parse_args().fast)
