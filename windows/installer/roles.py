"""Finish the private cluster created by Database.ps1, never a shared server."""
from pathlib import Path
import os
import secrets

import psycopg
from psycopg import sql


def main():
    db = Path(__file__).resolve().parents[3] / "database"
    dbname = (os.environ.get("HIPPO_DB") or "albert").strip() or "albert"
    if not (db / "schema").is_file() or (db / "initialized").exists():
        raise SystemExit("Not a newly provisioned Albert database")
    logins = db / "pgpass.conf"
    with psycopg.connect(host="127.0.0.1", port=55432, user="postgres", dbname=dbname,
                         passfile=str(db / "admin.conf")) as conn:
        data_dir, = conn.execute("SHOW data_directory").fetchone()
        if not Path(data_dir).samefile(db / "data"):
            raise SystemExit("Refusing to modify an unrelated cluster")
        lines = []
        for role in ("albert_app", "ask_readonly"):
            password = secrets.token_hex(32)
            verifier = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256")
            conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(verifier.decode("ascii"))))
            lines.append(f"127.0.0.1:55432:{dbname}:{role}:{password}\n")
        temporary = logins.with_suffix(".new")
        temporary.write_text("".join(lines), encoding="ascii")
    temporary.replace(logins)


if __name__ == "__main__":
    main()
