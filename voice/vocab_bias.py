#!/usr/bin/env python3
"""vocab_bias.py -- tilt Whisper toward the words Albert actually hears.

faster-whisper takes an --initial-prompt; words in it are far more likely to be
transcribed as themselves ("hematocrit", not "hematocrat"; "Grok", not "Grock").
This script builds that prompt from what is in the database right now:

    analyte names        lab_results.test_name (distinct, most frequent first)
    drug names           drugs.name
    note title words     capitalised words from notes.title (people, places)
    fixed vocabulary     Albert, Claude, Grok, Hippocampus, note, end note ...

and writes ~/voice/vocab.env with ALBERT_STT_PROMPT=... for the albert-stt unit
(EnvironmentFile). Re-run after adding notes or drugs, then:

    systemctl --user restart albert-stt  # on Windows, restart Start-Voice.ps1

Whisper only reads ~200 tokens of prompt, so the list is capped; the most-used
analytes come first. Prints the prompt on Linux so you can see what made the cut.
"""
import os
import re
import shlex
import sys

import psycopg
from psycopg.rows import dict_row
import albert_settings

FIXED = ["Albert", "Claude", "Grok", "Hippocampus", "make a note", "end note", "LDL", "HDL",
         "A1C", "PSA", "TSH", "Ibuprofen", "Vitamin D", "Cholesterol", "Tailscale"]
MAX_WORDS = 90
OUT = os.path.expanduser("~/voice/vocab.env")


def main():
    words = list(FIXED)
    seen = {w.lower() for w in words}

    def add(w):
        w = (w or "").strip()
        if w.isupper() and len(w) > 4:
            w = w.title()                      # TESTOSTERONE -> Testosterone (LDL stays)
        if len(w) >= 3 and w.lower() not in seen and len(words) < MAX_WORDS:
            seen.add(w.lower()); words.append(w)

    db = albert_settings.hippo_db()
    with psycopg.connect(dbname=db, row_factory=dict_row) as conn, conn.cursor() as cur:
        cur.execute("SELECT test_name, count(*) n FROM lab_results GROUP BY test_name ORDER BY n DESC LIMIT 60")
        for r in cur.fetchall():
            add(r["test_name"].split("(")[0].strip())
        cur.execute("SELECT name FROM drugs ORDER BY name")
        for r in cur.fetchall():
            add(r["name"].split("(")[0].strip())
        cur.execute("SELECT title FROM notes ORDER BY updated_at DESC LIMIT 100")
        for r in cur.fetchall():
            for w in re.findall(r"\b[A-Z][a-z]{2,}(?:'s)?\b", r["title"] or ""):
                if w.lower() not in ("the", "and", "list", "note", "weekly", "todo", "phone", "number"):
                    add(w.rstrip("'s").rstrip("'"))
    prompt = "Vocabulary: " + ", ".join(words) + "."
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("ALBERT_STT_PROMPT=" + shlex.quote(prompt) + "\n")
    if os.name == "nt":
        # Inherit the profile directory ACL; chmod cannot set Windows ACLs.
        restart = "restart windows/Start-Voice.ps1"
    else:
        os.chmod(OUT, 0o600)                   # note titles can name people
        print(prompt)
        restart = "systemctl --user restart albert-stt"
    print(f"\n{len(words)} words -> {OUT}\nnow: {restart}", file=sys.stderr)


if __name__ == "__main__":
    main()
