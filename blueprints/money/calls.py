"""Preview, confirm, cancel. The only way a hand call gets locked.

Nothing here commits. The route (and the voice command) commit after a success.
Confirm recomputes the entry session: if the open passed while the preview sat
on screen, the old token is not locked. A fresh preview comes back instead.
"""
import datetime as dt
from decimal import Decimal

import psycopg

from blueprints.money.calendar import (
    deadline_label, deadline_manila, next_entry_session, session_label)
from blueprints.money.parser import ParseError, parse_call

PENDING_TTL = dt.timedelta(minutes=10)


def load_catalog(conn):
    from blueprints.money.parser import Catalog
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM mm.instruments WHERE active")
        symbols = {row["symbol"]: row["name"] for row in cur.fetchall()}
        cur.execute("SELECT alias, symbol FROM mm.instrument_aliases")
        aliases = {row["alias"]: row["symbol"] for row in cur.fetchall()}
    return Catalog(symbols, aliases)


def _money(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


def _when(now):
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now


def preview_fields(parsed, entry, now=None, token=None, warnings=None):
    deadline = deadline_manila(entry)
    warn = list(warnings or [])
    if parsed.warning and parsed.warning not in warn:
        warn.append(parsed.warning)
    return {
        "token": None if token is None else str(token),
        "symbol": parsed.symbol,
        "name": parsed.name,
        "horizon": parsed.horizon,
        "direction": parsed.direction,
        "confidence": _money(parsed.confidence),
        "rationale": parsed.rationale,
        "entry_session": entry.isoformat(),
        "entry_label": session_label(entry),
        "weekday": entry.strftime("%A"),
        "deadline_manila": deadline.isoformat(),
        "deadline_label": deadline_label(deadline),
        "warnings": warn,
    }


def _existing(cur, symbol, horizon, entry):
    cur.execute(
        """SELECT id, symbol, horizon, direction, confidence, rationale, entry_session
             FROM mm.predictions
            WHERE signal IN (SELECT name FROM mm.signals WHERE family = 'manual')
              AND symbol = %s AND horizon = %s
              AND entry_session = %s""",
        (symbol, horizon, entry))
    return cur.fetchone()


def _public_existing(row):
    return {
        "prediction_id": row["id"],
        "symbol": row["symbol"],
        "horizon": row["horizon"],
        "direction": row["direction"],
        "confidence": _money(row["confidence"]),
        "rationale": row["rationale"],
        "entry_session": row["entry_session"].isoformat(),
        "entry_label": session_label(row["entry_session"]),
    }


def preview_text(conn, text, source, now=None):
    """Insert a pending_calls row, or return errors / the already-locked call.

    source is 'screen' or 'voice'. Returns a dict. 'ok' False means do not confirm.
    """
    now = _when(now)
    if source not in ("screen", "voice"):
        raise ValueError("source must be screen or voice")
    catalog = load_catalog(conn)
    try:
        parsed = parse_call(text, catalog)
    except ParseError as err:
        return {"ok": False, "errors": err.errors, "suggestions": err.suggestions}

    entry = next_entry_session(now)
    with conn.cursor() as cur:
        existing = _existing(cur, parsed.symbol, parsed.horizon, entry)
        if existing:
            return {"ok": False, "duplicate": True,
                    "message": "That call is already locked for this session.",
                    "existing": _public_existing(existing)}
        cur.execute(
            """INSERT INTO mm.pending_calls
                   (source, raw_input, symbol, horizon, direction, confidence,
                    rationale, entry_session, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING token""",
            (source, text.strip(), parsed.symbol, parsed.horizon, parsed.direction,
             parsed.confidence, parsed.rationale, entry, now + PENDING_TTL))
        token = cur.fetchone()["token"]
    body = preview_fields(parsed, entry, now, token)
    body.update(ok=True, raw_input=text.strip(), source=source)
    return body


def _pending(cur, token):
    cur.execute("SELECT * FROM mm.pending_calls WHERE token = %s FOR UPDATE", (token,))
    return cur.fetchone()


def _reject(reason):
    return {"ok": False, "error": reason}


def confirm_token(conn, token, now=None):
    """Lock the preview, or refuse it.

    A changed entry session is not a lock: the row is moved to the new session
    and the caller gets status 'deadline' plus a fresh preview. Confirming that
    one locks the new session.
    """
    now = _when(now)
    with conn.cursor() as cur:
        row = _pending(cur, token)
        if row is None:
            return _reject("unknown")
        if row["cancelled"]:
            return _reject("cancelled")
        if row["prediction_id"] is not None:
            return _reject("already_confirmed")
        if row["expires_at"] <= now:
            return _reject("expired")

        entry = next_entry_session(now)
        if entry != row["entry_session"]:
            cur.execute(
                """UPDATE mm.pending_calls
                      SET entry_session = %s, expires_at = %s
                    WHERE token = %s""",
                (entry, now + PENDING_TTL, row["token"]))
            fresh = _fresh_preview(cur, row, entry, now)
            fresh.update(ok=False, error="deadline",
                         message="The open passed while this was waiting. Here is the new lock.")
            return fresh

        already = _existing(cur, row["symbol"], row["horizon"], entry)
        if already:
            return {"ok": False, "duplicate": True,
                    "message": "That call is already locked for this session.",
                    "existing": _public_existing(already)}
        try:
            cur.execute(
                """SELECT mm.log_manual_call(%s::text, %s::smallint, %s::smallint,
                          %s::numeric, %s::text, %s::date) AS id""",
                (row["symbol"], row["horizon"], row["direction"], row["confidence"],
                 row["rationale"], entry))
            prediction_id = cur.fetchone()["id"]
        except psycopg.Error as err:
            return _reject(str(err).split("\n", 1)[0])
        cur.execute(
            "UPDATE mm.pending_calls SET prediction_id = %s WHERE token = %s",
            (prediction_id, row["token"]))
    return {"ok": True, "prediction_id": prediction_id, "entry_session": entry.isoformat(),
            "symbol": row["symbol"], "direction": row["direction"], "horizon": row["horizon"],
            "weekday": entry.strftime("%A")}


def _fresh_preview(cur, row, entry, now):
    cur.execute("SELECT name FROM mm.instruments WHERE symbol = %s", (row["symbol"],))
    name = cur.fetchone()["name"]
    deadline = deadline_manila(entry)
    return {
        "token": str(row["token"]),
        "symbol": row["symbol"],
        "name": name,
        "horizon": row["horizon"],
        "direction": row["direction"],
        "confidence": _money(row["confidence"]),
        "rationale": row["rationale"],
        "entry_session": entry.isoformat(),
        "entry_label": session_label(entry),
        "weekday": entry.strftime("%A"),
        "deadline_manila": deadline.isoformat(),
        "deadline_label": deadline_label(deadline),
        "warnings": [],
        "raw_input": row["raw_input"],
        "source": row["source"],
    }


def cancel_token(conn, token):
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE mm.pending_calls SET cancelled = true
                WHERE token = %s AND prediction_id IS NULL
                RETURNING token""",
            (token,))
        row = cur.fetchone()
    return {"ok": row is not None}


def newest_voice_pending(conn, now=None):
    now = _when(now)
    with conn.cursor() as cur:
        cur.execute(
            """SELECT token FROM mm.pending_calls
                WHERE source = 'voice' AND cancelled = false AND prediction_id IS NULL
                  AND expires_at > %s
                ORDER BY created_at DESC
                LIMIT 1""",
            (now,))
        row = cur.fetchone()
    return None if row is None else row["token"]


def pending_preview(conn, token, now=None):
    """The preview a ?pending= link should show. None when it can't be confirmed."""
    now = _when(now)
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM mm.pending_calls WHERE token = %s", (token,))
        row = cur.fetchone()
        if row is None or row["cancelled"] or row["prediction_id"] is not None:
            return None
        if row["expires_at"] <= now:
            return {"ok": False, "error": "expired", "raw_input": row["raw_input"]}
        entry = row["entry_session"]
        # The open may have moved while the link sat unread.
        current = next_entry_session(now)
        if current != entry:
            entry = current
        cur.execute("SELECT name FROM mm.instruments WHERE symbol = %s", (row["symbol"],))
        name_row = cur.fetchone()
    name = name_row["name"] if name_row else row["symbol"]
    deadline = deadline_manila(entry)
    return {
        "ok": True,
        "token": str(row["token"]),
        "symbol": row["symbol"],
        "name": name,
        "horizon": row["horizon"],
        "direction": row["direction"],
        "confidence": _money(row["confidence"]),
        "rationale": row["rationale"],
        "entry_session": entry.isoformat(),
        "entry_label": session_label(entry),
        "weekday": entry.strftime("%A"),
        "deadline_manila": deadline.isoformat(),
        "deadline_label": deadline_label(deadline),
        "warnings": [],
        "raw_input": row["raw_input"],
        "source": row["source"],
    }
