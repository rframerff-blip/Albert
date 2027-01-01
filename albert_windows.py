"""Windows entry point for both source runs and a future frozen Albert.exe."""
import multiprocessing
import os
from pathlib import Path
import runpy
import secrets
import socket
import sys
import threading
import time
import webbrowser

from albert_runtime import TOOLS, data_root


def load_settings(path):
    """Load optional user settings as literal KEY=value pairs, never shell code."""
    if not path.is_file():
        return
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isidentifier() or not key.isascii():
            raise SystemExit(f"Invalid setting in {path} at line {number}")
        if len(value) >= 2 and value[0] in "\"'" and value[0] == value[-1]:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def prepare_profile():
    """Use the current Windows account, not a developer's Linux home or .venv."""
    config = Path.home() / ".config" / "hippocampus"
    load_settings(config / "secrets.env")
    os.environ.setdefault("PGHOST", "127.0.0.1")
    os.environ.setdefault("PGUSER", "albert_app")
    if not os.environ.get("ALBERT_TOKEN"):
        token = Path.home() / "voice" / "albert_token"
        token.parent.mkdir(parents=True, exist_ok=True)
        if not token.exists():
            with token.open("x", encoding="ascii") as f:
                f.write(secrets.token_urlsafe(32) + "\n")
        value = token.read_text(encoding="utf-8-sig").strip()
        if not value:
            raise SystemExit(f"Empty Albert token file: {token}")
        os.environ["ALBERT_TOKEN"] = value
    root = data_root()
    root.mkdir(parents=True, exist_ok=True)
    os.chdir(root)
    for directory in ("persona", "AI_In", "AI_Json", "AIOut", "Json_Out", "Lab_Reports_In",
                      "Lab_Reports_Processed", "Medical_Reports_Photos", "Medical_Archive"):
        (root / directory).mkdir(exist_ok=True)
    try:
        import gpu_switch
        gpu_switch.apply_profile(persist=True)
    except Exception:
        pass


def listening():
    try:
        with socket.create_connection(("127.0.0.1", 5001), timeout=0.5):
            return True
    except OSError:
        return False


def open_when_ready():
    for _ in range(60):
        if listening():
            webbrowser.open("http://127.0.0.1:5001/")
            return
        time.sleep(0.5)


def main():
    multiprocessing.freeze_support()
    os.environ["PYTHONUTF8"] = "1"  # also for external PaddleOCR
    if sys.argv[1:2] == ["--albert-tool"]:
        # The child inherits cwd and settings. Never start a second web server.
        if len(sys.argv) < 3 or sys.argv[2] not in TOOLS:
            raise SystemExit("Unknown Albert helper")
        sys.argv = sys.argv[2:]
        runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
        return
    if sys.argv[1:] not in ([], ["--open-browser"]):
        raise SystemExit("Usage: Albert [--open-browser]")
    if listening():
        raise SystemExit("Port 5001 is already in use. Check http://127.0.0.1:5001/ before restarting.")
    prepare_profile()
    # Config and the voice token are read at import time.
    # Importing torch after the voice stack has loaded its native libraries
    # (numpy, soundfile, ONNX Runtime) crashes this process on Windows:
    # an access violation inside torch's inductor import. Load it first.
    if os.name == "nt":
        os.environ.setdefault("ATEN_CPU_CAPABILITY", "avx2")
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from sentence_transformers import SentenceTransformer  # noqa: F401
    import hippocampus_ui
    if sys.argv[1:]:
        threading.Thread(target=open_when_ready, daemon=True).start()
    sys.argv[1:] = ["--host", "127.0.0.1", "--port", "5001"]
    # Labs and receipts share the UI's --model setting, not the vision tag.
    if os.environ.get("ALBERT_EXTRACTION_MODEL"):
        sys.argv.extend(["--model", os.environ["ALBERT_EXTRACTION_MODEL"]])
    hippocampus_ui.main()


if __name__ == "__main__":
    main()
