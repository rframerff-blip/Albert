# Albert

Albert is a free, private personal assistant for Windows. It keeps notes, health records, receipts, documents and other records in a local database, and it answers questions with local Qwen AI models, so everyday records stay on your computer. You can type or talk to Albert.

This repository is the source used to build the public Windows installers.

## Download

- Windows installers: https://github.com/rframerff-blip/Albert-Installers/releases
- Linux edition source: https://github.com/rframerff-blip/Albert-Linux
- Albert page: https://life-mattersfaith.net/albert.html

## Build the installers

On Linux or another machine with Python, prepare an edition kit with `windows/installer/prepare.py`, passing the reviewed pgvector files in `windows/installer/vector`. On Windows, build the kit with `windows/installer/Build.ps1`. See `windows/installer/README.md`.

The `windows/installer/edition.json` file in this repository is the 35B edition settings shipped in AlbertSetup35B.exe. `prepare.py` writes the matching settings for the V1-8 and VL-4B editions.

## License

Albert is licensed under the GNU General Public License v3.0 or later (GPL-3.0-or-later). See LICENSE. Copyright (C) 2026 Randal Frame.

**Example data notice:** Fresh Windows installations ship with two clearly fictional [Example] records per user-data area and two [Example] playlists for demonstration only. They do not represent real people or real medical or financial data, and are safe to delete.
