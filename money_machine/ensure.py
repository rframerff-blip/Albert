"""Create the mm schema, roles, and seed. Safe to run again.

    python -m money_machine.ensure
"""
import re
import secrets
from pathlib import Path

from money_machine import universe
from money_machine.db import SECRETS, connect

SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")


def statements(script):
    """Split on semicolons that are not inside a quote, a dollar-quote, or a comment.

    psycopg runs one statement per execute() call.
    """
    out = []
    buf = []
    i = 0
    n = len(script)
    while i < n:
        if script.startswith("--", i):
            end = script.find("\n", i)
            chunk = script[i:] if end < 0 else script[i:end + 1]
            buf.append(chunk)
            i += len(chunk)
            continue
        if script[i] == "'":
            buf.append("'")
            i += 1
            while i < n:
                buf.append(script[i])
                if script[i] == "'":
                    if i + 1 < n and script[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if script[i] == "$":
            tag = re.match(r"\$[A-Za-z0-9_]*\$", script[i:])
            if tag:
                marker = tag.group(0)
                end = script.find(marker, i + len(marker))
                if end < 0:
                    raise ValueError("unclosed dollar quote in schema.sql")
                buf.append(script[i:end + len(marker)])
                i = end + len(marker)
                continue
        if script[i] == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(script[i])
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _password():
    """The mm_ui password, created once in secrets.env. Never printed."""
    import os
    existing = os.environ.get("MM_UI_PASSWORD", "").strip()
    if existing:
        return existing
    if SECRETS.is_file():
        for line in SECRETS.read_text(encoding="utf-8").splitlines():
            if line.startswith("MM_UI_PASSWORD="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    password = secrets.token_urlsafe(24)
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    with SECRETS.open("a", encoding="utf-8") as fh:
        if SECRETS.stat().st_size and not SECRETS.read_text(encoding="utf-8").endswith("\n"):
            fh.write("\n")
        fh.write(f"MM_UI_PASSWORD={password}\n")
    SECRETS.chmod(0o600)
    os.environ["MM_UI_PASSWORD"] = password
    return password


def seed(conn):
    with conn.cursor() as cur:
        for symbol, name, kind, category, sector, illiquid, notes in universe.INSTRUMENTS:
            cur.execute(
                """INSERT INTO mm.instruments
                       (symbol, name, kind, category, sector_etf, illiquid, notes)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (symbol) DO NOTHING""",
                (symbol, name, kind, category, sector, illiquid, notes))
        for alias, symbol in universe.ALIASES.items():
            cur.execute(
                """INSERT INTO mm.instrument_aliases (alias, symbol) VALUES (%s, %s)
                   ON CONFLICT (alias) DO NOTHING""",
                (alias.lower(), symbol))
        for name, family, description in universe.SIGNALS:
            if family == "manual":
                cur.execute("SELECT 1 FROM mm.signals WHERE family = 'manual' LIMIT 1")
                if cur.fetchone():
                    continue
            cur.execute(
                """INSERT INTO mm.signals (name, family, description) VALUES (%s, %s, %s)
                   ON CONFLICT (name) DO NOTHING""",
                (name, family, description))
        for symbol, bench in (
            ("SPCX", "SPY"), ("ANT", "XLK"), ("TSLA", "XLK"),
            ("NVDA", "SMH"), ("NOW", "XLK"), ("IBM", "XLK"),
        ):
            cur.execute(
                """INSERT INTO mm.focus_stocks (symbol, bench)
                   SELECT %s, %s
                    WHERE EXISTS (SELECT 1 FROM mm.instruments WHERE symbol = %s)
                      AND NOT EXISTS (SELECT 1 FROM mm.focus_stocks WHERE symbol = %s)""",
                (symbol, bench, symbol, symbol))
        for thesis, metric, baseline, baseline_on, target, target_on, note in universe.CHECKPOINTS:
            cur.execute(
                """INSERT INTO mm.checkpoints
                       (thesis, metric, baseline, baseline_on, target, target_on, note)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (thesis, metric) DO NOTHING""",
                (thesis, metric, baseline, baseline_on, target, target_on, note))
    conn.commit()


def apply_schema(conn):
    # One script: tables, the lock triggers, the manual-call function, the roles.
    with conn.cursor() as cur:
        for stmt in statements(SCHEMA):
            cur.execute(stmt)
    conn.commit()


def set_ui_password(conn, password):
    # ALTER ROLE does not accept a bind parameter.
    from psycopg import sql
    conn.execute(sql.SQL("ALTER ROLE mm_ui PASSWORD {}").format(sql.Literal(password)))
    conn.commit()


def ensure():
    counts = universe.counts()
    if counts["unique"] != 57 or counts["etfs"] != 10 or counts["names"] != 47:
        raise SystemExit(f"universe is {counts}, expected 10 ETFs + 47 names")
    password = _password()
    with connect() as conn:
        apply_schema(conn)
        set_ui_password(conn, password)
        seed(conn)
    return counts


def main():
    counts = ensure()
    print(f"mm schema ready: {counts['unique']} symbols ({counts['etfs']} ETFs, {counts['names']} names).")


if __name__ == "__main__":
    main()
