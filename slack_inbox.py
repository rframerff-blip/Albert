#!/usr/bin/env python3
"""slack_inbox.py -- Grok's Slack answers, kept for history.

Voice Albert now waits for the thread reply in the same turn and inserts the
row already read (blueprints/voice.py). The functions below still implement
the older queued flow. Nothing starts the poller: the ensure_poller() call
inside ask() is commented out. Search QUEUE-FLOW (disabled 2026-09-25).

    ask(question)      post to #albert-to-albert, file it as 'waiting', return at once
    unannounced()      answered rows nobody has been told about yet
    mark_announced()   "Grok answered your question ..." has been said
    unread() / get()   what "tell me the answer" reads
    mark_read()

A daemon thread checks each waiting question's thread. Young questions are
checked every CHECK_S seconds, questions older than five minutes every
SLOW_CHECK_S, and a question with no answer after EXPIRE_S is marked expired.
At most MAX_WAITING questions wait at once, which keeps the thread reads well
inside Slack's limit of about 50 a minute.

Purchasing (2026-09-27): orders sent from the Purchasing screen are filed here
with source='purchasing', and ensure_purchasing_poller() (started by
hippocampus_ui at launch) reads THEIR threads only -- never Albert's voice
questions, never posts, never expires them (a supplier can take days). A reply
received some other way is recorded with Mark replied on the order.

The table is migrate_add_slack_inbox.sql. Rows survive a restart. There is no
timed purge here; deleting old rows would not re-announce a sync exchange,
because those rows are stored with read_at and announced_at already set.
"""
import datetime
import os
import threading
import time

import psycopg
from psycopg.rows import dict_row
import albert_settings

DB = albert_settings.ask_db()
MAX_WAITING = int(os.environ.get("SLACK_MAX_WAITING", "5"))
CHECK_S = float(os.environ.get("SLACK_CHECK_S", "8"))
SLOW_CHECK_S = float(os.environ.get("SLACK_SLOW_CHECK_S", "30"))
EXPIRE_S = float(os.environ.get("SLACK_EXPIRE_S", "1800"))

_poller = None
_poller_lock = threading.Lock()
_wake = threading.Event()


class InboxFull(Exception):
    pass


class InboxError(Exception):
    pass


def _connect():
    return psycopg.connect(dbname=DB, row_factory=dict_row)


def waiting_count(cur):
    cur.execute("SELECT count(*) AS n FROM slack_inbox WHERE status = 'waiting'")
    return cur.fetchone()["n"]


def ask(question, source="albert"):
    """Post and file the question. Raises InboxFull, or SlackError from the post."""
    import slack_bridge
    with _connect() as conn, conn.cursor() as cur:
        if waiting_count(cur) >= MAX_WAITING:
            raise InboxFull(f"{MAX_WAITING} questions are already waiting on Grok.")
    channel, ts, _own = slack_bridge.post(question)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO slack_inbox (question, channel, thread_ts, source) "
            "VALUES (%s, %s, %s, %s) RETURNING inbox_id",
            (question, channel, ts, source))
        inbox_id = cur.fetchone()["inbox_id"]
        conn.commit()
    # QUEUE-FLOW (disabled 2026-09-25): do not start the background poller.
    # Voice waits on the thread in the same turn and stores the row already read.
    # ensure_poller()
    _wake.set()
    return inbox_id


def unannounced():
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT inbox_id, question, status FROM slack_inbox "
            "WHERE status IN ('answered', 'expired') AND announced_at IS NULL "
            "ORDER BY coalesce(answered_at, asked_at)")
        return cur.fetchall()


def mark_announced(ids):
    if not ids:
        return
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE slack_inbox SET announced_at = now() WHERE inbox_id = ANY(%s)",
                    (list(ids),))
        conn.commit()


def unread():
    """Answered and not yet read, oldest answer first."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT inbox_id, question, answer, answered_at FROM slack_inbox "
            "WHERE status = 'answered' AND read_at IS NULL ORDER BY answered_at")
        return cur.fetchall()


def waiting():
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT inbox_id, question, asked_at FROM slack_inbox "
                    "WHERE status = 'waiting' ORDER BY asked_at")
        return cur.fetchall()


def get(inbox_id):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM slack_inbox WHERE inbox_id = %s", (inbox_id,))
        return cur.fetchone()


def answered():
    """Every stored answer, oldest first. Emailing reads this and leaves the rows."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT inbox_id, question, answer, answered_at FROM slack_inbox "
            "WHERE status = 'answered' ORDER BY answered_at")
        return cur.fetchall()


def delete_answer(inbox_id):
    """Remove one stored answer. Waiting questions are not touched."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM slack_inbox WHERE inbox_id = %s AND status = 'answered'",
                    (inbox_id,))
        n = cur.rowcount
        conn.commit()
        return n


def newest_answer():
    """The most recently arrived stored answer, or None."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT inbox_id, question, answer, answered_at FROM slack_inbox "
            "WHERE status = 'answered' ORDER BY answered_at DESC LIMIT 1")
        return cur.fetchone()


def clear_answers():
    """Erase stored answers. Questions still waiting on Grok are left alone."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM slack_inbox WHERE status IN ('answered', 'expired')")
        n = cur.rowcount
        conn.commit()
        return n


def send_answers(rows):
    """Mail the answers. Raises InboxError when mail is not configured or the send fails.
    Does not change the rows."""
    import smtplib
    from email.message import EmailMessage
    to = os.environ.get("ALBERT_EMAIL_TO", "").strip()
    user = os.environ.get("ALBERT_SMTP_USER", "").strip()
    password = os.environ.get("ALBERT_SMTP_PASSWORD", "").strip()
    host = os.environ.get("ALBERT_SMTP_HOST", "smtp.gmail.com").strip()
    port = int(os.environ.get("ALBERT_SMTP_PORT", "587"))
    sender = os.environ.get("ALBERT_EMAIL_FROM", "").strip() or user
    if not (to and user and password and sender):
        raise InboxError(
            "Mail isn't set up. Put ALBERT_EMAIL_TO, ALBERT_SMTP_USER, and "
            "ALBERT_SMTP_PASSWORD in the secrets file, then restart.")
    msg = EmailMessage()
    msg["Subject"] = f"Albert: {len(rows)} answer{'' if len(rows) == 1 else 's'} from Grok"
    msg["From"] = sender
    msg["To"] = to
    parts = []
    for r in rows:
        dt = r["answered_at"].astimezone() if r.get("answered_at") else None
        when = f"{dt:%B} {dt.day}, {dt.hour % 12 or 12}:{dt:%M %p}" if dt else ""
        parts.append(f"Question: {topic(r['question'], 40)}\n"
                     f"{('Answered ' + when) if when else ''}\n\n{r['answer']}")
    msg.set_content("\n\n----------\n\n".join(parts))
    try:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(user, password)
            smtp.send_message(msg)
    except Exception as e:
        raise InboxError(f"The email didn't send. {e}") from e
    return to


def recent_answered(limit=20):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT inbox_id, question, answer, answered_at, read_at FROM slack_inbox "
            "WHERE status = 'answered' ORDER BY answered_at DESC LIMIT %s", (limit,))
        return cur.fetchall()


def mark_read(inbox_id):
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE slack_inbox SET read_at = coalesce(read_at, now()), "
                    "announced_at = coalesce(announced_at, now()) WHERE inbox_id = %s",
                    (inbox_id,))
        conn.commit()


# ------------------------------------------------------------------ poller
def _due(row, now):
    age = (now - row["asked_at"]).total_seconds()
    if age >= EXPIRE_S:
        return "expire"
    if row["last_checked"] is None:
        return "check"
    since = (now - row["last_checked"]).total_seconds()
    return "check" if since >= (CHECK_S if age < 300 else SLOW_CHECK_S) else None


def poll_once():
    """Check every waiting question that is due. Returns how many were answered."""
    import slack_bridge
    answered = 0
    now = datetime.datetime.now(datetime.timezone.utc)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT inbox_id, channel, thread_ts, asked_at, last_checked "
                    "FROM slack_inbox WHERE status = 'waiting' ORDER BY asked_at")
        rows = cur.fetchall()
        for row in rows:
            what = _due(row, now)
            if what == "expire":
                cur.execute("UPDATE slack_inbox SET status = 'expired' WHERE inbox_id = %s",
                            (row["inbox_id"],))
                conn.commit()
                continue
            if what != "check":
                continue
            try:
                reply = slack_bridge.thread_reply(row["channel"], row["thread_ts"])
            except slack_bridge.SlackError:
                reply = None
            if reply:
                cur.execute("UPDATE slack_inbox SET status = 'answered', answer = %s, "
                            "answered_at = now(), last_checked = now() WHERE inbox_id = %s",
                            (reply, row["inbox_id"]))
                answered += 1
            else:
                cur.execute("UPDATE slack_inbox SET last_checked = now() WHERE inbox_id = %s",
                            (row["inbox_id"],))
            conn.commit()
    return answered


def _run():
    while True:
        try:
            poll_once()
        except Exception:
            pass                       # database or Slack hiccup: try again next round
        _wake.wait(2.0)
        _wake.clear()


def ensure_poller():
    """Start the background checker once per process (no-op without a token)."""
    global _poller
    import slack_bridge
    if not slack_bridge.token():
        return False
    with _poller_lock:
        if _poller is None or not _poller.is_alive():
            _poller = threading.Thread(target=_run, name="slack-inbox", daemon=True)
            _poller.start()
    return True


# ------------------------------------------------------------------ purchasing replies
# Read-only on Slack: conversations.replies (+ auth.test once, to skip the bot's
# own messages). The only writes are to slack_inbox rows of source 'purchasing'.
PURCH_CHECK_S = float(os.environ.get("SLACK_PURCHASING_CHECK_S", "120"))     # first day
PURCH_SLOW_S = float(os.environ.get("SLACK_PURCHASING_SLOW_S", "900"))       # after that
PURCH_TICK_S = 30.0
_purch_poller = None


def poll_purchasing_once(force=False):
    """Check the thread of every purchasing request still waiting (and still
    open on the order). Returns how many replies were recorded."""
    import slack_bridge
    found = 0
    now = datetime.datetime.now(datetime.timezone.utc)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT i.inbox_id, i.channel, i.thread_ts, i.asked_at, i.last_checked
                 FROM slack_inbox i
                 JOIN purchase_orders o ON o.slack_ts = i.thread_ts
                WHERE i.source = 'purchasing' AND i.status = 'waiting'
                  AND o.cancelled_at IS NULL AND o.received_at IS NULL
                ORDER BY i.asked_at LIMIT 20""")
        rows = cur.fetchall()
        for row in rows:
            age = (now - row["asked_at"]).total_seconds()
            every = PURCH_CHECK_S if age < 86400 else PURCH_SLOW_S
            if not force and row["last_checked"] is not None \
                    and (now - row["last_checked"]).total_seconds() < every:
                continue
            try:
                reply = slack_bridge.thread_reply(row["channel"], row["thread_ts"])
            except slack_bridge.SlackError:
                reply = None
            if reply:
                cur.execute("UPDATE slack_inbox SET status = 'answered', answer = %s, "
                            "answered_at = now(), last_checked = now() WHERE inbox_id = %s",
                            (reply, row["inbox_id"]))
                found += 1
            else:
                cur.execute("UPDATE slack_inbox SET last_checked = now() WHERE inbox_id = %s",
                            (row["inbox_id"],))
            conn.commit()
    return found


def _purch_run():
    while True:
        try:
            poll_purchasing_once()
        except Exception:
            pass                       # database or Slack hiccup: try again next round
        time.sleep(PURCH_TICK_S)


def ensure_purchasing_poller():
    """Start the purchasing reply checker once per process. False without a token."""
    global _purch_poller
    import slack_bridge
    if not slack_bridge.token():
        return False
    with _poller_lock:
        if _purch_poller is None or not _purch_poller.is_alive():
            _purch_poller = threading.Thread(target=_purch_run, name="slack-purchasing", daemon=True)
            _purch_poller.start()
    return True


# ------------------------------------------------------------------ speech
def topic(question, words=12):
    """The question as Albert repeats it: 'when do the Cowboys play next'."""
    q = " ".join((question or "").split()).rstrip(" ?.!")
    parts = q.split()
    if len(parts) > words:
        q = " ".join(parts[:words]) + "…"
    return q


def notice(rows):
    """One sentence for newly answered (or expired) questions."""
    done = [r for r in rows if r["status"] == "answered"]
    gone = [r for r in rows if r["status"] == "expired"]
    bits = []
    if len(done) == 1:
        bits.append(f"Grok answered your question, {topic(done[0]['question'])}. Say play.")
    elif done:
        bits.append(f"Grok answered {len(done)} of your questions. Say play.")
    for r in gone:
        bits.append(f"Grok never answered {topic(r['question'], 8)}.")
    return bits


if __name__ == "__main__":
    for r in waiting():
        print("waiting ", r["inbox_id"], r["question"][:70])
    for r in unread():
        print("unread  ", r["inbox_id"], r["question"][:70])
