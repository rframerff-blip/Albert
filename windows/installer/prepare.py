"""Assemble the two embedded archives; no model, profile or database content."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import zipfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
VECTOR_FILES = ("LICENSE", "vector.dll", "vector.control", "vector--1.0.0.sql")
SCRIPTS = ("Install.ps1", "Launch.ps1", "Database.ps1", "Models.ps1", "Packages.ps1", "Tailscale.ps1", "roles.py")
EDITIONS = {
    "35B": {"model": "qwen3.6:35b", "helper": "qwen2.5:latest", "ramGB": 32, "freeGiB": 55},
    "V1-8": {
        "model": "qwen3-vl:8b", "helper": "qwen2.5:latest", "ramGB": 16, "freeGiB": 40,
        "warning": "8B performance notice: Compared with 35B, complex answers, command selection "
                   "and image reading may be less accurate. Low memory can slow responses. "
                   "Verify important results before acting.",
    },
    "VL-4B": {
        "model": "qwen3-vl:4b", "helper": "qwen2.5:1.5b", "ramGB": 8, "freeGiB": 34,
        "warning": "VL-4B performance notice: Experimental on 8 GB RAM. Smaller models may "
                   "misunderstand commands, miss image details or give less accurate answers than "
                   "8B or 35B. Speech, OCR and large documents can cause slowdowns or out-of-memory "
                   "errors. Close other apps and verify important results before acting.",
    },
}


def sources():
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT)
    for name in tracked.decode().split("\0"):
        if name and ("/" not in name or name.startswith(("blueprints/", "money_machine/", "voice/"))):
            yield name
    spec = ast.parse((ROOT / "windows/Albert.spec").read_text(encoding="utf-8"))
    resources = next(ast.literal_eval(n.value) for n in spec.body if isinstance(n, ast.Assign)
                     and getattr(n.targets[0], "id", None) == "resources")
    yield from resources
    init = (ROOT / "windows/initialize.sql").read_text(encoding="utf-8")
    yield from re.findall(r"^\\ir \.\./([\w/]+\.sql)$", init, re.M)
    yield "requirements.txt"
    yield "voice/windows_kokoro.py"
    yield "scripts/gmail_auth.py"  # gmail_reader.py tells the user to run it
    yield "LICENSE"  # GNU GPL v3, installed as app/LICENSE
    yield "README.md"  # includes the license section
    for name in ("Environment.ps1", "Setup-Albert.ps1", "Start-Albert.ps1", "Setup-Voice.ps1",
                 "Start-Voice.ps1", "requirements.txt", "requirements-paddle.txt", "initialize.sql",
                 "Initialize-Database.ps1", "seed_examples.py"):
        yield "windows/" + name
    for name in SCRIPTS:
        yield "windows/installer/" + name


def prepare(vector, kit, edition="35B"):
    settings = {"edition": edition, **EDITIONS[edition]}
    for script in HERE.glob("*.ps1"):
        pins = re.findall(r"Get-PackageFile (?:'https://[^']+'|\$url)\s+`?\s*'([^']+)'",
                          script.read_text(encoding="utf-8"))
        if any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in pins):
            raise ValueError(f"Missing or invalid SHA-256 pin in {script.name}")
    kit.mkdir(parents=True, exist_ok=True)
    for file in ("Build.ps1", "Setup.cs", "Test-Core.ps1", "Test-Models.ps1", "Test-Packages.ps1"):
        shutil.copyfile(HERE / file, kit / file)
    for stage in ("machine", "user"):
        with zipfile.ZipFile(kit / f"{stage}.zip", "w", zipfile.ZIP_DEFLATED) as z:
            for name in ("Packages.ps1", "Machine.ps1" if stage == "machine" else "Bootstrap.ps1"):
                z.write(HERE / name, name)
            if stage == "machine":
                continue
            z.writestr("app/windows/installer/edition.json", json.dumps(settings) + "\n")
            for name in sorted(set(sources())):
                file = ROOT / name
                if file.resolve() != file or not file.is_file():
                    raise ValueError(f"Not a regular project file: {name}")
                z.write(file, "app/" + name)
            for name in VECTOR_FILES:
                z.write(vector / name, "app/windows/installer/vector/" + name)
    for path in sorted(kit.glob("*.zip")):
        print(path, hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("vector", type=Path, help="Reviewed x64 pgvector 1.0.0 build for PostgreSQL 18")
    parser.add_argument("--edition", choices=EDITIONS, default="35B")
    parser.add_argument("--kit", type=Path, help="Override build/AlbertKit/<edition>")
    parser.add_argument("--postgres", type=Path, help="Optionally stage the portable PostgreSQL ZIP for testing")
    args = parser.parse_args()
    kit = args.kit or ROOT / "build/AlbertKit" / args.edition
    prepare(args.vector, kit, args.edition)
    if args.postgres:
        downloads = kit / "downloads"
        downloads.mkdir(exist_ok=True)
        shutil.copyfile(args.postgres, downloads / "postgresql-18.7-4-windows-x64-binaries.zip")
