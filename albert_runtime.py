"""Runtime boundaries shared by the source app, Windows launcher and CLI helpers."""
import os
from pathlib import Path
import sys


# Only these entry points are called as child processes by the web app. A
# frozen sys.executable is Albert itself, not a general-purpose interpreter.
TOOLS = (
    "lab_extract", "load_labs", "normalizer", "load_memories",
    "chunk_memories", "trend", "recall", "retrieve_unified", "yt_dlp",
)


def data_root():
    """Writable project state, never the bundled Python module directory."""
    if getattr(sys, "frozen", False):
        return Path(os.environ.get("ALBERT_DATA_DIR") or Path.home() / "AlbertData").expanduser().resolve()
    return Path(__file__).resolve().parent


def paddle_python():
    override = os.environ.get("ALBERT_PADDLE_PYTHON")
    if override:
        return os.path.expanduser(override)
    relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return str(Path.home() / "paddle-env" / relative)


def python_command(*args, interpreter=None):
    """Keep argument boundaries intact (notably Windows paths with spaces)."""
    if not getattr(sys, "frozen", False):
        return [interpreter or sys.executable, *args]
    if args[0] == "-m":
        name, rest = args[1], args[2:]
    else:
        name, rest = Path(args[0]).stem, args[1:]
    if name not in TOOLS:
        raise ValueError(f"Unknown bundled Albert tool: {name}")
    return [sys.executable, "--albert-tool", name, *rest]
