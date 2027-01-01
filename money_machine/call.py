"""Lock one of the user's calls from the command line.

    python -m money_machine.call SMH 20 up 0.65 "Chip selloff is fear, not fundamentals. Wrong if SMH is down 10%+ in 20 sessions."

Prints the preview and asks before locking. --yes skips the question when
there is no terminal (a timer, a script). A locked call cannot be changed.
"""
import sys

from blueprints.money.calls import confirm_token, preview_text
from blueprints.money.voice_cmds import locked_line, readback
from money_machine.db import connect
from money_machine.ensure import ensure


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    yes = False
    if argv and argv[0] == "--yes":
        yes = True
        argv = argv[1:]
    text = " ".join(argv).strip()
    if not text:
        print("Usage: python -m money_machine.call [--yes] SYMBOL DAYS up/down CONFIDENCE rationale",
              file=sys.stderr)
        return 2
    ensure()
    with connect() as conn:
        result = preview_text(conn, text, "screen")
        if not result.get("ok"):
            conn.rollback()
            if result.get("duplicate"):
                print(result["message"])
                ex = result["existing"]
                print(f"{ex['symbol']} {ex['horizon']} already locked for {ex['entry_label']}.")
                return 1
            print(" ".join(result.get("errors") or ["Could not read that."]))
            return 1
        print(readback(result, result["rationale"]))
        for warning in result.get("warnings") or []:
            print(warning)
        if not yes:
            if not sys.stdin.isatty():
                conn.rollback()
                print("Not locked. Re-run with --yes to lock it.", file=sys.stderr)
                return 2
            answer = input("Lock it? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                conn.rollback()
                print("Cancelled.")
                return 0
        locked = confirm_token(conn, result["token"])
        if not locked.get("ok"):
            conn.rollback()
            print(locked.get("message") or locked.get("error") or "Not locked.")
            return 1
        conn.commit()
    print(locked_line(locked))
    return 0


if __name__ == "__main__":
    sys.exit(main())
