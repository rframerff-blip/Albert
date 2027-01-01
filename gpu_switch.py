#!/usr/bin/env python3
"""Albert GPU switch: detect graphics hardware, choose an inference profile,
persist Ollama environment settings, and guard against low-RAM stalls.

Pure standard library (Linux + Windows). Never loads a model during detection.
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile

GIB = 1024 ** 3
MIB = 1024 ** 2

# Keys that gpu_switch manages for Ollama persistence.
MANAGED_OLLAMA_KEYS = (
    "OLLAMA_VULKAN",
    "OLLAMA_IGPU_ENABLE",
    "OLLAMA_MAX_LOADED_MODELS",
    "OLLAMA_NUM_PARALLEL",
    "OLLAMA_CONTEXT_LENGTH",
    "OLLAMA_KEEP_ALIVE",
    "CUDA_VISIBLE_DEVICES",
    "GGML_VK_VISIBLE_DEVICES",
)

VIRTUAL_GPU_PATTERNS = (
    "microsoft remote display",
    "microsoft basic display",
    "microsoft hyper-v video",
    "rdpdd",
    "citrix",
    "parsec virtual",
    "vmware svga",
    "red hat qxl",
    "virtualbox graphics",
    "llvmpipe",
    "swiftshader",
)

INTEGRATED_NAME_PATTERNS = (
    r"\b890m\b",
    r"\b880m\b",
    r"\b780m\b",
    r"\b760m\b",
    r"\b680m\b",
    r"\b660m\b",
    r"\bvega\s*[0-9]+\b",
    r"\buhd\s+graphics\b",
    r"\biris\s+(?:xe|plus|pro)\b",
    r"\bhd\s+graphics\b",
    r"\bapple\s+m[1-9]\b",
    r"radeon\(tm\)\s+graphics\b",
)

DISCRETE_NAME_PATTERNS = (
    r"\bgeforce\b",
    r"\brtx\b",
    r"\bgtx\b",
    r"\bquadro\b",
    r"\btesla\b",
    r"\b(?:a|l|h)[0-9]{2,4}\b",
    r"\bradeon\s+rx\b",
    r"\bradeon\s+pro\b",
    r"\binstinct\b",
    r"\barc\s+[ab][0-9]{3}\b",
)


def _run(cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        kwargs = {"capture_output": True, "text": True, "timeout": timeout}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        p = subprocess.run(cmd, **kwargs)
        return p.returncode, (p.stdout or "")
    except Exception:
        return 1, ""


def _vendor_from_id_or_name(vendor_hex: str = "", name: str = "") -> str:
    vh = (vendor_hex or "").strip().lower()
    if vh in ("0x10de", "10de"):
        return "nvidia"
    if vh in ("0x1002", "1002", "0x1022", "1022"):
        return "amd"
    if vh in ("0x8086", "8086"):
        return "intel"
    low = (name or "").lower()
    if "nvidia" in low or "geforce" in low or "quadro" in low or "rtx" in low:
        return "nvidia"
    if "amd" in low or "ati" in low or "radeon" in low:
        return "amd"
    if "intel" in low:
        return "intel"
    return "other"


def _is_virtual_adapter(name: str) -> bool:
    low = (name or "").strip().lower()
    return any(pat in low for pat in VIRTUAL_GPU_PATTERNS)


def classify_gpu_kind(name: str, vendor: str, vram_bytes: int = 0,
                      vulkan_type: str | None = None) -> str:
    """Return 'discrete' or 'integrated'."""
    if vulkan_type:
        vt = vulkan_type.upper()
        if "DISCRETE" in vt:
            return "discrete"
        if "INTEGRATED" in vt:
            return "integrated"
    if vendor == "nvidia":
        return "discrete"
    low = (name or "").lower()
    if any(re.search(pat, low) for pat in DISCRETE_NAME_PATTERNS):
        return "discrete"
    if any(re.search(pat, low) for pat in INTEGRATED_NAME_PATTERNS):
        return "integrated"
    # Dedicated VRAM >= 4 GiB strongly indicates a discrete / external GPU
    # (integrated GPUs typically report 512 MiB - 2 GiB carved UMA).
    if vram_bytes >= 4 * GIB:
        return "discrete"
    return "integrated"


# ------------------------------------------------------------------ parsers
def parse_meminfo(text: str) -> tuple[int, int]:
    """Parse /proc/meminfo text -> (total_bytes, avail_bytes)."""
    vals: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            vals[parts[0].rstrip(":")] = int(parts[1]) * 1024
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return total, avail


def parse_lspci(text: str) -> dict[str, dict]:
    """Parse lspci -nn -D output for display/VGA/3D controllers keyed by PCI bus."""
    found: dict[str, dict] = {}
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])\s+([^:]+):\s*(.+)$", line.strip())
        if not m:
            continue
        bus, cls, desc = m.group(1).lower(), m.group(2).lower(), m.group(3).strip()
        if not any(k in cls for k in ("vga", "3d", "display")):
            continue
        vm = re.search(r"\[([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\]", desc)
        vendor_hex = f"0x{vm.group(1).lower()}" if vm else ""
        found[bus] = {
            "pci_bus": bus,
            "name": desc,
            "vendor": _vendor_from_id_or_name(vendor_hex, desc),
        }
    return found


def parse_vulkaninfo(text: str) -> list[dict]:
    """Parse vulkaninfo --summary -> list of non-CPU Vulkan GPUs."""
    gpus: list[dict] = []
    cur: dict | None = None
    for line in text.splitlines():
        m_gpu = re.match(r"^\s*GPU(\d+)\s*:", line)
        if m_gpu:
            if cur is not None:
                gpus.append(cur)
            cur = {"vulkan_index": int(m_gpu.group(1)), "deviceType": "", "deviceName": ""}
            continue
        if cur is None:
            continue
        m_kv = re.match(r"^\s*(deviceType|deviceName)\s*=\s*(.+?)\s*$", line)
        if m_kv:
            cur[m_kv.group(1)] = m_kv.group(2).strip()
    if cur is not None:
        gpus.append(cur)
    result = []
    for g in gpus:
        dtype = g.get("deviceType", "").upper()
        name = g.get("deviceName", "")
        if "CPU" in dtype or _is_virtual_adapter(name):
            continue
        result.append(g)
    return result


def parse_nvidia_smi(text: str) -> list[dict]:
    """Parse nvidia-smi CSV output: index,name,memory.total,pci.bus_id."""
    gpus: list[dict] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            idx = int(parts[0])
            name = parts[1]
            vram_mib = int(float(parts[2]))
        except ValueError:
            continue
        bus = parts[3].lower() if len(parts) >= 4 else ""
        # nvidia-smi often prints 00000000:01:00.0 -> normalize to 0000:01:00.0
        if len(bus) == 16 and bus.startswith("0000"):
            bus = bus[4:]
        gpus.append({
            "name": name,
            "vendor": "nvidia",
            "kind": "discrete",
            "vram_bytes": vram_mib * MIB,
            "gtt_bytes": 0,
            "pci_bus": bus,
            "vulkan_index": None,
            "cuda_index": idx,
            "backends": ["cuda"],
            "is_external": False,
            "source": "nvidia-smi",
        })
    return gpus


def parse_windows_adapters(video_controllers: list[dict], registry_entries: list[dict]) -> list[dict]:
    """Merge active Win32_VideoController (Status=OK) with HKLM display registry memory sizes."""
    reg_mem: dict[str, int] = {}
    for entry in registry_entries:
        desc = (entry.get("DriverDesc") or "").strip()
        if not desc:
            continue
        qw = entry.get("qwMemorySize")
        ms = entry.get("MemorySize")
        val = 0
        for raw in (qw, ms):
            if isinstance(raw, (int, float)) and raw > 0:
                val = max(val, int(raw))
            elif isinstance(raw, str) and raw.strip().isdigit():
                val = max(val, int(raw.strip()))
        key = desc.lower()
        reg_mem[key] = max(reg_mem.get(key, 0), val)

    gpus: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for vc in video_controllers:
        status = (vc.get("Status") or "").strip().upper()
        if status and status != "OK":
            continue
        name = (vc.get("Name") or "").strip()
        if not name or _is_virtual_adapter(name):
            continue
        pnp = (vc.get("PNPDeviceID") or "").strip()
        dedup_key = (name.lower(), pnp.lower())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        adapter_ram = 0
        raw_ram = vc.get("AdapterRAM")
        if isinstance(raw_ram, (int, float)) and raw_ram > 0:
            adapter_ram = int(raw_ram)
        vram = max(reg_mem.get(name.lower(), 0), adapter_ram)

        vendor_hex = ""
        vm = re.search(r"VEN_([0-9A-Fa-f]{4})", pnp)
        if vm:
            vendor_hex = f"0x{vm.group(1).lower()}"
        vendor = _vendor_from_id_or_name(vendor_hex, name)
        kind = classify_gpu_kind(name, vendor, vram)
        backends = ["cuda"] if vendor == "nvidia" else ["vulkan"]
        gpus.append({
            "name": name,
            "vendor": vendor,
            "kind": kind,
            "vram_bytes": vram,
            "gtt_bytes": 0,
            "pci_bus": pnp,
            "vulkan_index": None,
            "cuda_index": None,
            "backends": backends,
            "is_external": False,
            "source": "wmi+registry",
        })
    return gpus


# ------------------------------------------------------------------ detection
def _merge_nvidia_and_vulkan(gpus: list[dict], nv_gpus: list[dict], vk_gpus: list[dict]) -> list[dict]:
    """Merge nvidia-smi and vulkaninfo findings into the GPU list without duplicating."""
    for nv in nv_gpus:
        matched = None
        for g in gpus:
            if nv["pci_bus"] and g.get("pci_bus") and nv["pci_bus"] == g["pci_bus"]:
                matched = g
                break
            if g.get("vendor") == "nvidia" and (
                nv["name"].lower() in g["name"].lower() or g["name"].lower() in nv["name"].lower()
            ):
                matched = g
                break
        if matched is not None:
            matched["name"] = nv["name"]
            matched["vendor"] = "nvidia"
            matched["kind"] = "discrete"
            matched["vram_bytes"] = max(matched.get("vram_bytes", 0), nv["vram_bytes"])
            matched["cuda_index"] = nv["cuda_index"]
            if "cuda" not in matched["backends"]:
                matched["backends"].insert(0, "cuda")
            matched["source"] += "+nvidia-smi"
        else:
            gpus.append(nv)

    for vk in vk_gpus:
        vk_name = vk.get("deviceName", "")
        vk_vendor = _vendor_from_id_or_name("", vk_name)
        vk_kind = classify_gpu_kind(vk_name, vk_vendor, 0, vk.get("deviceType"))
        matched = None
        for g in gpus:
            if g.get("vulkan_index") is not None:
                continue
            if g.get("vendor") == vk_vendor and (
                g.get("kind") == vk_kind
                or len([x for x in gpus if x.get("vendor") == vk_vendor]) == 1
            ):
                matched = g
                break
        if matched is not None:
            if vk_name and (not matched["name"] or "Device " in matched["name"]):
                matched["name"] = vk_name
            matched["kind"] = vk_kind
            matched["vulkan_index"] = vk["vulkan_index"]
            if "vulkan" not in matched["backends"]:
                matched["backends"].append("vulkan")
            matched["source"] += "+vulkaninfo"
        else:
            gpus.append({
                "name": vk_name or "Vulkan GPU",
                "vendor": vk_vendor,
                "kind": vk_kind,
                "vram_bytes": 0,
                "gtt_bytes": 0,
                "pci_bus": "",
                "vulkan_index": vk["vulkan_index"],
                "cuda_index": None,
                "backends": ["vulkan"],
                "is_external": False,
                "source": "vulkaninfo",
            })

    has_igpu = any(g["kind"] == "integrated" for g in gpus)
    for g in gpus:
        if has_igpu and g["kind"] == "discrete":
            g.setdefault("is_external", False)
    return gpus


def detect_linux() -> dict:
    total_ram, avail_ram = 0, 0
    try:
        total_ram, avail_ram = parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass

    rc_lspci, out_lspci = _run(["lspci", "-nn", "-D"])
    lspci_map = parse_lspci(out_lspci) if rc_lspci == 0 else {}

    gpus: list[dict] = []
    drm_root = Path("/sys/class/drm")
    seen_bus: set[str] = set()
    if drm_root.is_dir():
        for card in sorted(drm_root.glob("card[0-9]*")):
            if "-" in card.name:
                continue
            dev = card / "device"
            if not dev.is_dir():
                continue
            real = str(dev.resolve())
            m_bus = re.search(r"([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])$", real)
            pci_bus = m_bus.group(1).lower() if m_bus else ""
            if pci_bus and pci_bus in seen_bus:
                continue
            if pci_bus:
                seen_bus.add(pci_bus)

            def _read_txt(p: Path) -> str:
                try:
                    return p.read_text(encoding="utf-8").strip()
                except OSError:
                    return ""

            vendor_hex = _read_txt(dev / "vendor")
            vram_txt = _read_txt(dev / "mem_info_vram_total")
            gtt_txt = _read_txt(dev / "mem_info_gtt_total")
            vram = int(vram_txt) if vram_txt.isdigit() else 0
            gtt = int(gtt_txt) if gtt_txt.isdigit() else 0
            lspci_info = lspci_map.get(pci_bus, {})
            name = lspci_info.get("name") or f"DRM {card.name} ({vendor_hex})"
            if _is_virtual_adapter(name):
                continue
            vendor = _vendor_from_id_or_name(vendor_hex, name)
            is_ext = "thunderbolt" in real.lower() or "usb4" in real.lower()
            kind = classify_gpu_kind(name, vendor, vram)
            backends = ["cuda"] if vendor == "nvidia" else ["vulkan"]
            gpus.append({
                "name": name,
                "vendor": vendor,
                "kind": kind,
                "vram_bytes": vram,
                "gtt_bytes": gtt,
                "pci_bus": pci_bus,
                "vulkan_index": None,
                "cuda_index": None,
                "backends": backends,
                "is_external": is_ext,
                "source": "sysfs",
            })

    for bus, info in lspci_map.items():
        if bus in seen_bus or _is_virtual_adapter(info["name"]):
            continue
        vendor = info["vendor"]
        gpus.append({
            "name": info["name"],
            "vendor": vendor,
            "kind": classify_gpu_kind(info["name"], vendor, 0),
            "vram_bytes": 0,
            "gtt_bytes": 0,
            "pci_bus": bus,
            "vulkan_index": None,
            "cuda_index": None,
            "backends": ["cuda"] if vendor == "nvidia" else ["vulkan"],
            "is_external": False,
            "source": "lspci",
        })

    nv_gpus: list[dict] = []
    if shutil.which("nvidia-smi"):
        rc, out = _run(["nvidia-smi", "--query-gpu=index,name,memory.total,pci.bus_id",
                        "--format=csv,noheader,nounits"])
        if rc == 0:
            nv_gpus = parse_nvidia_smi(out)

    vk_gpus: list[dict] = []
    if shutil.which("vulkaninfo"):
        rc, out = _run(["vulkaninfo", "--summary"], timeout=6.0)
        if rc == 0:
            vk_gpus = parse_vulkaninfo(out)

    gpus = _merge_nvidia_and_vulkan(gpus, nv_gpus, vk_gpus)

    if shutil.which("rocm-smi"):
        rc, _ = _run(["rocm-smi", "--showproductname"])
        if rc == 0:
            for g in gpus:
                if g["vendor"] == "amd" and g["kind"] == "discrete" and "rocm" not in g["backends"]:
                    g["backends"].insert(0, "rocm")

    backends = sorted({b for g in gpus for b in g.get("backends", [])} | {"cpu"})
    return {
        "platform": "linux",
        "total_ram_bytes": total_ram,
        "avail_ram_bytes": avail_ram,
        "gpus": gpus,
        "backends": backends,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }


def _windows_ram_bytes() -> tuple[int, int]:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return int(stat.ullTotalPhys), int(stat.ullAvailPhys)
    return 0, 0


def detect_windows() -> dict:
    total_ram, avail_ram = _windows_ram_bytes()
    ps_script = (
        "$vcs = @(Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | "
        "Select-Object Name, Status, AdapterRAM, PNPDeviceID); "
        "$regs = @(Get-ChildItem 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}' "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "$p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue; "
        "if ($p.DriverDesc) { [PSCustomObject]@{ DriverDesc=$p.DriverDesc; "
        "qwMemorySize=$p.'HardwareInformation.qwMemorySize'; MemorySize=$p.'HardwareInformation.MemorySize' } } }); "
        "@{ vcs=$vcs; regs=$regs } | ConvertTo-Json -Depth 4 -Compress"
    )
    pwsh = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    rc, out = _run([pwsh, "-NoProfile", "-Command", ps_script], timeout=10.0)
    vcs, regs = [], []
    if rc == 0 and out.strip():
        try:
            data = json.loads(out)
            raw_vcs = data.get("vcs") or []
            raw_regs = data.get("regs") or []
            vcs = raw_vcs if isinstance(raw_vcs, list) else [raw_vcs]
            regs = raw_regs if isinstance(raw_regs, list) else [raw_regs]
        except json.JSONDecodeError:
            pass

    gpus = parse_windows_adapters(vcs, regs)

    nv_bin = shutil.which("nvidia-smi")
    if not nv_bin:
        for cand in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.isfile(cand):
                nv_bin = cand
                break
    nv_gpus: list[dict] = []
    if nv_bin:
        rc, out = _run([nv_bin, "--query-gpu=index,name,memory.total,pci.bus_id",
                        "--format=csv,noheader,nounits"])
        if rc == 0:
            nv_gpus = parse_nvidia_smi(out)

    vk_gpus: list[dict] = []
    if shutil.which("vulkaninfo"):
        rc, out = _run(["vulkaninfo", "--summary"], timeout=6.0)
        if rc == 0:
            vk_gpus = parse_vulkaninfo(out)

    gpus = _merge_nvidia_and_vulkan(gpus, nv_gpus, vk_gpus)
    backends = sorted({b for g in gpus for b in g.get("backends", [])} | {"cpu"})
    return {
        "platform": "windows",
        "total_ram_bytes": total_ram,
        "avail_ram_bytes": avail_ram,
        "gpus": gpus,
        "backends": backends,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }


def detect_hardware() -> dict:
    sys_name = platform.system().lower()
    if sys_name == "windows" or os.name == "nt":
        return detect_windows()
    if sys_name == "linux":
        return detect_linux()
    return {
        "platform": sys_name,
        "total_ram_bytes": 0,
        "avail_ram_bytes": 0,
        "gpus": [],
        "backends": ["cpu"],
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }


# ------------------------------------------------------------------ profile selection
def select_profile(hw: dict, edition: str | None = None) -> dict:
    """Choose an inference profile and Ollama/llama.cpp settings from detected hardware."""
    plat = hw.get("platform") or ("windows" if os.name == "nt" else "linux")
    total_gib = (hw.get("total_ram_bytes") or 0) / GIB
    avail_gib = (hw.get("avail_ram_bytes") or 0) / GIB
    gpus = list(hw.get("gpus") or [])

    discrete = sorted(
        [g for g in gpus if g.get("kind") == "discrete"],
        key=lambda g: (g.get("vram_bytes", 0), 1 if g.get("vendor") == "nvidia" else 0),
        reverse=True,
    )
    integrated = sorted(
        [g for g in gpus if g.get("kind") == "integrated"],
        key=lambda g: g.get("vram_bytes", 0),
        reverse=True,
    )

    ollama_env: dict[str, str | None] = {
        "CUDA_VISIBLE_DEVICES": None,
        "GGML_VK_VISIBLE_DEVICES": None,
    }
    llama_env: dict[str, str] = {}

    if discrete:
        selected = discrete[0]
        vram_gib = (selected.get("vram_bytes") or 0) / GIB
        if selected.get("vendor") == "nvidia":
            backend = "cuda"
            ollama_env["OLLAMA_IGPU_ENABLE"] = "0"
            ollama_env["OLLAMA_VULKAN"] = None
            if selected.get("cuda_index") is not None:
                val = str(selected["cuda_index"])
                ollama_env["CUDA_VISIBLE_DEVICES"] = val
                llama_env["CUDA_VISIBLE_DEVICES"] = val
        elif "rocm" in selected.get("backends", []) and plat == "linux":
            backend = "rocm"
            ollama_env["OLLAMA_IGPU_ENABLE"] = "0"
            ollama_env["OLLAMA_VULKAN"] = None
        else:
            backend = "vulkan"
            ollama_env["OLLAMA_VULKAN"] = "1"
            ollama_env["OLLAMA_IGPU_ENABLE"] = "0"
            if selected.get("vulkan_index") is not None and len(gpus) > 1:
                val = str(selected["vulkan_index"])
                ollama_env["GGML_VK_VISIBLE_DEVICES"] = val
                llama_env["GGML_VK_VISIBLE_DEVICES"] = val

        if vram_gib >= 20.0:
            rec_model, ctx, keep_alive = "qwen3.6:35b", "32768", "-1"
        elif vram_gib >= 8.0:
            rec_model, ctx, keep_alive = "qwen3-vl:8b", "16384", "5m"
        else:
            rec_model, ctx, keep_alive = "qwen3-vl:4b", "8192", "60s"

        ollama_env["OLLAMA_CONTEXT_LENGTH"] = ctx
        ollama_env["OLLAMA_KEEP_ALIVE"] = keep_alive
        if plat == "windows":
            ollama_env["OLLAMA_MAX_LOADED_MODELS"] = "1"
            ollama_env["OLLAMA_NUM_PARALLEL"] = "1"
        profile_name = "discrete_gpu"
        llama_ngl = 99
        reason = (f"Discrete/external GPU detected ({selected['name']}, "
                  f"{vram_gib:.1f} GB VRAM); preferring {backend.upper()} over integrated graphics.")
    elif integrated:
        selected = integrated[0]
        backend = "vulkan"
        ollama_env["OLLAMA_VULKAN"] = "1"
        ollama_env["OLLAMA_IGPU_ENABLE"] = "1"
        llama_ngl = 99
        if total_gib >= 24.0:
            profile_name = "igpu_high_ram"
            rec_model = "qwen3.6:35b"
            if plat == "windows":
                ollama_env["OLLAMA_MAX_LOADED_MODELS"] = "1"
                ollama_env["OLLAMA_NUM_PARALLEL"] = "1"
                if edition == "VL-4B":
                    ollama_env["OLLAMA_CONTEXT_LENGTH"] = "4096"
                    ollama_env["OLLAMA_KEEP_ALIVE"] = "60s"
            else:
                ollama_env["OLLAMA_CONTEXT_LENGTH"] = "32768"
                ollama_env["OLLAMA_KEEP_ALIVE"] = "-1"
            reason = (f"Integrated GPU ({selected['name']}) with {total_gib:.1f} GB system RAM; "
                      f"using Vulkan iGPU acceleration.")
        else:
            profile_name = "igpu_low_ram"
            rec_model = "qwen3-vl:4b" if total_gib < 12.0 else "qwen3-vl:8b"
            ctx = "4096" if total_gib < 12.0 else "8192"
            ollama_env["OLLAMA_MAX_LOADED_MODELS"] = "1"
            ollama_env["OLLAMA_NUM_PARALLEL"] = "1"
            ollama_env["OLLAMA_CONTEXT_LENGTH"] = ctx
            ollama_env["OLLAMA_KEEP_ALIVE"] = "60s"
            reason = (f"Integrated GPU ({selected['name']}) with limited RAM ({total_gib:.1f} GB total, "
                      f"{avail_gib:.1f} GB free); using compact context and single-model limit.")
    else:
        selected = None
        profile_name = "cpu_only"
        backend = "cpu"
        rec_model = "qwen3-vl:4b"
        llama_ngl = 0
        ollama_env["OLLAMA_VULKAN"] = None
        ollama_env["OLLAMA_IGPU_ENABLE"] = "0"
        ollama_env["OLLAMA_MAX_LOADED_MODELS"] = "1"
        ollama_env["OLLAMA_NUM_PARALLEL"] = "1"
        ollama_env["OLLAMA_CONTEXT_LENGTH"] = "4096"
        ollama_env["OLLAMA_KEEP_ALIVE"] = "60s"
        reason = "No supported GPU detected; falling back to CPU mode."

    return {
        "profile": profile_name,
        "backend": backend,
        "selected_gpu": selected,
        "recommended_model": rec_model,
        "ollama_env": ollama_env,
        "llama_ngl": llama_ngl,
        "llama_env": llama_env,
        "reason": reason,
        "total_ram_gb": round(total_gib, 1),
        "avail_ram_gb": round(avail_gib, 1),
        "edition": edition,
        "platform": plat,
    }


# ------------------------------------------------------------------ low-RAM guard
def estimate_model_ram_bytes(model_name_or_path: str) -> int:
    """Estimate memory needed to load a model tag or GGUF path."""
    if model_name_or_path and os.path.isfile(model_name_or_path):
        try:
            return int(os.path.getsize(model_name_or_path) * 1.15)
        except OSError:
            pass
    low = (model_name_or_path or "").lower()
    if any(t in low for t in ("35b", "32b", "30b", "27b")):
        return int(18.0 * GIB)
    if any(t in low for t in ("14b", "12b")):
        return int(9.0 * GIB)
    if any(t in low for t in ("8b", "7b", "9b")):
        return int(4.5 * GIB)
    if any(t in low for t in ("4b", "3b")):
        return int(2.2 * GIB)
    if any(t in low for t in ("1.5b", "1b", "0.5b")):
        return int(1.2 * GIB)
    return int(2.0 * GIB)


def check_free_ram_for_model(model_name_or_path: str, profile: dict | None = None,
                             avail_ram_bytes: int | None = None) -> tuple[bool, str]:
    """Return (ok, warning_message). Prevents stalling on low-RAM iGPU/CPU machines."""
    required = estimate_model_ram_bytes(model_name_or_path)
    if profile and profile.get("profile") == "discrete_gpu":
        gpu = profile.get("selected_gpu") or {}
        if (gpu.get("vram_bytes") or 0) >= required:
            return True, ""
    if avail_ram_bytes is None:
        hw = detect_hardware()
        avail_ram_bytes = hw.get("avail_ram_bytes", 0)
    if not avail_ram_bytes or avail_ram_bytes <= 0:
        return True, ""
    if avail_ram_bytes < required:
        label = os.path.basename(model_name_or_path) if model_name_or_path else "this model"
        return False, (
            f"Not enough free memory to load {label} "
            f"({avail_ram_bytes / GIB:.1f} GB free, need about {required / GIB:.1f} GB). "
            f"Close other apps or unload another model first."
        )
    return True, ""


# ------------------------------------------------------------------ persistence
def state_file_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Albert"
    else:
        base = Path.home() / ".config" / "hippocampus"
    return base / "gpu_profile.json"


def _ollama_is_running(host: str = "127.0.0.1", port: int = 11434) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def _persist_windows_user_env(ollama_env: dict[str, str | None]) -> tuple[bool, list[str]]:
    """Write/delete managed Ollama keys in HKCU Environment and broadcast WM_SETTINGCHANGE."""
    import winreg

    changed_keys: list[str] = []
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        for name, desired in ollama_env.items():
            if name not in MANAGED_OLLAMA_KEYS:
                continue
            try:
                current, _ = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                current = None
            if desired is None:
                if current is not None:
                    winreg.DeleteValue(key, name)
                    changed_keys.append(f"-{name}")
                os.environ.pop(name, None)
            else:
                if current != desired:
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, desired)
                    changed_keys.append(f"{name}={desired}")
                os.environ[name] = desired

    if changed_keys:
        try:
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            ctypes.windll.user32.SendMessageTimeoutW(
                HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
                SMTO_ABORTIFHUNG, 2000, None
            )
        except Exception:
            pass
    return bool(changed_keys), changed_keys


def _parse_systemd_override(text: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r'^\s*Environment\s*=\s*"?([A-Za-z_][A-Za-z0-9_]*)=(.*?)"?\s*$', line)
        if m:
            env[m.group(1)] = m.group(2)
    return env


def _render_systemd_override(env_map: dict[str, str]) -> str:
    lines = ["[Service]"]
    for k, v in env_map.items():
        lines.append(f'Environment="{k}={v}"')
    return "\n".join(lines) + "\n"


def _persist_linux_systemd(ollama_env: dict[str, str | None], apply_system: bool = False) -> dict:
    override_path = Path("/etc/systemd/system/ollama.service.d/override.conf")
    existing: dict[str, str] = {}
    if override_path.is_file():
        try:
            existing = _parse_systemd_override(override_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass

    desired = dict(existing)
    for k, v in ollama_env.items():
        if k not in MANAGED_OLLAMA_KEYS:
            continue
        if v is None:
            desired.pop(k, None)
        else:
            desired[k] = v

    for k, v in ollama_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

    staged = Path.home() / ".config" / "hippocampus" / "ollama-override.conf"
    try:
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(_render_systemd_override(desired), encoding="utf-8")
    except OSError:
        pass

    if desired == existing and override_path.is_file():
        return {"persisted": True, "changed": False, "changed_keys": [],
                "note": "System Ollama override already matches this GPU profile."}

    changed_keys = [
        f"{k}={desired[k]}" if k in desired else f"-{k}"
        for k in sorted(set(desired) | set(existing))
        if desired.get(k) != existing.get(k)
    ]

    if apply_system and _run(["sudo", "-n", "true"], timeout=3.0)[0] == 0:
        _run(["sudo", "-n", "mkdir", "-p", str(override_path.parent)], timeout=5.0)
        if override_path.is_file():
            _run(["sudo", "-n", "cp", str(override_path), f"{override_path}.bak-gpuswitch"], timeout=5.0)
        rc_cp, _ = _run(["sudo", "-n", "cp", str(staged), str(override_path)], timeout=5.0)
        if rc_cp == 0:
            _run(["sudo", "-n", "systemctl", "daemon-reload"], timeout=10.0)
            return {"persisted": True, "changed": True, "changed_keys": changed_keys,
                    "note": "Updated /etc/systemd/system/ollama.service.d/override.conf."}

    return {
        "persisted": False,
        "changed": False,
        "changed_keys": changed_keys,
        "note": (f"System Ollama override differs ({', '.join(changed_keys)}). "
                 f"Staged at {staged}; install with sudo to apply on next Ollama restart."),
    }


def apply_profile(persist: bool = True, edition: str | None = None,
                  apply_system: bool = False) -> dict:
    """Detect hardware, pick profile, optionally persist Ollama env, and save state JSON."""
    if edition is None:
        edition = _read_local_edition()
    hw = detect_hardware()
    prof = select_profile(hw, edition=edition)

    persistence = {"persisted": False, "changed": False, "changed_keys": [], "note": ""}
    if persist:
        if os.name == "nt":
            try:
                changed, keys = _persist_windows_user_env(prof["ollama_env"])
                persistence = {
                    "persisted": True,
                    "changed": changed,
                    "changed_keys": keys,
                    "note": ("Updated Windows User environment for Ollama."
                             if changed else "Windows User environment already matches this GPU profile."),
                }
            except Exception as e:
                persistence["note"] = f"Could not persist Windows User env: {e}"
        else:
            persistence = _persist_linux_systemd(prof["ollama_env"], apply_system=apply_system)

    ollama_running = _ollama_is_running()
    restart_needed = bool(persistence.get("changed")) and ollama_running
    result = {
        "hardware": hw,
        "profile": prof,
        "persistence": persistence,
        "ollama_running": ollama_running,
        "restart_needed": restart_needed,
        "summary": format_summary(prof, restart_needed=restart_needed),
    }

    try:
        sf = state_file_path()
        sf.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(sf.parent), prefix=".gpu_profile.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        os.replace(tmp, sf)
    except OSError:
        pass

    return result


def _read_local_edition() -> str | None:
    candidates = [
        Path(__file__).resolve().parent / "windows" / "installer" / "edition.json",
    ]
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates.append(local / "Albert" / "app" / "windows" / "installer" / "edition.json")
    for p in candidates:
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8")).get("edition")
            except Exception:
                pass
    return None


def load_cached_status(max_age_sec: float = 30.0) -> dict:
    """Return cached gpu_profile.json if fresh, else run read-only detection."""
    sf = state_file_path()
    if sf.is_file():
        try:
            age = datetime.now(timezone.utc).timestamp() - sf.stat().st_mtime
            if age <= max_age_sec:
                return json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            pass
    hw = detect_hardware()
    prof = select_profile(hw, edition=_read_local_edition())
    return {
        "hardware": hw,
        "profile": prof,
        "persistence": {"persisted": False, "changed": False, "changed_keys": [], "note": ""},
        "ollama_running": _ollama_is_running(),
        "restart_needed": False,
        "summary": format_summary(prof, restart_needed=False),
    }


def format_summary(prof: dict, restart_needed: bool = False) -> str:
    gpu = prof.get("selected_gpu")
    if gpu:
        vram_gib = (gpu.get("vram_bytes") or 0) / GIB
        vram_txt = f", {vram_gib:.1f} GB VRAM" if vram_gib > 0 else ""
        gpu_txt = f"{gpu['name']} ({gpu['kind']}{vram_txt})"
    else:
        gpu_txt = "none (CPU)"
    line = (f"GPU: {gpu_txt} | Backend: {prof['backend']} | "
            f"Profile: {prof['profile']} | RAM: {prof['avail_ram_gb']}/{prof['total_ram_gb']} GB free")
    if restart_needed:
        line += " | Ollama restart needed to pick up updated GPU settings"
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Albert GPU switch")
    parser.add_argument("--apply", action="store_true",
                        help="Detect GPU, pick profile, and persist Ollama environment settings.")
    parser.add_argument("--apply-system", action="store_true",
                        help="On Linux, also update /etc/systemd/system/ollama.service.d/override.conf via sudo -n.")
    parser.add_argument("--status", action="store_true", help="Print a one-line GPU and profile summary.")
    parser.add_argument("--json", action="store_true", help="Output full JSON result.")
    parser.add_argument("--edition", help="Override edition name (35B, V1-8, VL-4B).")
    parser.add_argument("--quiet", action="store_true", help="Print only the summary line (or nothing with --json).")
    args = parser.parse_args(argv)

    if args.apply:
        res = apply_profile(persist=True, edition=args.edition, apply_system=args.apply_system)
    else:
        hw = detect_hardware()
        prof = select_profile(hw, edition=args.edition or _read_local_edition())
        res = {
            "hardware": hw,
            "profile": prof,
            "persistence": {"persisted": False, "changed": False, "changed_keys": [], "note": "dry-run"},
            "ollama_running": _ollama_is_running(),
            "restart_needed": False,
            "summary": format_summary(prof, restart_needed=False),
        }

    if args.json:
        print(json.dumps(res, indent=2))
    elif args.status or args.quiet:
        print(res["summary"])
    else:
        print(res["summary"])
        print("Reason:", res["profile"]["reason"])
        if res["persistence"].get("note"):
            print("Persistence:", res["persistence"]["note"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
