#!/usr/bin/env python3
"""purchasing_query.py -- read-only answers about Purchasing, for Ask and Albert.

    "What is on order for drugs?"             intent on_order
    "What are my finished drug orders?"       intent finished
    "What drug requests haven't had a reply?" intent unanswered
    "What drugs still need to be ordered?"    intent need_to_order   (replied, not ordered)
    "Show my orders"                          intent overview

State of one order, from what the schema records (migrate_add_purchasing.sql
+ slack_inbox, joined on purchase_orders.slack_ts = slack_inbox.thread_ts):
    saved                     -> not_sent
    send_failed               -> send_failed
    sent + inbox answered     -> replied          (a reply came back)
    sent + inbox expired      -> reply_expired    (no reply recorded in time)
    sent + waiting / no inbox -> awaiting_reply
Tracking columns (migrate_add_purchasing_tracking.sql, checked on every call):
    cancelled_at -> cancelled   received_at -> finished   ordered_at -> ordered
    replied_at (Mark replied) or a Slack thread reply -> replied
Precedence is that order, so a received order is finished whatever else is set.
The quote flow (migrate_add_purchasing_quotes.sql) stores its status outright:
    problem -> problem; complete/received -> finished; confirmed, paid -> on order;
    quotes_in, vendor_selected, awaiting_payment_info -> replied, still to order.
Without those columns "on order" falls back to every sent request that isn't
finished, and "finished" can't be answered.

Runs as ask_readonly in a read-only transaction; SQL is fixed text with
parameters only. No Flask in here.
CLI:  python purchasing_query.py "what is on order for drugs"
"""
import os
import re
import sys
import albert_settings

DB_NAME = albert_settings.hippo_db()
READONLY_USER = "ask_readonly"
OPTIONAL_COLS = ("ordered_at", "received_at", "cancelled_at", "replied_at", "reply_note")

STATE_LABEL = {
    "not_sent": "saved, not sent", "send_failed": "send failed",
    "awaiting_reply": "sent, no reply yet", "reply_expired": "sent, no reply recorded (expired)",
    "replied": "replied, not ordered", "ordered": "on order",
    "finished": "finished", "cancelled": "cancelled",
    "quotes_in": "quotes in", "vendor_selected": "vendor selected",
    "awaiting_payment_info": "waiting on payment details", "confirmed": "on order (confirmed)",
    "paid": "paid, on order", "problem": "received with a problem",
}
ON_ORDER = {"ordered", "confirmed", "paid"}
TO_ORDER = {"replied", "quotes_in", "vendor_selected", "awaiting_payment_info"}
INTENT_TITLE = {
    "on_order": "on order", "finished": "finished orders",
    "unanswered": "requests still waiting for a reply",
    "need_to_order": "replied, still to be ordered", "overview": "all orders",
}
NO_ORDERED = ("Purchasing doesn't record when an order is actually placed, so 'on order' "
              "lists every sent request that isn't finished.")
NO_RECEIVED = "Purchasing doesn't record finished or received orders yet."
REPLY_NOTE = ("Slack thread replies are recorded automatically every few minutes. A reply you "
              "got some other way counts once you enter its quote on the order.")

# ------------------------------------------------------------------ intent
_CTX = re.compile(r"\b(?:(?:re-?)?orders?|(?:re-?)?ordered|(?:re-?)?ordering|requests?|requested|purchas\w*|bought|buy(?:ing)?)\b", re.I)
_NEED = re.compile(
    r"\b(?:still\s+)?(?:need|needs|have|has|got)\s+to\s+(?:be\s+)?order(?:ed)?\b|\bto\s+be\s+ordered\b"
    r"|(?:\bnot|n't|\bnever)\s+(?:yet\s+|been\s+)*ordered\b|\bready\s+to\s+(?:be\s+)?order(?:ed)?\b"
    r"|\bstill\s+to\s+order\b|\byet\s+to\s+(?:be\s+)?order(?:ed)?\b", re.I)
_UNANS = re.compile(
    r"(?:\bno|\bnot|n't|\bnever|\bwithout)\W+(?:\w+\W+){0,4}?(?:repl\w*|answer\w*|respon\w*|heard\s+back)"
    r"|\bunanswered\b|\bun-?replied\b|\bawaiting\s+(?:a\s+|any\s+)?(?:reply|answer|response)"
    r"|\bwaiting\s+(?:on|for)\s+(?:a\s+|any\s+)?(?:reply|replies|answer|answers|response)"
    r"|\b(?:open|pending|outstanding|unresolved)\s+(?:\w+\s+)?requests?\b", re.I)
_FINISHED = re.compile(r"\b(?:finished|completed?|received|delivered|arrived|fulfilled|closed|done)\b", re.I)
_ON = re.compile(
    r"\bon\s+order\b|\b(?:have|did)\s+i\s+(?:\w+\s+)?order(?:ed)?\b|\bi(?:'ve|\s+have)\s+(?:\w+\s+)?ordered\b"
    r"|\bordered\s+for\b|\b(?:open|pending|outstanding|current|active)\s+(?:\w+\s+)?(?:re-?)?orders?\b"
    r"|\b(?:re-?)?orders?\s+(?:that\s+)?(?:are\s+|is\s+)?(?:still\s+)?(?:pending|open|outstanding)\b"
    r"|\bwhat(?:'s|\s+is|\s+are|\s+was|\s+were)?\s+(?:\w+\s+){0,2}ordered\b|\bin\s+transit\b", re.I)
_OVERVIEW = re.compile(
    r"\b(?:my|all|show|list|any)\s+(?:\w+\s+){0,2}(?:orders|purchases|purchase\s+orders|requests)\b"
    r"|\bpurchasing\b|\bpurchase\s+orders?\b", re.I)


def detect(question):
    """-> intent name, or None when this isn't a Purchasing question."""
    q = (question or "").replace("\u2019", "'")
    if not _CTX.search(q):
        return None
    if _NEED.search(q):
        return "need_to_order"
    if _UNANS.search(q):
        return "unanswered"
    if _FINISHED.search(q):
        return "finished"
    if _ON.search(q):
        return "on_order"
    if _OVERVIEW.search(q):
        return "overview"
    return None


# ------------------------------------------------------------------ order types
# Words that pick an Order Type. Keys are _type_key(name), as in
# blueprints/purchasing.py ("[DRUGS]" -> "drugs"). A type with no entry here is
# still matched by its own name (singular or plural).
SYNONYMS = {
    "drugs": {"drug", "drugs", "med", "meds", "medication", "medications", "medicine", "medicines",
              "pharmacy", "pill", "pills", "supplement", "supplements", "peptide", "peptides"},
    "clothes": {"clothes", "clothing", "apparel", "garment", "garments", "shirt", "shirts",
                "pants", "shoes"},
    "reorder": {"reorder", "reorders", "reordered", "reordering"},
}
# Everyday words for any order: they name the Purchase type only as "purchase type".
GENERIC_KEYS = {"purchase", "purchases", "order", "orders", "request", "requests"}


def _type_key(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def type_label(name):
    """'[DRUGS]' -> 'drugs' for speech."""
    return re.sub(r"[^\w\s]+", " ", name or "").strip().lower() or "other"


def match_types(question, type_rows):
    """Order Types the question names -> list of rows ([] = all types)."""
    q = (question or "").lower()
    toks = set(re.findall(r"[a-z0-9]+", q))
    toks |= {t[:-1] for t in toks if len(t) > 3 and t.endswith("s")}
    out = []
    for t in type_rows:
        key = _type_key(t["name"])
        if key in GENERIC_KEYS:
            if re.search(rf"\b{re.escape(key)}\s+type\b|\btype\s+{re.escape(key)}\b", q):
                out.append(t)
            continue
        words = set(SYNONYMS.get(key, ())) | {key}
        words |= {w[:-1] for w in words if len(w) > 3 and w.endswith("s")}
        if toks & words:
            out.append(t)
    return out


# ------------------------------------------------------------------ data
def _connect():
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(dbname=DB_NAME, user=READONLY_USER, row_factory=dict_row,
                           options="-c default_transaction_read_only=on -c statement_timeout=15000")


def state_of(r):
    """One order's state from its row (+ reply_status from slack_inbox)."""
    st = r.get("status")
    if st == "cancelled" or r.get("cancelled_at"):
        return "cancelled"
    if st == "problem":
        return "problem"
    if st in ("complete", "received") or r.get("received_at"):
        return "finished"
    if st in ("paid", "confirmed", "awaiting_payment_info", "vendor_selected", "quotes_in"):
        return st
    if r.get("ordered_at"):
        return "ordered"
    if r.get("replied_at") or r.get("reply_status") == "answered":
        return "replied"                  # Mark replied, or the Slack thread answered
    if r["status"] == "saved":
        return "not_sent"
    if r["status"] == "send_failed":
        return "send_failed"
    if r.get("reply_status") == "expired":
        return "reply_expired"
    return "awaiting_reply"


_state = state_of


def _states_for(intent, have):
    if intent == "unanswered":
        return {"awaiting_reply", "reply_expired"}
    if intent == "need_to_order":
        return TO_ORDER
    if intent == "on_order":
        return ON_ORDER if "ordered_at" in have else {"awaiting_reply", "reply_expired"} | TO_ORDER | ON_ORDER
    if intent == "finished":
        return {"finished"}
    return set(STATE_LABEL) - {"cancelled"}


def fetch(conn, type_ids=None):
    """Every order (optionally of these types) with its reply and state."""
    with conn.cursor() as cur:
        cur.execute("""SELECT column_name FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'purchase_orders'
                          AND column_name = ANY(%s)""", (list(OPTIONAL_COLS),))
        have = {r["column_name"] for r in cur.fetchall()}
        extra = "".join(f", o.{c}" for c in OPTIONAL_COLS if c in have)   # fixed names only
        cur.execute(
            f"""SELECT o.order_id, t.name AS order_type, t.sort_order, o.item_name, o.strength_size,
                       o.form, o.quantity, o.status, o.created_at, o.sent_at,
                       i.status AS reply_status, i.answered_at, left(i.answer, 600) AS reply{extra}
                  FROM purchase_orders o
                  JOIN purchase_type t ON t.type_id = o.order_type_id
                  LEFT JOIN slack_inbox i ON i.thread_ts = o.slack_ts
                 WHERE (%s::int[] IS NULL OR o.order_type_id = ANY(%s::int[]))
                 ORDER BY t.sort_order, lower(t.name), o.created_at""",
            (type_ids, type_ids))
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["state"] = _state(r)
        r["reply"] = r.get("reply_note") or r.get("reply")          # a typed note wins over the thread
        r["replied_on"] = r.get("replied_at") or r.get("answered_at")
    return rows, have


def _day(ts):
    return f"{ts:%b} {ts.day}" if ts else ""


def _names(items, limit=3):
    names = [i for i in items if i]
    if not names:
        return ""
    head = names[:limit]
    more = len(names) - len(head)
    if more:
        return ", ".join(head) + f" and {more} more"
    return head[0] if len(head) == 1 else ", ".join(head[:-1]) + " and " + head[-1]


def _plural(n, one, many=None):
    return f"{n} {one if n == 1 else (many or one + 's')}"


def answer(question, intent=None, conn=None):
    """Structured answer, or None when this isn't a Purchasing question.
    Keys: intent, title, types, speech, summary, caveat, cols, rows, count."""
    intent = intent or detect(question)
    if not intent:
        return None
    own = conn is None
    conn = conn or _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT type_id, name, sort_order FROM purchase_type ORDER BY sort_order, lower(name)")
            type_rows = [dict(r) for r in cur.fetchall()]
        picked = match_types(question, type_rows)
        rows, have = fetch(conn, [t["type_id"] for t in picked] or None)
    finally:
        if own:
            conn.close()
    want = _states_for(intent, have)
    hits = [r for r in rows if r["state"] in want]
    tnames = [type_label(t["name"]) for t in picked]
    for_type = (" for " + _names(tnames, 5)) if tnames else ""
    multi_type = len({r["order_type"] for r in hits}) > 1
    items = [r["item_name"] + (f" ({type_label(r['order_type'])})" if multi_type else "") for r in hits]
    n = len(hits)
    caveat = None
    if intent == "finished" and "received_at" not in have:
        speech = f"{NO_RECEIVED} So I can't tell which orders{for_type} are finished."
        caveat = NO_RECEIVED + " Suggested: a received date (and a Mark received button) on each order."
        hits = []
        n = 0
    elif intent == "on_order":
        if "ordered_at" in have:
            speech = (f"You have {_plural(n, 'order')}{for_type} on order: {_names(items)}." if n
                      else f"Nothing is on order{for_type}.")
            waiting = [r for r in rows if r["state"] in {"awaiting_reply", "reply_expired"} | TO_ORDER]
            if waiting:
                k = len(waiting)
                speech += (f" {_plural(k, 'sent request')} {'hasn' if k == 1 else 'haven'}'t been confirmed yet.")
                caveat = ("Requests count as on order once you press Confirm order on the order in Purchasing. "
                          f"Not confirmed yet: {_names([r['item_name'] for r in waiting], 5)}.")
        else:
            caveat = NO_ORDERED
            speech = (f"You have {_plural(n, 'open request')}{for_type}: {_names(items)}. "
                      "Purchasing doesn't track actual ordering yet, so these are all the sent requests." if n
                      else f"There are no open requests{for_type}.")
    elif intent == "unanswered":
        caveat = REPLY_NOTE
        speech = (f"{_plural(n, 'request')}{for_type} still {'has' if n == 1 else 'have'} no reply: {_names(items)}." if n
                  else f"Every request{for_type} has a reply.")
    elif intent == "need_to_order":
        caveat = None if "ordered_at" in have else REPLY_NOTE + " " + NO_ORDERED.split(",")[0] + "."
        speech = (f"{_plural(n, 'request')}{for_type} got a reply and still need{'s' if n == 1 else ''} ordering: {_names(items)}." if n
                  else f"Nothing{for_type} is waiting to be ordered after a reply.")
    elif intent == "finished":
        speech = (f"You have {_plural(n, 'finished order')}{for_type}: {_names(items)}." if n
                  else f"No finished orders{for_type}.")
    else:
        from collections import Counter
        by = Counter(STATE_LABEL[r["state"]] for r in hits)
        parts = ", ".join(f"{v} {k}" for k, v in by.items())
        speech = (f"You have {_plural(n, 'order')}{for_type}: {parts}." if n
                  else f"You have no orders{for_type}.")
    cols = ["#", "Type", "Item", "Strength/size", "Form", "Qty", "Status", "Entered", "Sent",
            "Replied", "Ordered", "Received", "Reply"]
    table = [{"#": r["order_id"], "Type": r["order_type"], "Item": r["item_name"],
              "Strength/size": r["strength_size"], "Form": r["form"], "Qty": r["quantity"],
              "Status": STATE_LABEL[r["state"]], "Entered": _day(r["created_at"]), "Sent": _day(r["sent_at"]),
              "Replied": _day(r.get("replied_on")), "Ordered": _day(r.get("ordered_at")),
              "Received": _day(r.get("received_at")),
              "Reply": (r.get("reply") or "")[:200]} for r in hits]
    title = INTENT_TITLE[intent] + ((" — " + ", ".join(t["name"] for t in picked)) if picked else " — all types")
    return {"intent": intent, "title": title, "types": [t["name"] for t in picked],
            "speech": speech, "summary": speech, "caveat": caveat,
            "cols": cols, "rows": table, "count": n}


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "what is on order"
    res = answer(q)
    if res is None:
        print("(not a purchasing question)")
    else:
        print(f"[{res['intent']}] {res['title']}\n{res['speech']}")
        if res["caveat"]:
            print("note:", res["caveat"])
        for r in res["rows"]:
            print("  ", r)
