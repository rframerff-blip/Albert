#!/usr/bin/env python3
"""slack_bridge.py -- a question out, the answer back in its thread.

Hippocampus posts into #albert-to-albert. Grok's Slack agent answers as a
reply in that message's thread, so each question's answer is found by its
thread alone -- several questions can be waiting at once without mixing up
their answers. No bot name or user id of the other Albert is matched.

    post(text)            -> (channel, ts, own_user): post and return at once
    thread_reply(...)     -> the answer text, or None if it hasn't come yet
    exchange(text)        -> post, then block until the answer (Ask screen)

Voice Albert uses post + wait_for_next and speaks the reply in the same turn.
The Ask screen uses exchange. pick_next accepts any reply that is not the bot,
including one sent from the user's own Slack user.

Token and channel come from the environment (starthippo sources
~/.config/hippocampus/secrets.env):

    SLACK_BOT_TOKEN        xoxb-...   required; without it every call says so
    SLACK_ALBERT_CHANNEL   albert-to-albert   name or id (C...)
    SLACK_WAIT_S           300        how long to wait for the reply (Grok can take a few minutes)
    SLACK_POLL_S           2

The bot token needs, for a private channel: chat:write, groups:history,
groups:read. For a public channel: chat:write, channels:history, channels:read.
The bot has to be in the channel. This module does not obtain a token.

    python slack_bridge.py              # print whether the token is set; post nothing
    python slack_bridge.py "question"   # post and wait (needs the token)
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

CHANNEL = os.environ.get("SLACK_ALBERT_CHANNEL", "albert-to-albert")
WAIT_S = float(os.environ.get("SLACK_WAIT_S", "300"))
POLL_S = float(os.environ.get("SLACK_POLL_S", "2"))

# Subtypes that are bookkeeping, not someone talking to us.
_SKIP_SUBTYPES = {
    "message_changed", "message_deleted", "message_replied",
    "channel_join", "channel_leave", "channel_topic", "channel_purpose",
    "channel_name", "channel_archive", "channel_unarchive",
    "bot_add", "bot_remove", "pinned_item", "unpinned_item",
    "group_join", "group_leave",
}

_ID_LOCK = threading.Lock()
_channel_id = None
_own_user = None


class SlackError(Exception):
    pass


def token():
    return os.environ.get("SLACK_BOT_TOKEN", "").strip()


def _explain(error, payload):
    needed = payload.get("needed") or ""
    if error == "invalid_auth" or error == "not_authed":
        return "Slack rejected SLACK_BOT_TOKEN. Check the bot token in the secrets file."
    if error == "missing_scope":
        extra = f" Need: {needed}." if needed else ""
        return ("The Slack token is missing a scope." + extra
                + " For #albert-to-albert a private channel needs chat:write, groups:history, groups:read.")
    if error == "channel_not_found":
        return (f"No Slack channel '{CHANNEL}'. Set SLACK_ALBERT_CHANNEL to the name or the channel id, "
                "and invite the bot into it.")
    if error == "not_in_channel":
        return f"The bot is not in #{CHANNEL.lstrip('#')}. Invite it, then try again."
    if error == "ratelimited":
        return "Slack rate limit. Wait a moment and ask again."
    return f"Slack error: {error}"


def _api(method, **params):
    tok = token()
    if not tok:
        raise SlackError(
            "SLACK_BOT_TOKEN is not set. Put the bot token in "
            "~/.config/hippocampus/secrets.env and restart.")
    body = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(
        f"https://slack.com/api/{method}", data=body,
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
            retry = None
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise SlackError(f"Slack HTTP {e.code} on {method}.") from e
        retry = e.headers.get("Retry-After") or "2"
        payload = {}
    if retry is not None:
        time.sleep(min(float(retry), 20))
        return _api(method, **params)
    if not payload.get("ok"):
        raise SlackError(_explain(payload.get("error") or "unknown", payload))
    return payload


def _rich_bits(node):
    bits = []
    if isinstance(node, dict):
        if node.get("type") in ("text", "link") and (node.get("text") or node.get("url")):
            bits.append(node.get("text") or node.get("url"))
        for el in node.get("elements") or []:
            bits.extend(_rich_bits(el))
    elif isinstance(node, list):
        for el in node:
            bits.extend(_rich_bits(el))
    return bits


def message_text(m):
    """The answer itself. Grok's top-level `text` repeats the body, HTML-escapes
    it (`AT&amp;T`), and appends '*Sent using* <@bot>'. The rich_text block is
    the body; context blocks are that footer, so they are skipped."""
    bits = []
    for block in m.get("blocks") or []:
        if not isinstance(block, dict) or block.get("type") == "context":
            continue
        if block.get("type") == "rich_text":
            bits.extend(_rich_bits(block))
            continue
        t = block.get("text")
        if isinstance(t, dict) and (t.get("text") or "").strip():
            bits.append(t["text"].strip())
        elif isinstance(t, str) and t.strip():
            bits.append(t.strip())
    body = "\n".join(b.strip() for b in bits if b and b.strip()).strip()
    if body:
        return body
    import html
    text = html.unescape((m.get("text") or "").strip())
    text = re.sub(r"\s*\*Sent using\*.*$", "", text, flags=re.S).strip()
    return re.sub(r"\s*<@[A-Z0-9]+>\s*$", "", text).strip()


def pick_next(messages, after_ts, own_user, our_ts=None):
    """The earliest real message strictly after `after_ts` that is not ours.

    A reply in someone else's thread is ignored. A reply on the message we
    just posted (thread_ts == our_ts) counts, as does the next top-level
    message. Returns the text, or None when nothing has arrived.
    """
    our_ts = our_ts or after_ts
    try:
        after = float(after_ts)
    except (TypeError, ValueError):
        return None
    best, best_ts = None, None
    for m in messages or []:
        ts = m.get("ts") or ""
        try:
            fts = float(ts)
        except (TypeError, ValueError):
            continue
        if fts <= after:
            continue
        if m.get("subtype") in _SKIP_SUBTYPES:
            continue
        if own_user and m.get("user") == own_user:
            continue
        thread = m.get("thread_ts")
        if thread and thread != our_ts and thread != ts:
            continue
        text = message_text(m)
        if not text:
            continue
        if best_ts is None or fts < best_ts:
            best, best_ts = text, fts
    return best


def resolve_channel(name=None):
    """Channel id for a name or an id. Cached for the process."""
    global _channel_id
    if _channel_id:
        return _channel_id
    name = (name or CHANNEL).strip().lstrip("#@")
    if name[:1] in "CGD" and name[1:].isalnum() and name.isupper():
        _channel_id = name
        return name
    cursor = ""
    for _ in range(20):
        payload = _api("conversations.list", types="public_channel,private_channel",
                       exclude_archived="true", limit=200, cursor=cursor or None)
        for ch in payload.get("channels") or []:
            if ch.get("name") == name:
                _channel_id = ch["id"]
                return _channel_id
        cursor = (payload.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    raise SlackError(
        f"No Slack channel named {name}. Set SLACK_ALBERT_CHANNEL to its name or id, "
        "and invite the bot into it.")


def _replies(channel, ts):
    """Replies on our message. A missing thread just means no reply yet."""
    try:
        payload = _api("conversations.replies", channel=channel, ts=ts, limit=50)
    except SlackError as e:
        if "thread_not_found" in str(e):
            return []
        raise
    return payload.get("messages") or []


def own_user():
    global _own_user
    if not _own_user:
        with _ID_LOCK:
            if not _own_user:
                _own_user = _api("auth.test").get("user_id")
    return _own_user


def post(text):
    """Post a question; return (channel, ts, own_user) without waiting."""
    if not (text or "").strip():
        raise SlackError("Nothing to send to Slack.")
    if not token():
        raise SlackError(
            "SLACK_BOT_TOKEN is not set. Put the bot token in "
            "~/.config/hippocampus/secrets.env and restart.")
    channel = resolve_channel()
    me = own_user()
    posted = _api("chat.postMessage", channel=channel, text=text,
                  unfurl_links="true", unfurl_media="true")
    ts = posted.get("ts")
    if not ts:
        raise SlackError("Slack accepted the post but returned no timestamp.")
    return channel, ts, (posted.get("message") or {}).get("user") or me


def post_in_thread(channel, thread_ts, text):
    """Reply in an existing thread (Albert answering DrugMaster). Returns the reply's ts."""
    if not (text or "").strip():
        raise SlackError("Nothing to send to Slack.")
    if not token():
        raise SlackError("SLACK_BOT_TOKEN is not set.")
    posted = _api("chat.postMessage", channel=channel, thread_ts=thread_ts, text=text)
    return posted.get("ts")


def thread_reply(channel, ts, own=None):
    """The first reply in our message's thread that isn't ours, or None."""
    return pick_next(_replies(channel, ts), ts, own or own_user(), our_ts=ts)


def wait_for_next(channel, after_ts, own_user, timeout=None):
    timeout = WAIT_S if timeout is None else float(timeout)
    deadline = time.time() + timeout
    while True:
        hit = thread_reply(channel, after_ts, own_user)
        if hit:
            return hit
        if time.time() >= deadline:
            raise SlackError(
                f"No reply in the thread within {int(timeout)} seconds. "
                "The question is in the channel. Albert answers on that message; "
                "this one had not arrived yet.")
        time.sleep(min(POLL_S, max(0.2, deadline - time.time())))


def exchange(text, timeout=None):
    """Post `text`, block until its thread gets an answer, return the text."""
    channel, ts, own = post(text)
    return wait_for_next(channel, ts, own, timeout=timeout)


def main():
    import sys
    if len(sys.argv) == 1:
        print(f"channel: {CHANNEL}")
        print(f"token:   {'set' if token() else 'NOT SET'}")
        print(f"wait:    {int(WAIT_S)}s, poll every {POLL_S:g}s")
        return 0
    try:
        print(exchange(" ".join(sys.argv[1:])))
    except SlackError as e:
        print("error:", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
