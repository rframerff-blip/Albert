#!/usr/bin/env python3
"""Blueprint: llm (was standalone llm_ui.py on its own port).
Mounted at /llm on the merged Hippocampus app.
"""
from datetime import timedelta
import glob
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

from flask import Blueprint, redirect, render_template_string, request, url_for

import exit_nav

from ui_css import CSS, LARGE_TYPE_CSS

# ------------------------------------------------------------------ configuration
WINDOWS = os.name == "nt"
psutil = None
if WINDOWS:
    try:
        import psutil
    except (ImportError, OSError):
        pass  # Still show HTTP status and controls for externally managed Ollama.


def _path(variable, default):
    value = os.environ.get(variable) or default
    return os.path.abspath(os.path.expanduser(os.path.expandvars(value)))


LLAMA_DIR = os.path.expanduser("~/llama-vulkan/llama-b10178")
LLAMA_BIN = os.path.join(LLAMA_DIR, "llama-server.exe" if WINDOWS else "llama-server")
LLAMA_LOG = _path("ALBERT_LLAMA_LOG", "~/llama-vulkan/llama-server.log")
# Keep the Linux phone configuration. Windows runs locally only.
LLAMA_BIND_HOST = "0.0.0.0"
LLAMA_LOCAL = "127.0.0.1"
LLAMA_PORT = 8080
LLAMA_NGL = 99                       # offload every layer to the GPU; without it, CPU speed
MODELS_DIR = _path("ALBERT_MODELS_DIR", "~/models")
CTX_CHOICES = [8192, 16384, 32768, 65536, 131072]
CTX_DEFAULT = 32768

OLLAMA_PORT = 11434
OLLAMA_URL = f"http://127.0.0.1:{OLLAMA_PORT}"
OLLAMA_SERVICE = "ollama"

PORT_WAIT = 25                       # seconds to wait for the port before handing back
REFRESH_MS = 6000

SUDOERS_HINT = (f"$USER ALL=(root) NOPASSWD: /usr/bin/systemctl start {OLLAMA_SERVICE}, "
                f"/usr/bin/systemctl stop {OLLAMA_SERVICE}, "
                f"/usr/bin/systemctl restart {OLLAMA_SERVICE}")

CFG = {"home_url": None}

llm_bp = Blueprint("llm", __name__, url_prefix="/llm")

try:
    import gpu_switch as _gpu_switch
except Exception:  # noqa: BLE001
    _gpu_switch = None


def gpu_status():
    if _gpu_switch is None:
        return None
    try:
        st = _gpu_switch.load_cached_status(max_age_sec=30.0)
        prof = st.get("profile") or {}
        gpu = prof.get("selected_gpu")
        vram = f"{gpu['vram_bytes'] / (1024**3):.1f} GB" if gpu and gpu.get("vram_bytes") else "shared"
        return {
            "gpu_name": gpu["name"] if gpu else "None (CPU)",
            "gpu_kind": gpu["kind"] if gpu else "cpu",
            "vram": vram,
            "backend": prof.get("backend", "cpu"),
            "profile": prof.get("profile", "unknown"),
            "reason": prof.get("reason", ""),
            "restart_needed": bool(st.get("restart_needed")),
            "persistence_note": (st.get("persistence") or {}).get("note", ""),
            "summary": st.get("summary", ""),
        }
    except Exception:  # noqa: BLE001
        return None

# ----------------------------------------------------------------------- helpers
def _windows_exe(variable, name, *defaults):
    """Use an explicit override or known install locations, then absolute PATH
    entries. Never search the current directory implicitly or run a batch file."""
    if os.environ.get(variable):
        candidates = [_path(variable, "")]
    else:
        candidates = list(defaults)
        for folder in os.get_exec_path():
            folder = folder.strip('"')
            if os.path.isabs(folder):
                candidates.append(os.path.join(folder, name))
    return next((p for p in candidates if p.lower().endswith(".exe") and os.path.isfile(p)), None)


def _llama_bin():
    if not WINDOWS:
        return LLAMA_BIN if os.path.isfile(LLAMA_BIN) else None
    return _windows_exe("ALBERT_LLAMA_BIN", "llama-server.exe", LLAMA_BIN,
                        os.path.expanduser("~/llama-vulkan/llama-server.exe"))


def _ollama_bin():
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
    return _windows_exe("ALBERT_OLLAMA_BIN", "ollama.exe",
                        os.path.join(local, "Programs", "Ollama", "ollama.exe"))


def _sh(cmd, timeout=15):
    """Run a command, return (rc, stdout+stderr). Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:                                    # noqa: BLE001
        return 1, str(e)


def _get(url, timeout=2):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:                                     # noqa: BLE001
            return e.code, {}
    except Exception:                                         # noqa: BLE001
        return None, {}


def _post(url, payload, timeout=300):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except Exception as e:                                    # noqa: BLE001
        return None, {"error": str(e)}


def _human_gb(kb):
    return f"{kb / 1048576:.1f} GB"


def memory():
    """Total / used / available physical memory, in GB."""
    if WINDOWS:
        if psutil is None:
            return None
        try:
            mem = psutil.virtual_memory()
        except (psutil.Error, OSError):
            return None
        total, avail = mem.total / 1024, mem.available / 1024
    else:
        vals = {}
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    k, _, v = line.partition(":")
                    vals[k] = int(v.split()[0])
        except OSError:
            return None
        total, avail = vals.get("MemTotal", 0), vals.get("MemAvailable", 0)
    return {"total": _human_gb(total), "avail": _human_gb(avail),
            "used": _human_gb(total - avail),
            "pct": int(round(100 * (total - avail) / total)) if total else 0}


def _is_mmproj(path):
    return os.path.basename(path).lower().startswith("mmproj")


def gguf_files():
    """Loadable model files only. mmproj files are image add-ons (clip
    architecture), not models -- llama-server cannot start on one by itself."""
    return sorted(f for f in glob.glob(os.path.join(glob.escape(MODELS_DIR), "*.gguf"))
                  if not _is_mmproj(f) and os.path.isfile(f))


def mmproj_for(model_path):
    """The image add-on that belongs to a model, if one sits beside it.
    Matches mmproj-<model name minus its quant suffix>*.gguf."""
    d = os.path.dirname(model_path)
    stem = os.path.basename(model_path)[:-5]
    cands = glob.glob(os.path.join(glob.escape(d), "mmproj*.gguf"))
    best = None
    for f in cands:
        core = os.path.basename(f)[len("mmproj-"):-5]
        core = re.sub(r"[-_.](f16|f32|bf16|q8_0)$", "", core, flags=re.I)
        if (core and os.path.normcase(stem).startswith(os.path.normcase(core))
                and os.path.isfile(f) and (best is None or len(core) > len(best[0]))):
            best = (core, f)
    return best[1] if best else None


# --------------------------------------------------------------------- llama.cpp
def _option(argv, *names):
    """Read native argv without splitting quoted Windows paths on spaces."""
    for i, arg in enumerate(argv):
        key, sep, value = arg.partition("=")
        if key in names:
            return value if sep else next(iter(argv[i + 1:]), None)
    return None


def _windows_llama():
    """Match only this user's configured executable and exact port, including
    after an Albert restart. Never select an Ollama runner by name alone."""
    binary = _llama_bin()
    if not binary or psutil is None:
        return None, None
    try:
        owner = psutil.Process().username()
        for proc in psutil.process_iter(["name"]):
            if (proc.info["name"] or "").casefold() != os.path.basename(binary).casefold():
                continue
            try:
                if (os.path.normcase(proc.exe()) != os.path.normcase(binary)
                        or proc.username() != owner):
                    continue
                argv = proc.cmdline()
                if _option(argv, "--port") == str(LLAMA_PORT) and proc.is_running():
                    return proc, argv
            except (psutil.Error, OSError):
                continue  # inaccessible, or exited during inspection
    except (psutil.Error, OSError):
        pass
    return None, None


def llama_proc():
    """The llama-server we own: matches our port, and is not one of Ollama's own
    runners (Ollama spawns its own llama-server on a random port)."""
    if WINDOWS:
        proc, argv = _windows_llama()
        return (proc.pid, argv) if proc else (None, None)
    rc, out = _sh(["ps", "-eo", "pid=,args="])
    for line in out.splitlines():
        line = line.strip()
        if "llama-server" not in line or "/usr/local/lib/ollama" in line:
            continue
        pid, _, args = line.partition(" ")
        if f"--port {LLAMA_PORT}" not in args:
            continue
        try:
            return int(pid), args
        except ValueError:
            continue
    return None, None


# Windows keeps llama.cpp on loopback. Tailscale Serve forwards tailnet TCP port
# 8080 to 127.0.0.1:8080 (tailnet only, never Funnel), so the phone opens
# http://<this PC's tailnet name>:8080 without exposing llama.cpp to the LAN.
LLAMA_PHONE_TARGET = f"tcp://{LLAMA_LOCAL}:{LLAMA_PORT}"


def _tailscale_exe():
    import shutil
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            candidate = os.path.join(base, "Tailscale", "tailscale.exe")
            if os.path.isfile(candidate):
                return candidate
    return shutil.which("tailscale.exe") or shutil.which("tailscale")


def _tailscale_run(exe, args, timeout=15):
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
    try:
        return subprocess.run([exe, *args], capture_output=True, text=True,
                              timeout=timeout, **flags)
    except (OSError, subprocess.SubprocessError):
        return None


def llama_phone_route():
    """Windows: 'shared' when Tailscale Serve forwards tailnet TCP 8080 to local
    llama.cpp, 'other' when port 8080 is used by a different Serve entry,
    'missing' when it is not forwarded, 'unknown' when Tailscale cannot be read."""
    exe = _tailscale_exe()
    if not exe:
        return "unknown"
    result = _tailscale_run(exe, ["serve", "status", "--json"])
    if result is None or result.returncode != 0:
        return "unknown"
    try:
        config = json.loads(result.stdout or "{}") or {}
    except ValueError:
        return "unknown"
    entry = (config.get("TCP") or {}).get(str(LLAMA_PORT))
    if not entry:
        return "missing"
    forward = str(entry.get("TCPForward") or "")
    if forward in (f"{LLAMA_LOCAL}:{LLAMA_PORT}", f"localhost:{LLAMA_PORT}"):
        return "shared"
    return "other"


def ensure_llama_phone_route():
    """Windows: add the tailnet-only TCP forward if it is missing. Never replaces
    a different entry and never enables Funnel. Returns the resulting state."""
    if not WINDOWS:
        return "n/a"
    state = llama_phone_route()
    if state != "missing":
        return state
    exe = _tailscale_exe()
    _tailscale_run(exe, ["serve", "--bg", "--yes", f"--tcp={LLAMA_PORT}", LLAMA_PHONE_TARGET],
                   timeout=30)
    return llama_phone_route()


def chat_public_url():
    """Browser-facing URL for the llama.cpp web UI.

    Never hardcode 127.0.0.1 here — that breaks when the panel is opened from a
    phone over Tailscale (the link would point at the phone). Use the host the
    client already used to reach Hippocampus, on the llama.cpp port.
    """
    host = (request.headers.get("X-Forwarded-Host") or request.host or LLAMA_LOCAL)
    host = host.split(",")[0].strip()
    # Strip :port from Host (IPv4 / hostname only — fine for this setup).
    if host.count(":") == 1:
        host = host.split(":")[0]
    # Always http: llama-server speaks plain HTTP on its port. When the panel is
    # opened through Tailscale Serve (https://...ts.net -> 127.0.0.1:5001),
    # X-Forwarded-Proto is https, and an https:// link to port 8080 hangs on a
    # blank dark page because nothing there speaks TLS. A top-level link from an
    # https page to http is fine (mixed content only blocks embedded resources).
    return f"http://{host}:{LLAMA_PORT}"


def llama_status():
    pid, args = llama_proc()
    local = f"http://{LLAMA_LOCAL}:{LLAMA_PORT}"
    st = {"running": pid is not None, "pid": pid, "ready": False,
          "model": None, "ctx": None, "uptime": None, "size": None,
          "url": chat_public_url() if pid is not None else local}
    if pid is None:
        if WINDOWS:
            if _port_open(LLAMA_PORT):
                code, body = _get(f"{local}/health")
                st["ready"] = code == 200 and body.get("status") == "ok"
                st["running"] = st["ready"]
                st["url"] = chat_public_url()
                st["notice"] = (f"Port {LLAMA_PORT} is in use. Manage the process "
                                "outside Albert; its identity could not be verified.")
            elif not _llama_bin():
                st["notice"] = "llama-server.exe not found. Set ALBERT_LLAMA_BIN or add it to PATH."
            elif psutil is None:
                st["notice"] = "Install psutil to manage llama.cpp and display memory on Windows."
        return st
    if WINDOWS:
        model = _option(args, "-m", "--model")
        st["ctx"] = _option(args, "-c", "--ctx-size") or "?"
        loopback = _option(args, "--host") == LLAMA_LOCAL
        try:
            elapsed = max(0, int(time.time() - psutil.Process(pid).create_time()))
            st["uptime"] = str(timedelta(seconds=elapsed))
        except (psutil.Error, OSError):
            st["uptime"] = "?"
    else:
        m = re.search(r"-m\s+(\S+)", args or "")
        c = re.search(r"-c\s+(\d+)", args or "")
        model = m.group(1) if m else None
        st["ctx"] = c.group(1) if c else "?"
        loopback = args and "--host 127.0.0.1" in args
        rc, out = _sh(["ps", "-o", "etime=", "-p", str(pid)])
        st["uptime"] = out.strip() or None
    st["model"] = os.path.basename(model) if model else "?"
    # RSS understates this badly -- the weights are mmapped and live on the GPU --
    # so report what the model actually weighs instead.
    try:
        st["size"] = f"{os.path.getsize(model) / 1e9:.1f} GB" if model else "?"
    except OSError:
        st["size"] = "?"
    code, body = _get(f"{local}/health")
    st["ready"] = code == 200 and body.get("status") == "ok"
    # If an older process is still bound to loopback only, the public link will
    # fail from other devices — surface that in the URL we hand the browser only
    # when we can; restart via Stop/Start to pick up 0.0.0.0.
    if loopback and WINDOWS:
        # Loopback is fine for the phone when Tailscale Serve forwards the port.
        if llama_phone_route() != "shared":
            st["bind_warning"] = ("Windows: llama.cpp is available on this PC only (loopback); "
                                  "the Tailscale route for your phone is missing. Restart Albert "
                                  "to restore it.")
    elif loopback:
        st["bind_warning"] = ("llama.cpp is listening on loopback only — "
                              "Stop and Start it so the chat page works from your phone.")
    return st


def _port_open(port):
    try:
        with socket.socket() as s:
            s.settimeout(0.4)
            return s.connect_ex((LLAMA_LOCAL, port)) == 0
    except OSError:
        return False


def _wait_port(port, secs, child):
    end = time.monotonic() + secs
    while time.monotonic() < end and child.poll() is None:
        if _port_open(port):
            return child.poll() is None
        time.sleep(0.3)
    return False


def _launch(cmd, output, env=None):
    # Run beside the bundled DLLs; never build a shell command from paths.
    flags = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
             if WINDOWS else {"start_new_session": True})
    return subprocess.Popen(cmd, cwd=os.path.dirname(cmd[0]), env=env,
                            stdin=subprocess.DEVNULL, stdout=output, stderr=output, **flags)


_llama_lock = threading.Lock()


def llama_start(model_path, ctx):
    with _llama_lock:
        return _llama_start(model_path, ctx)


def _llama_start(model_path, ctx):
    if llama_proc()[0] is not None:
        return False, "llama.cpp is already running. Stop it first."
    binary = _llama_bin()
    if not binary:
        if WINDOWS:
            return False, "llama-server.exe not found. Set ALBERT_LLAMA_BIN or add it to PATH."
        return False, f"llama-server not found at {LLAMA_BIN}."
    if WINDOWS:
        if psutil is None:
            return False, "Install psutil to manage llama.cpp on Windows."
        if _port_open(LLAMA_PORT):
            return False, f"Port {LLAMA_PORT} is already in use."
        if model_path not in gguf_files():
            return False, "Select a GGUF model from the configured models directory."
    if not os.path.isfile(model_path):
        return False, "That model file no longer exists."
    if _is_mmproj(model_path):
        return False, ("That file is an image add-on, not a model. Pick the main "
                       "model file instead.")
    if WINDOWS:
        try:
            ensure_llama_phone_route()
        except Exception:
            pass  # Phone sharing must never stop llama.cpp from starting.
    gpu_ngl, gpu_env = LLAMA_NGL, None
    if _gpu_switch is not None:
        _prof = (_gpu_switch.load_cached_status(max_age_sec=30.0) or {}).get("profile") or {}
        _ok_ram, _ram_msg = _gpu_switch.check_free_ram_for_model(model_path, _prof)
        if not _ok_ram:
            return False, _ram_msg
        gpu_ngl = _prof.get("llama_ngl", LLAMA_NGL)
        if _prof.get("llama_env"):
            gpu_env = dict(os.environ, **_prof["llama_env"])
    cmd = [binary, "-m", model_path, "-ngl", str(gpu_ngl), "-c", str(ctx),
           "--host", LLAMA_LOCAL if WINDOWS else LLAMA_BIND_HOST, "--port", str(LLAMA_PORT)]
    proj = mmproj_for(model_path)
    if proj:
        cmd += ["--mmproj", proj]
    try:
        if WINDOWS:
            os.makedirs(os.path.dirname(LLAMA_LOG), exist_ok=True)
        log = open(LLAMA_LOG, "ab")
    except OSError as e:
        return False, f"Cannot open log file: {e}"
    try:
        with log:
            child = _launch(cmd, log, env=gpu_env)
    except OSError as e:
        return False, f"Could not launch llama-server: {e}"
    if not _wait_port(LLAMA_PORT, PORT_WAIT, child):
        if child.poll() is not None:
            return False, f"llama-server exited with code {child.returncode}. Check {LLAMA_LOG}."
        return False, (f"Started, but port {LLAMA_PORT} did not open within "
                       f"{PORT_WAIT}s. Check {LLAMA_LOG}.")
    return True, (f"llama.cpp started on port {LLAMA_PORT} with "
                  f"{os.path.basename(model_path)} — loading the model now.")


def llama_stop():
    if WINDOWS:
        with _llama_lock:
            proc, _ = _windows_llama()
            if proc is None:
                return False, "No matching llama.cpp process could be verified."
            try:
                # psutil checks PID reuse before calling TerminateProcess.
                proc.terminate()
                proc.wait(timeout=15)
            except (psutil.Error, OSError) as e:
                return False, f"Could not stop llama.cpp: {e}"
            return True, f"llama.cpp stopped (pid {proc.pid})."
    pid, _ = llama_proc()
    if pid is None:
        return False, "llama.cpp was not running."
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        return False, f"Could not stop pid {pid}: {e}"
    for _ in range(30):                                    # up to ~15s to go quietly
        time.sleep(0.5)
        if llama_proc()[0] is None:
            return True, f"llama.cpp stopped (pid {pid})."
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return True, f"llama.cpp did not exit on its own; killed pid {pid}."


# ------------------------------------------------------------------------ ollama
_ollama_child = None
_ollama_lock = threading.Lock()


def _owns_ollama():
    child = _ollama_child
    return child is not None and child.poll() is None


def _windows_ollama_service(action):
    """Only control an ollama serve process started by this Albert instance.
    Ollama's Windows tray app manages its own server, not a systemd unit."""
    global _ollama_child
    binary = _ollama_bin()
    if action != "stop" and not binary:
        return False, "ollama.exe not found. Install Ollama or set ALBERT_OLLAMA_BIN."
    if action in ("stop", "restart"):
        if not _owns_ollama():
            return False, "Albert did not start Ollama. Quit it from the Windows tray or terminal."
        try:
            _ollama_child.terminate()
            _ollama_child.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, f"Could not stop Ollama: {e}"
        _ollama_child = None
        if action == "stop":
            return True, "Ollama stopped."
    if _owns_ollama() or _port_open(OLLAMA_PORT):
        return False, f"Ollama is already running or port {OLLAMA_PORT} is in use."
    try:
        env = dict(os.environ, OLLAMA_HOST=f"{LLAMA_LOCAL}:{OLLAMA_PORT}")
        if _gpu_switch is not None:
            try:
                _gs = _gpu_switch.apply_profile(persist=True)
                for _k, _v in ((_gs.get("profile") or {}).get("ollama_env") or {}).items():
                    if _v is None:
                        env.pop(_k, None)
                    else:
                        env[_k] = _v
            except Exception:
                pass
        _ollama_child = _launch([binary, "serve"], subprocess.DEVNULL, env)
    except OSError as e:
        return False, f"Could not launch Ollama: {e}"
    if not _wait_port(OLLAMA_PORT, PORT_WAIT, _ollama_child):
        return False, f"Ollama did not start listening on port {OLLAMA_PORT}."
    return True, "Ollama started."


def _can_sudo():
    return not WINDOWS and _sh(["sudo", "-n", "true"], timeout=5)[0] == 0


def ollama_status():
    code, body = _get(f"{OLLAMA_URL}/api/version")
    st = {"up": code == 200, "loaded": [], "version": body.get("version"),
          "models": [], "can_sudo": _can_sudo()}
    if WINDOWS:
        st["managed"] = _owns_ollama()
        st["service"] = "running" if st["up"] else "unavailable"
        st["installed"] = bool(_ollama_bin())
    else:
        rc, out = _sh(["systemctl", "is-active", OLLAMA_SERVICE], timeout=8)
        st["service"] = out.strip() or "unknown"
    if st["up"]:
        _, ps = _get(f"{OLLAMA_URL}/api/ps", timeout=5)
        for m in ps.get("models", []):
            # A pinned model (keep_alive -1) reports an expiry centuries out.
            until = (m.get("expires_at") or "")[:19].replace("T", " ")
            if until[:4].isdigit() and int(until[:4]) > 2100:
                until = "never (pinned)"
            st["loaded"].append({
                "name": m.get("name") or m.get("model"),
                "size": f"{(m.get('size') or 0) / 1e9:.1f} GB",
                "ctx": m.get("context_length"),
                "until": until,
            })
        _, tags = _get(f"{OLLAMA_URL}/api/tags", timeout=5)
        st["models"] = sorted(m.get("name") for m in tags.get("models", []))
    return st


def ollama_load(name):
    """An empty prompt loads the model without generating; keep_alive -1 pins it."""
    if _gpu_switch is not None:
        _prof = (_gpu_switch.load_cached_status(max_age_sec=30.0) or {}).get("profile") or {}
        _ok_ram, _ram_msg = _gpu_switch.check_free_ram_for_model(name, _prof)
        if not _ok_ram:
            return False, _ram_msg
    code, body = _post(f"{OLLAMA_URL}/api/generate",
                       {"model": name, "prompt": "", "keep_alive": -1})
    if code == 200:
        return True, f"{name} loaded and pinned in memory."
    return False, f"Could not load {name}: {body.get('error', 'no response')}"


def ollama_unload(name):
    code, body = _post(f"{OLLAMA_URL}/api/generate",
                       {"model": name, "prompt": "", "keep_alive": 0}, timeout=60)
    if code == 200:
        return True, f"{name} unloaded; its memory is free."
    return False, f"Could not unload {name}: {body.get('error', 'no response')}"


def ollama_service(action):
    if action not in ("start", "stop", "restart"):
        return False, "Unknown service action."
    if WINDOWS:
        with _ollama_lock:
            return _windows_ollama_service(action)
    if not _can_sudo():
        return False, "Service control needs passwordless sudo — see the note below."
    rc, out = _sh(["sudo", "-n", "systemctl", action, OLLAMA_SERVICE], timeout=30)
    if rc == 0:
        return True, f"Ollama service {action}ed."
    return False, f"systemctl {action} failed: {out.strip()[:200]}"


# -------------------------------------------------------------------------- page
PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<title>Local LLM servers</title>
<style>{{ css|safe }}{{ large_type_css|safe }}
:root { --mut:var(--muted); --paper:var(--bg); --accent:var(--teal); --err:var(--danger);
        --chipbg:#eef2f7; }
</style></head><body class="large-type"><div class=wrap>
<div class=nav>
  <a href="{{ url_for('.home') }}" style="color:var(--ink)">Local LLM servers</a>
  <span class=sp></span>
  <a href="{{ url_for('home') }}">Hippocampus</a>
  <form method=post action="{{ url_for('.leave') }}" style="margin:0">
    <input type=hidden name=return_to value="{{ exit_to }}">
    <button class="btn sm danger" type=submit>Exit</button></form>
</div>
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
{{ body | safe }}
<script>
  setTimeout(function () { location.href = "{{ url_for('.home') }}"; }, {{ refresh_ms }});
</script>
</div></body></html>"""


HOME = """
<h1>Local LLM servers</h1>
<p class=sub>Both serve the same models and each keeps its own copy in memory.
Run one at a time unless you actually want both.</p>

<div class=card>
  <h2>llama.cpp &mdash; browser chat, port {{ lport }}</h2>
  {% if llama.notice %}<p class=small>{{ llama.notice }}</p>{% endif %}
  {% if llama.running %}
    <p class=row style="margin-top:0">
      {% if llama.ready %}<span class="chip on">running</span>
      {% else %}<span class="chip warn">loading model</span>{% endif %}
      {% if llama.ready %}
      <a class="btn sm" href="{{ llama.url }}" target="_blank" rel="noopener">Open chat page &rarr;</a>
      {% else %}
      <span class="btn sm" aria-disabled="true" style="opacity:.5;cursor:default">Open chat page (loading model&hellip;)</span>
      {% endif %}
    </p>
    {% if llama.bind_warning %}
    <p class="banner err" style="margin-top:10px">{{ llama.bind_warning }}</p>
    {% endif %}
    {% if llama.pid %}
    <div class=kv>
      <div>model</div><div class=mono>{{ llama.model }}</div>
      <div>context</div><div class=mono>{{ llama.ctx }}</div>
      <div>model size</div><div class=mono>{{ llama.size }}</div>
      <div>uptime</div><div class=mono>{{ llama.uptime }}</div>
      <div>pid</div><div class=mono>{{ llama.pid }}</div>
    </div>
    <form method=post action="{{ url_for('.llama_stop_route') }}" class=btns>
      <button class="btn danger" type=submit>Stop llama.cpp</button>
    </form>
    {% endif %}
  {% elif not llama.notice %}
    <p class=row style="margin-top:0"><span class="chip off">stopped</span></p>
    {% if models %}
    <form method=post action="{{ url_for('.llama_start_route') }}">
      <label>model</label>
      <select name=model>
        {% for m in models %}
        <option value="{{ m }}" {{ 'selected' if m == default_model }}>{{ basename(m) }}</option>
        {% endfor %}
      </select>
      <label>context size</label>
      <select name=ctx>
        {% for c in ctx_choices %}
        <option value="{{ c }}" {{ 'selected' if c == ctx_default }}>{{ '{:,}'.format(c) }}</option>
        {% endfor %}
      </select>
      <div class=btns><button class="btn primary" type=submit>Start llama.cpp</button></div>
    </form>
    {% else %}
    <p class=small>No <span class=mono>.gguf</span> files found in {{ models_dir }}.</p>
    {% endif %}
  {% endif %}
</div>

<div class=card>
  <h2>Ollama &mdash; terminal &amp; API, port 11434</h2>
  <p class=row style="margin-top:0">
    {% if ollama.up %}<span class="chip on">service {{ ollama.service }}</span>
    {% else %}<span class="chip off">service {{ ollama.service }}</span>{% endif %}
    {% if ollama.version %}<span class=small>v{{ ollama.version }}</span>{% endif %}
  </p>

  {% if ollama.loaded %}
    {% for m in ollama.loaded %}
    <div class=kv style="margin-bottom:8px">
      <div>loaded</div><div class=mono>{{ m.name }}</div>
      <div>memory</div><div class=mono>{{ m.size }}</div>
      <div>context</div><div class=mono>{{ m.ctx }}</div>
      <div>until</div><div class=mono>{{ m.until or 'never (pinned)' }}</div>
    </div>
    <form method=post action="{{ url_for('.ollama_unload_route') }}" class=btns>
      <input type=hidden name=model value="{{ m.name }}">
      <button class="btn danger" type=submit>Unload {{ m.name }}</button>
    </form>
    {% endfor %}
  {% elif ollama.up %}
    <p class=small style="margin-top:0">No model in memory.</p>
    {% if ollama.models %}
    <form method=post action="{{ url_for('.ollama_load_route') }}">
      <label>model</label>
      <select name=model>
        {% for m in ollama.models %}<option value="{{ m }}">{{ m }}</option>{% endfor %}
      </select>
      <div class=btns><button class="btn primary" type=submit>Load into memory</button></div>
    </form>
    <p class=small>Loading takes a few seconds and pins the model until you unload it.</p>
    {% else %}
    <p class=small>No models registered. Add one with
      <span class=mono>ollama create &lt;name&gt; -f &lt;Modelfile&gt;</span>.</p>
    {% endif %}
  {% else %}
    <p class=small style="margin-top:0">The Ollama service is not answering on
      port 11434.</p>
  {% endif %}

  {% if windows and ollama.up and not ollama.managed %}
  <p class=small>Manage Ollama from its Windows tray app or terminal.</p>
  {% elif windows and not ollama.installed and not ollama.managed %}
  <p class=small>Optional: install Ollama for Windows or set ALBERT_OLLAMA_BIN to ollama.exe.</p>
  {% elif windows or ollama.can_sudo %}
  <form method=post action="{{ url_for('.ollama_service_route') }}" class=btns>
    {% if not windows or not ollama.managed %}
    <button class="btn sm" name=action value="start" type=submit>Start service</button>
    {% endif %}
    {% if not windows or ollama.managed %}
    <button class="btn sm danger" name=action value="stop" type=submit>Stop service</button>
    {% if not windows or ollama.installed %}
    <button class="btn sm" name=action value="restart" type=submit>Restart service</button>
    {% endif %}
    {% endif %}
  </form>
  {% else %}
  <p class=small style="margin-top:12px">Unloading the model frees its memory, which
    is usually what you want; the idle service itself costs almost nothing. To get
    service start/stop buttons here, add this line with
    <span class=mono>sudo visudo</span>:<br>
    <span class=mono>{{ sudoers_hint }}</span></p>
  {% endif %}
</div>

{% if gpu %}
<div class=card>
  <h2>GPU &amp; Profile</h2>
  <div class=kv>
    <div>GPU</div><div class=mono>{{ gpu.gpu_name }} ({{ gpu.gpu_kind }})</div>
    <div>VRAM</div><div class=mono>{{ gpu.vram }}</div>
    <div>backend</div><div class=mono>{{ gpu.backend }}</div>
    <div>profile</div><div class=mono>{{ gpu.profile }}</div>
  </div>
  {% if gpu.restart_needed %}
  <p class="banner err" style="margin-top:10px">Ollama GPU settings were updated and will take effect on the next Ollama restart.</p>
  {% elif gpu.persistence_note %}
  <p class=small style="margin-top:8px">{{ gpu.persistence_note }}</p>
  {% endif %}
</div>
{% endif %}

{% if mem %}
<div class=card>
  <h2>Memory</h2>
  <div class=row>
    <span class=mono>{{ mem.used }} used</span>
    <span class=small>of {{ mem.total }} &mdash; {{ mem.avail }} available</span>
  </div>
  <div class=bar><i style="width:{{ mem.pct }}%"></i></div>
</div>
{% endif %}
"""


def page(body, msg=None, msg_kind="ok"):
    exit_to = exit_nav.resolve_key("home", module="llm")
    return render_template_string(PAGE, css=CSS, large_type_css=LARGE_TYPE_CSS,
                                  body=body, msg=msg, msg_kind=msg_kind,
                                  home_url=CFG.get("home_url"), refresh_ms=REFRESH_MS,
                                  exit_to=exit_to)


@llm_bp.get("/")
def home():
    models = gguf_files()
    body = render_template_string(
        HOME,
        llama=llama_status(), ollama=ollama_status(), mem=memory(), gpu=gpu_status(),
        models=models, default_model=models[-1] if models else None,
        models_dir=MODELS_DIR, lport=LLAMA_PORT,
        windows=WINDOWS, basename=os.path.basename,
        ctx_choices=CTX_CHOICES, ctx_default=CTX_DEFAULT,
        sudoers_hint=SUDOERS_HINT)
    return page(body, msg=request.args.get("msg"),
                msg_kind=request.args.get("kind", "ok"))


def _back(ok, msg):
    return redirect(url_for(".home", msg=msg, kind="ok" if ok else "err"))


@llm_bp.post("/llama/start")
def llama_start_route():
    model = request.form.get("model", "")
    try:
        ctx = int(request.form.get("ctx", CTX_DEFAULT))
    except ValueError:
        ctx = CTX_DEFAULT
    return _back(*llama_start(model, ctx))


@llm_bp.post("/llama/stop")
def llama_stop_route():
    return _back(*llama_stop())


@llm_bp.post("/ollama/load")
def ollama_load_route():
    return _back(*ollama_load(request.form.get("model", "")))


@llm_bp.post("/ollama/unload")
def ollama_unload_route():
    return _back(*ollama_unload(request.form.get("model", "")))


@llm_bp.post("/ollama/service")
def ollama_service_route():
    action = request.form.get("action", "")
    return _back(*ollama_service(action))


# ------------------------------------------------------------------------ exit
DONE = """<div class="banner ok"><b>Panel closed.</b> Any servers you started are
still running. You can close this tab.</div>"""


@llm_bp.post("/exit")
def leave():
    """Return to the caller or Hippocampus. Never stops the server."""
    return exit_nav.leave_redirect("home", module="llm")
