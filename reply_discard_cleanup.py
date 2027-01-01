#!/usr/bin/env python3
"""Nightly cleanup of marketplace_reply_discards.

Discarded message ids stop the Gmail / Slack / phone pollers from filing a
reply that the user deleted or that failed the vendor-name filter. Once the
source message is gone, or no poller would re-read it, the id itself can go.

    .venv/bin/python reply_discard_cleanup.py
    .venv/bin/python reply_discard_cleanup.py --dry-run

Validity (an id is removed only when it is clearly invalid):

  * The order is no longer watched — reply_watch is missing or stopped after
    expire_watches (cancelled, status past saved/send_failed/sent/quotes_in
    i.e. vendor picked / ordered / finished, or the 21-day watch cap). That
    matches the pollers: poll_once returns without reading Gmail or Slack when
    there are no active watches, and ingest_forwarded refuses a phone forward
    when nothing is watched.
  * Slack (slack:<ts>): conversations.replies on the order's thread, same
    slack_bridge token and channel as the poller. Gone, thread_not_found, or
    archived channel = invalid.
  * Gmail (gmail:<id> or gmail-uid:<uid>): users.messages.get (API) or UID
    FETCH (IMAP) via gmail_reader. 404 / missing UID = invalid.
  * Phone / MacroDroid (fwd:<hash>) and other unverifiable ids: push-only, so
    no poller can re-see them. Invalid once older than PHONE_TTL_DAYS (7), or
    sooner if the order is no longer watched.
  * Any API / network / auth error = keep the id. Never delete on uncertainty.

A one-line summary (checked/removed/kept/errors) is appended to
logs/reply-discard-cleanup.log. systemd user timer: 22:00 Asia/Manila.
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

PHONE_TTL_DAYS = 7
MANILA = ZoneInfo("Asia/Manila")
LOG_PATH = ROOT / "logs" / "reply-discard-cleanup.log"
SECRETS = Path.home() / ".config" / "hippocampus" / "secrets.env"

# conversations.replies / info errors that mean the message cannot be re-read.
_SLACK_GONE = (
    "thread_not_found",
    "message_not_found",
    "channel_is_archived",
    "is_archived",
    "channel_not_found",  # only when we already have a channel id for this order
)


def load_secrets(path=None):
    """Load KEY=value from secrets.env without overriding the current environment."""
    path = Path(path or SECRETS)
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = val.strip().strip("'").strip('"')


def source_of(external_id):
    e = str(external_id or "")
    if e.startswith("gmail:") or e.startswith("gmail-uid:"):
        return "gmail"
    if e.startswith("slack:"):
        return "slack"
    if e.startswith("fwd:"):
        return "phone"
    return "other"


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def order_is_watched(cur, order_id):
    """True if this order is on an active watch (same rule as the pollers)."""
    if not order_id:
        return None
    cur.execute("SELECT 1 FROM reply_watch WHERE order_id = %s AND stopped_at IS NULL",
                (order_id,))
    return cur.fetchone() is not None


def slack_channel_for(cur, order_id):
    """Channel and thread ts the Slack poller would use for this order, or (None, None)."""
    if not order_id:
        return None, None
    cur.execute("SELECT slack_ts FROM purchase_orders WHERE order_id = %s", (order_id,))
    row = cur.fetchone()
    thread_ts = (row or {}).get("slack_ts")
    if not thread_ts:
        return None, None
    cur.execute("SELECT channel FROM slack_inbox WHERE thread_ts = %s ORDER BY inbox_id DESC LIMIT 1",
                (thread_ts,))
    ch = cur.fetchone()
    channel = ch["channel"] if ch else None
    return channel, thread_ts


def check_gmail(external_id):
    """Return 'valid', 'invalid', or raise on uncertainty."""
    import gmail_reader as gr
    b = gr.backend()
    if b is None:
        raise RuntimeError("no Gmail token and no GMAIL_APP_PASSWORD")
    if external_id.startswith("gmail:"):
        mid = external_id[len("gmail:"):]
        if b != "api":
            raise RuntimeError("gmail API id but IMAP backend is in use")
        from googleapiclient.errors import HttpError
        try:
            gr._api().users().messages().get(userId="me", id=mid, format="minimal").execute()
            return "valid"
        except HttpError as e:
            status = getattr(getattr(e, "resp", None), "status", None) or getattr(e, "status_code", None)
            if status == 404:
                return "invalid"
            raise
    if external_id.startswith("gmail-uid:"):
        uid = external_id[len("gmail-uid:"):]
        if b == "api":
            raise RuntimeError("gmail IMAP uid but API backend is in use")
        m = gr._connect()
        try:
            typ, data = m.uid("FETCH", uid, "(UID)")
            if typ != "OK":
                raise RuntimeError(f"IMAP FETCH returned {typ}")
            chunks = [p for p in (data or []) if p and p is not None]
            return "valid" if chunks else "invalid"
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass
    raise RuntimeError(f"unrecognised Gmail id {external_id!r}")


def check_slack(cur, external_id, order_id):
    """Return 'valid', 'invalid', or raise on uncertainty."""
    import slack_bridge
    if not slack_bridge.token():
        raise RuntimeError("SLACK_BOT_TOKEN is not set")
    ts = external_id[len("slack:"):] if external_id.startswith("slack:") else ""
    if not ts:
        raise RuntimeError(f"unrecognised Slack id {external_id!r}")
    channel, thread_ts = slack_channel_for(cur, order_id)
    if not thread_ts:
        raise RuntimeError("no Slack thread on the order")
    if not channel:
        channel = slack_bridge.resolve_channel()
    try:
        info = slack_bridge._api("conversations.info", channel=channel)
        if (info.get("channel") or {}).get("is_archived"):
            return "invalid"
    except slack_bridge.SlackError as e:
        text = str(e)
        if "channel_is_archived" in text or "is_archived" in text:
            return "invalid"
        if "channel_not_found" in text:
            # A stored per-order channel that is gone: the poller cannot re-read it.
            # resolve_channel failing is a config problem and is raised below only
            # when we had to look up the default channel — treat stored-id miss as gone.
            stored = None
            cur.execute("SELECT channel FROM slack_inbox WHERE thread_ts = %s ORDER BY inbox_id DESC LIMIT 1",
                        (thread_ts,))
            row = cur.fetchone()
            stored = row["channel"] if row else None
            if stored == channel:
                return "invalid"
        raise
    cursor = None
    found = False
    try:
        while True:
            payload = slack_bridge._api("conversations.replies", channel=channel, ts=thread_ts,
                                        limit=200, cursor=cursor or None)
            for msg in payload.get("messages") or []:
                if (msg.get("ts") or "") == ts:
                    found = True
                    break
            if found:
                break
            cursor = (payload.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
    except slack_bridge.SlackError as e:
        text = str(e)
        if any(err in text for err in ("thread_not_found", "message_not_found", "channel_is_archived")):
            return "invalid"
        raise
    return "valid" if found else "invalid"


def evaluate(row, *, watched, now, gmail_check, slack_check, cur):
    """Return (action, detail) where action is 'remove', 'keep', or 'error'."""
    ext = row["external_id"]
    source = row.get("source") or source_of(ext)
    if watched is False:
        return "remove", "order not watched"
    age = None
    discarded_at = row.get("discarded_at")
    if discarded_at is not None:
        if discarded_at.tzinfo is None:
            discarded_at = discarded_at.replace(tzinfo=datetime.timezone.utc)
        age = now - discarded_at
    if source in ("phone", "other"):
        if age is not None and age >= datetime.timedelta(days=PHONE_TTL_DAYS):
            return "remove", f"{source} older than {PHONE_TTL_DAYS} days"
        return "keep", f"{source} within {PHONE_TTL_DAYS}-day window"
    try:
        if source == "gmail":
            result = gmail_check(ext)
        elif source == "slack":
            result = slack_check(cur, ext, row.get("order_id"))
        else:
            return "keep", "unknown source"
        if result == "invalid":
            return "remove", f"{source} message gone"
        if result == "valid":
            return "keep", f"{source} message still present"
        raise RuntimeError(f"unexpected {source} check result {result!r}")
    except Exception as e:  # noqa: BLE001
        return "error", f"{type(e).__name__}: {e}"


def run(cur, *, dry_run=False, now=None, gmail_check=None, slack_check=None):
    """Check every discard id. Returns a counts dict. Commits are the caller's."""
    import reply_capture as rc
    now = now or _now()
    gmail_check = gmail_check or check_gmail
    slack_check = slack_check or check_slack
    rc.expire_watches(cur)
    cur.execute("""SELECT external_id, source, order_id, discarded_at
                     FROM marketplace_reply_discards
                    ORDER BY discarded_at, external_id""")
    rows = cur.fetchall()
    checked = removed = kept = errors = 0
    to_delete = []
    for row in rows:
        checked += 1
        watched = order_is_watched(cur, row.get("order_id"))
        action, detail = evaluate(row, watched=watched, now=now,
                                  gmail_check=gmail_check, slack_check=slack_check, cur=cur)
        if action == "remove":
            removed += 1
            to_delete.append(row["external_id"])
        elif action == "error":
            errors += 1
            kept += 1
        else:
            kept += 1
    if to_delete and not dry_run:
        cur.execute("DELETE FROM marketplace_reply_discards WHERE external_id = ANY(%s)",
                    (to_delete,))
    return {
        "checked": checked,
        "removed": removed,
        "kept": kept,
        "errors": errors,
        "dry_run": bool(dry_run),
        "ids": to_delete,
    }


def log_line(counts, path=None):
    path = Path(path or LOG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(MANILA).strftime("%Y-%m-%d %H:%M:%S %Z")
    line = (f"{stamp} reply_discard_cleanup: checked={counts['checked']} "
            f"removed={counts['removed']} kept={counts['kept']} "
            f"errors={counts['errors']} dry_run={int(counts['dry_run'])}")
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    return line


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true",
                        help="Check and log, but do not delete any ids.")
    args = parser.parse_args(argv)
    load_secrets()
    import reply_capture as rc
    with rc.connect() as conn, conn.cursor() as cur:
        counts = run(cur, dry_run=args.dry_run)
        if not args.dry_run:
            conn.commit()
        else:
            conn.rollback()
    line = log_line(counts)
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
