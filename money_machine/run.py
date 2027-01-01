"""Run one Money Machine job. The timers call this.

    python -m money_machine.run prices
    python -m money_machine.run grade
    python -m money_machine.run edgar
    python -m money_machine.run fred
    python -m money_machine.run fundamentals
    python -m money_machine.run extract
    python -m money_machine.run signals
    python -m money_machine.run brief
    python -m money_machine.run turns_close
    python -m money_machine.run edgar_focus
    python -m money_machine.run news

A weekday that is not an NYSE session (a holiday) records an ok run and does
no work, so the status bar does not call a holiday late.
"""
import datetime as dt
import sys
from zoneinfo import ZoneInfo

from blueprints.money.calendar import is_session
from money_machine.jobs import job

ET = ZoneInfo("America/New_York")


def _closed_today():
    return not is_session(dt.datetime.now(ET).date())


def _behind(conn, now=None):
    """True when stored daily bars do not yet cover the last closed NYSE session.

    Massive's free daily bars are often not ready at 16:30 ET, so the same-day
    close job writes nothing and the next run backfills. That next run must
    still run on a holiday or weekend, or the previous session is skipped.
    """
    from blueprints.money.calendar import session_closed_by
    last_closed = session_closed_by(now)
    with conn.cursor() as cur:
        cur.execute("SELECT max(session) AS latest FROM mm.prices_daily")
        latest = cur.fetchone()["latest"]
    return last_closed is not None and (latest is None or latest < last_closed)


def _prices(conn, info):
    if _closed_today() and not _behind(conn):
        info["message"] = "NYSE closed"
        return
    from money_machine.collectors.prices import sync
    sync(conn, info)


def _grade(conn, info):
    from money_machine.grade import grade_ready
    n = grade_ready(conn)
    info["rows_in"] = n
    if _closed_today() and n == 0:
        info["message"] = "NYSE closed"
        return
    info["message"] = f"{n} predictions graded"


def _signals(conn, info):
    if _closed_today():
        info["message"] = "NYSE closed"
        return
    from money_machine.signals import baselines, event_drift, insider_cluster, quality_value, shock_fade
    parts = []
    for mod in (baselines, insider_cluster, event_drift, quality_value, shock_fade):
        sub = {"rows_in": 0, "message": None}
        mod.run(conn, sub)
        parts.append(sub["message"] or mod.__name__)
    info["message"] = "; ".join(parts)


def _brief(conn, info):
    if _closed_today():
        info["message"] = "NYSE closed"
        return
    from money_machine.brief import publish
    session = publish(conn)
    info["message"] = f"brief {session.isoformat()} stored"


JOBS = {
    "prices": _prices,
    "grade": _grade,
    "edgar": lambda conn, info: __import__("money_machine.collectors.edgar", fromlist=["sync"]).sync(conn, info),
    "fred": lambda conn, info: __import__("money_machine.collectors.fred", fromlist=["sync"]).sync(conn, info),
    "fundamentals": lambda conn, info: __import__(
        "money_machine.collectors.fundamentals", fromlist=["sync"]).sync(conn, info),
    "extract": lambda conn, info: __import__(
        "money_machine.extract.filings_rules", fromlist=["extract"]).extract(conn, info),
    "signals": _signals,
    "brief": _brief,
}


_ONLY_SESSION = None


def _turns_close(conn, info):
    if _closed_today() and _ONLY_SESSION is None:
        info["message"] = "NYSE closed"
        return
    from money_machine.intraday.replay import close_pending
    close_pending(conn, info, only=_ONLY_SESSION)


def _edgar_focus(conn, info):
    if _closed_today():
        info["message"] = "NYSE closed"
        return
    from money_machine.collectors.edgar import sync
    from money_machine.extract.filings_rules import extract
    from money_machine.intraday.alerts import deliver, format_filing
    from money_machine.intraday.store import active_focus, power_on
    symbols = [row["symbol"] for row in active_focus(conn)]
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(max(id), 0) AS n FROM mm.events")
        before = cur.fetchone()["n"]
    sync(conn, info, symbols=symbols)
    sub = {}
    extract(conn, sub)
    on = power_on(conn)
    sent = 0
    problems = []
    with conn.cursor() as cur:
        cur.execute(
            """SELECT e.symbol, e.event_type, d.payload
                 FROM mm.events e
                 LEFT JOIN mm.raw_docs d ON d.id = e.raw_doc_id
                WHERE e.id > %s AND e.symbol = ANY(%s)
                  AND e.event_type IN ('8k_2.02', '8k_5.02', '8k_1.01')""",
            (before, symbols))
        fresh = cur.fetchall()
    for row in fresh:
        url = ((row["payload"] or {}).get("url")) if row["payload"] else None
        err = deliver(format_filing(row["symbol"], row["event_type"], url), power=on)
        if err:
            problems.append(err)
        elif on:
            sent += 1
    note = f"{sub.get('message') or ''} {sent} filing alerts"
    if not on:
        note += " (board off, not sent)"
    if problems:
        note += " " + "; ".join(problems)
    info["message"] = note.strip()[:500]


def _news(conn, info):
    if _closed_today():
        info["message"] = "NYSE closed"
        return
    from money_machine.collectors.news import sync
    sync(conn, info)


JOBS["turns_close"] = _turns_close
JOBS["edgar_focus"] = _edgar_focus
JOBS["news"] = _news


def main(argv=None):
    global _ONLY_SESSION
    names = list(sys.argv[1:] if argv is None else argv)
    if names[:1] == ["turns_close"] and len(names) > 1:
        _ONLY_SESSION = dt.date.fromisoformat(names[1])
        names = ["turns_close"]
    if not names or any(name not in JOBS for name in names):
        print("Usage: python -m money_machine.run " + " | ".join(JOBS), file=sys.stderr)
        return 2
    for name in names:
        try:
            with job(name) as (conn, info):
                JOBS[name](conn, info)
            print(f"{name}: ok")
        except Exception as err:
            print(f"{name}: {err}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
