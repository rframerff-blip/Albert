# Albert installers — Windows 11 x64 previews

## Edition changes — 17 December 2026

- **AlbertSetup35B.exe** is the original release, unchanged. It uses
  `qwen3.6:35b`. Allow 55 GiB free and plan for 32 GB RAM.
- **AlbertSetupV1-8.exe** uses [qwen3-vl:8b](https://ollama.com/library/qwen3-vl:8b)
  instead. Allow 40 GiB free. This edition targets 16 GB RAM; actual
  inference and performance on a 16 GB PC have not been verified.
  **8B performance notice:** Compared with 35B, complex answers, command
  selection and image reading may be less accurate. Low memory can slow responses.
- **AlbertSetupVL-4B.exe** uses [qwen3-vl:4b](https://ollama.com/library/qwen3-vl:4b)
  and [qwen2.5:1.5b](https://ollama.com/library/qwen2.5:1.5b). Allow 34 GiB free.
  **VL-4B performance notice:** Experimental on 8 GB RAM. Expect more errors
  interpreting commands, answering questions or reading image details than
  with larger models. Speech, OCR and large documents can cause severe
  slowdowns or memory errors. Close other apps and verify important results.

The smaller installers show the warning at setup and save it in `Next steps.txt`.
The launcher sets `ALBERT_MODEL` and `VISION_MODEL` for chat, voice commands,
purchasing, list helpers and image reading. The VL-4B edition uses the 1.5B
helper for both intent recognition and text extraction from lab reports and
receipts. The larger editions use `qwen2.5:latest`. Explicit settings take
precedence. No database, persona or UI changes are required.

**VL-4B voice:** Voice starts with Albert. Full setup starts it as the last
step, after Albert is running, and the last lines of `Next steps.txt` explain
the memory cost. If the computer slows down or runs out of memory, click
**Stop Albert Voice** on the desktop or in **Start → Albert**. That stops
speech only and leaves Albert running. Voice then stays off on later Albert
starts until **Start Albert Voice** is clicked.
It requests one model at a time, a 4,096-token context and a 60-second idle
timeout when starting Ollama. An already-running Ollama server keeps its own
settings. The intent helper gets a 60-second timeout for cold starts and is
released after classification instead of staying pinned.

**Choose one installer per Windows profile.** They use the same Albert
folder, database and shortcut. Installing the other edition changes the
active defaults; it does not create a second independent copy or delete
previous model downloads. Close Albert and back up data before switching.

Copy the chosen EXE from `dist` to a local Windows folder. Double-click it
**normally** from the account that will use Albert. Approve Windows elevation
for missing system software. Do not use “Run as administrator” for the whole
install. This private build is unsigned; verify its SHA-256 against the
builder's copy before running it. Do not disable Windows protections.

Use a fresh profile with no other Albert installation or configured accounts.
This package uses generic defaults: database name `albert`, a persona that
addresses "the user", and empty Money rules. Setup writes `HIPPO_DB` into
`~/.config/hippocampus/secrets.env`. Albert asks for an optional name on first
start and stores it as `ALBERT_USER_NAME`. Existing installs keep their current
database because the launcher reuses the database already in the private
cluster, or `HIPPO_DB` if that setting is already present. No production
database, learned persona, user inboxes, credentials, model weights or VM
access files are bundled.

## Requirements

- Internet access throughout setup. Allow the free space above on the
  profile drive. Qwen downloads total about 27 GB for 35B, 11 GB for 8B
  or 4.3 GB for VL-4B.
  First use of speech and OCR may download additional assets.
- Leave the setup console open. Installing the Python packages and unpacking
  PostgreSQL can each take several minutes without printing a new line.
- Memory use depends on dedicated GPU memory, context, images and other
  programs. Full mode requests Qwen 2.5 plus only the selected primary
  model. Setup does not switch editions based on available memory.
- An x64 PC with current graphics drivers for Vulkan, a local NTFS profile,
  and permission to install missing system packages. A corporate policy
  blocking unsigned software or PowerShell scripts may require IT deployment.

## What runs

1. The machine stage installs missing Microsoft VC++ x64 runtime, Python
   3.12 x64 and the Python launcher, eSpeak NG and Tailscale. The rest runs
   as the original user, including when someone else approves the UAC prompt.
   PowerShell 7 is used from Program Files or downloaded into Albert's folder.
2. The user stage copies the app, runs `Setup-Albert.ps1` and creates a private
   PostgreSQL 18 server on `127.0.0.1:55432` with pgvector and pg_trgm. It
   creates the database owner and the application, read-only and Money roles,
   tests access and checks MiniLM's 384-dimensional output. No global
   PostgreSQL service, default passfile changes or Visual Studio install.
3. Full mode attempts Grok Bot, llama.cpp, Ollama, the edition's Qwen 2.5 helper and
   the edition's primary model, PaddleOCR, WeSpeaker, Whisper, fast STT and Kokoro.
   The LLM panel can use hard links to Ollama's GGUF files on the same
   NTFS volume. Ollama runs by default; llama.cpp is an alternative, not
   a second automatically loaded copy of the models. Do not edit linked files.
4. Full setup opens Hippocampus at <http://127.0.0.1:5001/> and shows
   `Next steps.txt`. Later, use **Albert** on the desktop or Start menu.
   Leave the server consoles open. Check `/api/voice/health` once speech
   downloads finish. A rendered page alone does not prove speech, OCR or
   inference works. Verify a fictitious note and a sample image before use.

Sign in separately to Tailscale and [Grok](https://grok.com/). The free
Grok chat allowance is **not** API access for Albert's “Ask Grok” or “Push it”
commands. A web shortcut is also in Start → Albert. No sign-in, microphone
consent, voice enrollment, Google authorization, API keys, automatic jobs,
model licensing decisions, remote sharing, or migration of private data
is performed on the user's behalf. Keep Albert local until remote access
and backups have been set up separately.

## Windows 11 VM verification — 17 December 2026

The original 35B executable passed `/Check` and `/Core` under a non-admin account.
The VM already had Python 3.12, VC++ and PowerShell 7. The PostgreSQL ZIP
was pre-staged; a separate Windows download matched its SHA-256. Setup
created an isolated Python environment, a private PostgreSQL 18.7 cluster,
the schema and roles, and verified MiniLM. An initial dual-`psql.exe` path
conflict was fixed and setup resumed without replacing the existing server.
A second `/Core` run reused the initialized database, and the original
Albert instance on port 5001 still responded with HTTP 200.

The installed app served HTTP on a temporary loopback port. Home, Notes,
Patients, LLM, Money Rules, Voice and Calendar returned 200. Warm-up,
384-dimensional embeddings, shortcut targets and hard links for synthetic
model and projector files passed. The source Windows suite passed 39/39.

The V1-8 EXE passed `/Check` and `/Core` on the same test profile. It
reused the database, passed the seven page tests and checked the 8B model
and projector links with synthetic files. The running application reported
`qwen3-vl:8b` for chat, vision and purchasing, and `qwen2.5:latest` for
intent recognition. These checks verify configuration, not model responses.

### VL-4B live results on 8 GB

Both smaller EXEs passed `/Check` and `/Core` with their performance warnings.
VL-4B reused the database, passed the seven page checks, created its voice
shortcut and selected the 1.5B helper for intent, labs and receipts. All 85
Windows tests in the runtime, phrasing and vision suites passed against the
packaged source.

The actual Ollama installer ran silently (0.40.22). The test used verified,
pre-staged model downloads and the installer’s model-linking functions.
With Albert's embeddings resident and speech off, the final 8 GB VM run:

- Recognized “Open the receipts screen” with Qwen 2.5 1.5B in 11 seconds.
- Answered `19 + 23` correctly in 24 seconds.
- Selected `create_note` with the requested note body in 54 seconds.
  The test did not execute the tool or write a note.
- Read `5729` from a generated image in 72 seconds. Windows reported
  495 MiB available after the request.

These are single test cases, not general accuracy or speed estimates.
The first cold helper request hit the old 8-second timeout; the fixed VL-4B
launcher applies 60 seconds. Two initial tests with short output caps
(24 and 128 tokens) produced no answer or tool selection. They passed with
the normal chat budget; other short-budget helpers may still miss requests.

### Limits

The VM has 8 GB RAM and less than 55 GiB free. 35B full mode warned about RAM
and stopped at the disk check as intended. The eSpeak archive was verified
and the llama.cpp binary ran `--version` separately. **Not verified end to
end:** clean-machine elevation and prerequisites, actual Grok or Tailscale
installation, 8B and 35B inference, PaddleOCR, audio, browser launch
from the shortcut, and account integrations.

## Recovery and maintenance

`%LOCALAPPDATA%\Albert` contains `app`, `postgres`, `database`, `downloads`,
`setup.log` and `Next steps.txt`. The application also uses the usual user
profile folders and Ollama's model store.
Do not share the `database` folder: it contains private login files, as
well as all records. Back up records and originals separately before changes.
Do not run `Initialize-Database.ps1` yourself on this installation.

- `/Check` verifies embedded inputs without installing anything. When
  PowerShell 7 exists it also parses the application scripts and checks SQL
  includes. `/Core` installs only the database, application, embeddings,
  shortcuts and essential prerequisites, without opening a browser. Both
  options are for testing or limited machines; double-click runs full setup.
- Exit 0 means the requested steps completed; 2 indicates optional failures
  listed in `Next steps.txt`; other errors stop setup. Close Albert and
  speech before retrying the same installer. It checks cached downloads and
  reuses a completed private cluster. It does not upgrade PostgreSQL or
  migrate an existing schema. A partial schema or port conflict may require
  inspection; never delete an existing database to clear an error.
- Stop Albert and speech with Ctrl+C in their consoles. PostgreSQL runs as
  the user, not as a service. To stop it explicitly after closing Albert:

  ```powershell
  $root = "$env:LOCALAPPDATA\Albert"
  & "$root\postgres\pgsql\bin\pg_ctl.exe" stop -m fast -D "$root\database\data"
  ```

There is no automatic uninstaller. Keep data and model stores when removing
shortcuts. Manage shared software in Windows Settings → Apps.

## Rebuilding

The builder needs Git, Python 3.12 and a reviewed Windows x64 pgvector
1.0.0 build for PostgreSQL 18. Supply `vector.dll`, `vector.control`,
`vector--1.0.0.sql` and the upstream `LICENSE` together in a folder. These
are the installed `lib` and `share/extension` files and the source license.
On a build machine compile pgvector with its `Makefile.win` as documented
upstream; end users need neither a compiler nor Visual Studio.

From the project root run `python windows/installer/prepare.py PATH_TO_FOLDER --edition VL-4B`.
Use `--edition V1-8` or `--edition 35B` for the other builds.
For repeated tests, optionally add `--postgres PATH_TO_EDB_ZIP` to stage
the matching PostgreSQL archive in `downloads` next to the installer. It is
still hash-checked at install time and is not embedded into the EXE.
Copy the relevant `build/AlbertKit/<edition>` folders to Windows.
In each folder, as a standard user with
PowerShell 7 and the .NET Framework 4.x compiler, run `pwsh -File .\Build.ps1`.
It compiles and checks the edition-specific EXE and creates its SHA-256 file.
Copy both files to `dist/`. Run the chosen EXE with `/Core` and then
`pwsh -File .\Test-Core.ps1 -ExpectedModel qwen3-vl:4b` (substitute the appropriate model tag) on a disposable
test profile. The latter checks shortcuts and synthetic GGUF links, then runs
the app in process with a temporary loopback port instead of port 5001.
To test real local inference on that profile, use `pwsh -File .\Test-Models.ps1`.
Add `-Provision` to install Ollama and pull the edition's models after `/Core`.
The test sends synthetic prompts and an image, and does not execute any tool calls.

Versioned binary downloads are SHA-256 checked. Update pins and test on
clean Windows when vendors change their files. Python packages, speech
resources and model tags are resolved online, not an immutable offline kit.
Before distribution, review third-party terms, sign the final executable
with a trusted Windows publisher certificate and test full setup on a
fresh machine with sufficient disk and RAM.

## License

Copyright (C) 2026 Randal Frame

Albert is licensed under the GNU General Public License v3.0 or later
(GPL-3.0-or-later). See LICENSE in the project root.
prepare.py packages LICENSE and README.md into each installer, setup
shows the full GPL text and asks for acceptance before installing, and the
installed copy is %LOCALAPPDATA%\Albert\app\LICENSE.
