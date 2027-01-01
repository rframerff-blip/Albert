#!/usr/bin/env python3
"""Blueprint: purchasing -- orders, vendor quotes, payment and receiving.
Mounted at /purchasing on the merged Hippocampus app.

Order fields come from drugparms.md section 1, plus Order Type (purchase_type).
Send saves the order and posts it to #albert-to-albert leading with "Order Type:";
Save only is the street-vendor path. After that (purchasing_quotes_spec.md):
quotes from several vendors -> select one -> request payment details -> confirm
(PDF) -> paid -> received. Every card has a hand-editable form; the Grok and
WhatsApp pastes only fill the same fields faster.

Data: purchasing_store.py. Pastes, templates, email: purchasing_ingest.py.
PDF: purchasing_pdf.py. Tables: migrate_add_purchasing*.sql,
migrate_add_marketplace_replies.sql (IndiaMart / marketplace reply inbox).
"""
import os
import re
from contextlib import contextmanager
from urllib.parse import quote, urlencode

import psycopg
from psycopg.rows import dict_row
from flask import Blueprint, has_request_context, redirect, render_template_string, request, send_file, url_for

import albert_settings
import exit_nav
import purchasing_store as ps

purchasing_bp = Blueprint("purchasing", __name__, url_prefix="/purchasing")
CFG = {"db": albert_settings.hippo_db()}


# ------------------------------------------------------------------ opened from Albert (2026-11-24, the user)
# "If called by Albert, return to Albert." Albert opens Purchasing with
# ?return_to=albert. That marker rides on every Purchasing URL built while it is
# present -- tab links, order / vendor / reply links, form actions, the `next`
# fields and every redirect after a save -- so Exit goes back to Albert however
# far you went inside Purchasing. Only the value "albert" is ever carried (it is
# a key in exit_nav's fixed table, never a URL). Without it nothing changes.
ALBERT_KEY = "albert"


def from_albert():
    """True when this request carries Albert's came-from marker (return_to=albert or back=albert)."""
    return has_request_context() and exit_nav.key_from_request() == ALBERT_KEY


@purchasing_bp.url_defaults
def _keep_albert(endpoint, values):
    if "return_to" not in values and from_albert():
        values["return_to"] = ALBERT_KEY


@purchasing_bp.context_processor
def _albert_context():
    return {"from_albert": from_albert()}


def _with_albert(url):
    """A Purchasing URL string with the marker added when this request has it (and the URL does not)."""
    if not from_albert():
        return url
    base, hsh, frag = url.partition("#")
    path, _, query = base.partition("?")
    if any(kv.split("=", 1)[0] == "return_to" for kv in query.split("&") if kv):
        return url
    query = (query + "&" if query else "") + "return_to=" + ALBERT_KEY
    return f"{path}?{query}" + (hsh + frag if hsh else "")

FORMS = ("Tablet", "Capsule", "Powder", "Liquid", "Injectable", "Cream", "Softgel", "Other")
REQUIRED = (("item_name", "Item name"), ("strength_size", "Strength or size per unit"),
            ("form", "Form"), ("quantity", "Quantity to order"))
TEXT_FIELDS = ("item_name", "strength_size", "form", "quantity", "sites_to_check",
               "seller_preference", "budget", "deadline", "delivery_address", "prescription_note", "notes")


def connect():
    return psycopg.connect(dbname=CFG["db"], row_factory=dict_row)


@contextmanager
def tx():
    with connect() as conn, conn.cursor() as cur:
        yield cur
        conn.commit()


# ------------------------------------------------------------------ data
def types(cur, active_only=True):
    cur.execute("SELECT type_id, name, sort_order, active FROM purchase_type "
                + ("WHERE active " if active_only else "")
                + "ORDER BY sort_order, lower(name)")
    return cur.fetchall()


# Vendor categories ARE purchase_type rows (vendors.category_id -> purchase_type),
# so the Order Type dropdown is simply every active purchase_type, in sort_order
# (2026-11-24, the user: "add the updated categories from the vendor list to Order
# Type"). A category added for vendors later shows up here by itself; set
# active = false on a row to take it out of both lists.


def order_types(cur, active_only=True):
    """Order Type dropdown: the workflow types plus every vendor category."""
    return types(cur, active_only=active_only)


# Sites to check (2026-11-24): a combo box of the vendor list. The stored value is
# a vendor's name, this exact phrase, or any free text typed by hand (old orders
# kept "IndiaMart" / "LAZADA" and still work). The phrase is expanded when the
# message is built, from the order's own Order Type, so changing the type changes
# the set.
ALL_IN_CATEGORY = "All Vendors in Category"


def site_vendors(cur):
    """Active vendors for the Sites to check menu, one entry each."""
    cur.execute("""SELECT v.vendor_id, v.name, v.source_url, v.category_id, pt.name AS category_name
                     FROM vendors v LEFT JOIN purchase_type pt ON pt.type_id = v.category_id
                    WHERE v.active ORDER BY lower(v.name)""")
    return cur.fetchall()


def sites_detail(cur, sites, order_type_id):
    """-> (header, [lines]) for the Sites to check line of the message.
    All Vendors in Category: every active vendor of that Order Type, one line each
    (name: site). A vendor's name: that vendor with its site. Anything else: as typed."""
    sites = (sites or "").strip()
    if not sites:
        return None, []
    if sites.lower() == ALL_IN_CATEGORY.lower():
        cur.execute("SELECT name FROM purchase_type WHERE type_id = %s", (order_type_id,))
        row = cur.fetchone()
        cat = row["name"] if row else "this Order Type"
        cur.execute("SELECT name, source_url FROM vendors WHERE active AND category_id = %s ORDER BY lower(name)",
                    (order_type_id,))
        vs = cur.fetchall()
        if not vs:
            return f"All vendors in category {cat} (none on the vendor list yet)", []
        return (f"All vendors in category {cat} ({len(vs)}), check each one:",
                [f"- {v['name']}" + (f": {v['source_url']}" if v.get("source_url") else "") for v in vs])
    cur.execute("SELECT name, source_url FROM vendors WHERE active AND lower(name) = lower(%s) LIMIT 1", (sites,))
    v = cur.fetchone()
    if v:
        return v["name"] + (f" ({v['source_url']})" if v.get("source_url") else ""), []
    return sites, []


def vendor_category_types(cur):
    """Category dropdown on the vendor form; omit workflow types."""
    return [t for t in types(cur) if t["name"] not in ("Purchase", "Reorder")]


def get_order(cur, order_id):
    cur.execute("SELECT o.*, t.name AS order_type, i.status AS reply_status, i.answer AS slack_reply, "
                "i.answered_at, v.name AS vendor_name FROM purchase_orders o "
                "JOIN purchase_type t ON t.type_id = o.order_type_id "
                "LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id "
                "LEFT JOIN slack_inbox i ON i.thread_ts = o.slack_ts WHERE o.order_id = %s", (order_id,))
    return cur.fetchone()


def recent(cur, limit=25):
    cur.execute("SELECT o.order_id, o.item_name, o.quantity, o.status, o.source, o.created_at, "
                "t.name AS order_type, v.name AS vendor_name, "
                "(o.replied_at IS NOT NULL OR EXISTS ("
                "   SELECT 1 FROM marketplace_replies r WHERE r.order_id = o.order_id"
                ")) AS reply_received, "
                "(SELECT count(*) FROM marketplace_replies r WHERE r.order_id = o.order_id) AS reply_count "
                "FROM purchase_orders o "
                "JOIN purchase_type t ON t.type_id = o.order_type_id "
                "LEFT JOIN vendors v ON v.vendor_id = o.selected_vendor_id "
                "ORDER BY o.created_at DESC LIMIT %s", (limit,))
    rows = cur.fetchall()
    counts = ps.quote_counts(cur)
    for r in rows:
        label = ps.STATUS_LABEL.get(r["status"], r["status"])
        if r["status"] == "quotes_in" and r["order_id"] in counts:
            label += " ({}/{})".format(*counts[r["order_id"]])
        r["status_label"] = label
        r["delete_confirm"] = ps.order_delete_confirm(r["order_id"], r["item_name"], r["reply_count"])
    return rows


# ------------------------------------------------------------------ masterlists
# Order Type -> the masterlist that feeds the Item name pulldown. Keys are Order Type
# names run through _type_key() (case, spaces and punctuation ignored), so "[DRUGS]",
# "Drugs" and "drugs" all match "drugs". A loader takes a cursor and returns item names.
# To tie another Order Type to its own masterlist, write a loader and add a line here.
# Types with no entry get an empty pulldown. Item name is always free text either way.
def _drug_masterlist(cur):
    import drug_store
    return [r["name"] if isinstance(r, dict) else r[1] for r in drug_store.drug_choices(cur)]


MASTERLISTS = {
    "drugs": _drug_masterlist,
}


def _type_key(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def masterlist_for(cur, type_name):
    """Item names for one Order Type, or [] if it has no masterlist (or it won't load)."""
    loader = MASTERLISTS.get(_type_key(type_name))
    if not loader:
        return []
    try:
        with cur.connection.transaction():      # savepoint: a failed load can't break the page
            return [n for n in loader(cur) if n]
    except Exception:
        return []


def item_lists(cur, type_rows):
    """{type_id: [item names]} for the Order Type dropdown; each masterlist loads once."""
    loaded, out = {}, {}
    for t in type_rows:
        key = _type_key(t["name"])
        if key not in loaded:
            loaded[key] = masterlist_for(cur, t["name"])
        out[t["type_id"]] = loaded[key]
    return out


def _clean(form):
    vals = {k: (form.get(k) or "").strip() or None for k in TEXT_FIELDS}
    vals["search_other_sites"] = bool(form.get("search_other_sites"))
    vals["prescription_needed"] = bool(form.get("prescription_needed"))
    vals["source"] = "local" if form.get("source") == "local" else "grok"
    try:
        vals["order_type_id"] = int(form.get("order_type_id") or 0)
    except ValueError:
        vals["order_type_id"] = 0
    missing = [label for key, label in REQUIRED if not vals[key]]
    if not vals["order_type_id"]:
        missing.insert(0, "Order Type")
    return vals, missing


def save_order(cur, vals, order_id=None):
    cols = ["order_type_id", *TEXT_FIELDS, "search_other_sites", "prescription_needed", "source"]
    if order_id:
        cur.execute(f"UPDATE purchase_orders SET {', '.join(c + ' = %s' for c in cols)} "
                    "WHERE order_id = %s RETURNING order_id", [vals[c] for c in cols] + [order_id])
    else:
        cur.execute(f"INSERT INTO purchase_orders ({', '.join(cols)}, status_changed_at) "
                    f"VALUES ({', '.join(['%s'] * len(cols))}, now()) RETURNING order_id", [vals[c] for c in cols])
    return cur.fetchone()["order_id"]


def order_message(o, cur=None):
    """What goes to #albert-to-albert. Leads with Order Type; the rest is the
    [drugmaster] block from drugparms.md section 1. Empty optional fields are left out.
    With a cursor, Sites to check is spelled out (vendor sites; All Vendors in Category
    becomes one line per vendor of the order's type)."""
    yes = lambda b: "yes" if b else "no"
    lines = [f"Order Type: {o['order_type']}", "[drugmaster]",
             f"Item: {o['item_name']}",
             f"Strength/size: {o['strength_size']}",
             f"Form: {o['form']}",
             f"Quantity: {o['quantity']}"]
    site_lines = []
    sites = o.get("sites_to_check")
    if cur is not None and sites:
        sites, site_lines = sites_detail(cur, sites, o.get("order_type_id"))
    optional = [("Sites to check", sites),
                ("Seller preference", o.get("seller_preference")),
                ("Budget", o.get("budget")),
                ("Deadline", o.get("deadline")),
                ("Delivery address", o.get("delivery_address"))]
    for label, v in optional:
        if v:
            lines.append(f"{label}: {v}")
            if label == "Sites to check":
                lines.extend(site_lines)
    lines.append(f"Search other sites: {yes(o.get('search_other_sites'))}")
    rx = yes(o.get("prescription_needed"))
    if o.get("prescription_needed") and o.get("prescription_note"):
        rx += f" ({o['prescription_note']})"
    lines.append(f"Prescription needed: {rx}")
    # 2026-11-24: DrugMaster's vendor replies used to stay in its own chat. Ask for them here,
    # where reply_capture reads every message in this thread until a vendor is chosen.
    lines.append("Replies: post each vendor's reply in this thread, one message per vendor "
                 "(vendor name, phone / WhatsApp, email, price, quantity).")
    if re.search(r"indiamart", o.get("sites_to_check") or "", re.I):
        import albert_settings
        buyer = albert_settings.user_email()
        if buyer:
            lines.append(f"For IndiaMART login choose email {buyer}, request the code, then ask in this "
                         "thread \"IndiaMART code please\" and Albert will reply with it.")
        else:
            lines.append("For IndiaMART login use the buyer email configured for this install, request the code, "
                         "then ask in this thread \"IndiaMART code please\" and Albert will reply with it.")
    lines.append(f"Hippocampus order #{o['order_id']}")
    return "\n".join(lines)


def send_order(order_id):
    """Post the order to Slack and file it in the inbox. Returns (ok, message)."""
    import slack_bridge
    import slack_inbox
    with connect() as conn, conn.cursor() as cur:
        o = get_order(cur, order_id)
        text = order_message(o, cur) if o else ""
    if not o:
        return False, "That order is gone."
    ts, err = None, None
    try:
        inbox_id = slack_inbox.ask(text, source="purchasing")
        ts = (slack_inbox.get(inbox_id) or {}).get("thread_ts")
    except slack_inbox.InboxFull:
        try:
            _ch, ts, _own = slack_bridge.post(text)   # still sent; reply is read in Slack
        except slack_bridge.SlackError as e:
            err = str(e)
    except slack_bridge.SlackError as e:
        err = str(e)
    with tx() as cur:
        if err:
            cur.execute("UPDATE purchase_orders SET send_error = %s WHERE order_id = %s", (err, order_id))
            if o["status"] in ("saved", "send_failed"):
                ps.set_status(cur, order_id, "send_failed")
        else:
            cur.execute("UPDATE purchase_orders SET slack_ts = %s, send_error = NULL, source = 'grok', "
                        "sent_at = now() WHERE order_id = %s", (ts, order_id))
            ps.log_message(cur, order_id, None, "out", "grokslack", text)
            if o["status"] in ("saved", "send_failed"):
                ps.set_status(cur, order_id, "sent")
    if err:
        return False, f"Saved order #{order_id}, but it didn't send: {err}"
    if re.search(r"indiamart", o.get("sites_to_check") or "", re.I):
        try:                                   # watch Gmail / the thread / the phone for vendor replies
            import reply_capture
            with tx() as cur:
                reply_capture.start_watch(cur, order_id)
        except Exception:                      # noqa: BLE001 -- the order is sent either way
            pass
    return True, f"Order #{order_id} saved and sent to GrokSlack."


# ------------------------------------------------------------------ template helpers
def _money(v):
    return "—" if v is None else f"{v:,.2f}"


def _when(ts):
    if not ts:
        return "—"
    if hasattr(ts, "hour"):
        ts = ts.astimezone()
        return f"{ts:%b} {ts.day}, {ts:%Y} {ts.hour % 12 or 12}:{ts:%M %p}"
    return f"{ts:%b} {ts.day}, {ts:%Y}"


def _dtlocal(ts):
    return ts.astimezone().strftime("%Y-%m-%dT%H:%M") if ts else ""


def _wa(phone):
    d = re.sub(r"\D", "", phone or "")
    return f"https://wa.me/{d}" if d else ""


def _reply_via(r):
    """Via column: Internet / Other for Not Listed entries; otherwise the channel list."""
    src = (r.get("entry_source") or "") if hasattr(r, "get") else ""
    if src == "internet":
        return "Internet"
    if src == "other":
        detail = (r.get("entry_source_detail") or "").strip()
        return f"Other · {detail}" if detail else "Other"
    chans = r.get("channels") if hasattr(r, "get") else None
    ch = r.get("channel") if hasattr(r, "get") else None
    return ", ".join(chans or ([ch] if ch else []) or [])


# Package tracking (2026-12-09): Tracking > "Tracking Number and Company", under Paid.
TRACKING_CARRIERS = ("India Post / EMS", "DHL", "FedEx", "UPS", "Aramex", "PHLPost", "LBC")
GENERIC_TRACKER = "https://parcelsapp.com/en/tracking/"
# Carrier tracking pages that take the number in the URL. PHLPost and LBC pages don't, and India
# Post's deep link returns 502 (2026-12-09), so they
# (and any free-text company) use the generic tracker, which detects the carrier from the number.
CARRIER_TRACK_URLS = (
    (("dhl",), "https://www.dhl.com/global-en/home/tracking.html?tracking-id="),
    (("fedex", "fed ex"), "https://www.fedex.com/fedextrack/?trknbr="),
    (("ups",), "https://www.ups.com/track?tracknum="),
    (("aramex",), "https://www.aramex.com/track/shipments?ShipmentNumber="),
)


def track_url(number, company):
    """Tracking link for a saved tracking number, or None when there is no number."""
    import re
    n = (number or "").strip()
    if not n:
        return None
    c = " ".join((company or "").lower().replace("/", " ").replace("-", " ").split())
    words = set(re.findall(r"[a-z]+", c))
    q = quote(n, safe="")
    if words & {"phlpost", "philpost", "lbc"}:          # PHLPost EMS is not India Post
        return GENERIC_TRACKER + q
    for keys, base in CARRIER_TRACK_URLS:
        for k in keys:
            if (" " in k and k in c) or (" " not in k and k in words):
                return base + q
    return GENERIC_TRACKER + q


HELPERS = dict(money=_money, track_url=track_url, tracking_carriers=TRACKING_CARRIERS, when=_when, dtlocal=_dtlocal, wa=_wa, reply_via=_reply_via,
               labels=ps.STATUS_LABEL,
               statuses=ps.STATUSES, vendor_types=ps.VENDOR_TYPES, vendor_sources=ps.VENDOR_SOURCES,
               quote_statuses=ps.QUOTE_STATUSES, currencies=ps.CURRENCIES, pm_methods=ps.PM_METHODS,
               paid_methods=ps.PAID_METHODS, conditions=ps.CONDITIONS, problems=ps.PROBLEMS,
               channels=ps.CHANNELS, reliability_grades=ps.RELIABILITY_GRADES,
               reply_statuses=ps.REPLY_STATUSES, reply_channels=ps.REPLY_CHANNELS,
               reply_marketplaces=ps.REPLY_MARKETPLACES)


def render(tpl, **kw):
    return render_template_string(MACROS + tpl, **HELPERS, **kw)


# ------------------------------------------------------------------ look & feel
PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Purchasing</title>
<style>
:root { --ink:#1a1a18; --paper:#faf9f5; --line:#e5e2d9; --accent:#2f6f4f; --err:#8a2020; --mut:#6b6a64; }
* { box-sizing:border-box; }
body { margin:0; background:var(--paper); color:var(--ink);
       font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.wrap { max-width:1040px; margin:22px auto 56px; padding:0 20px; }
.nav { display:flex; gap:8px; align-items:center; margin-bottom:18px; flex-wrap:wrap; }
.nav a { text-decoration:none; color:var(--mut); font-weight:600; padding:6px 10px; border-radius:7px; }
.nav a.on { background:#fff; border:1px solid var(--line); color:var(--ink); }
.nav .sp { flex:1; }
h1 { font-size:20px; margin:0 0 2px; } .sub { color:var(--mut); margin:0 0 14px; font-size:13px; }
h3 { font-size:14px; margin:14px 0 6px; }
.card { background:#fff; border:1px solid var(--line); border-radius:10px; padding:16px 18px; margin-bottom:16px; }
.card h2 { font-size:12px; text-transform:uppercase; letter-spacing:.07em; color:var(--mut); margin:0 0 12px; font-weight:700; }
.banner { border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin-bottom:14px; }
.banner.ok { border-color:#bcd9c8; background:#eef7f1; }
.banner.err { border-color:#e0b8b8; background:#faeeee; color:var(--err); }
label { display:block; font-size:12px; color:var(--mut); margin:10px 0 3px; text-transform:uppercase; letter-spacing:.4px; }
label.check { text-transform:none; letter-spacing:0; font-size:14px; color:var(--ink); display:flex; gap:8px; align-items:center; }
input[type=text], input[type=date], input[type=datetime-local], input[type=number], textarea, select {
       width:100%; padding:8px 9px; border:1px solid var(--line); border-radius:6px; font:inherit; background:#fff; }
textarea { min-height:70px; resize:vertical; }
.grid { display:grid; grid-template-columns:1fr 1fr; gap:0 18px; }
.grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:0 14px; }
.btn { padding:9px 16px; border-radius:7px; border:1px solid var(--line); background:#fff;
       font:inherit; cursor:pointer; text-decoration:none; color:var(--ink); display:inline-block; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }
.btn.danger { color:var(--err); }
.btn.sm { padding:5px 10px; font-size:13px; }
.btn[disabled] { opacity:.45; cursor:not-allowed; }
.btns { display:flex; gap:10px; flex-wrap:wrap; margin-top:16px; align-items:center; }
.req:after { content:" *"; color:var(--err); }
.small { font-size:12px; color:var(--mut); }
.scroll { overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:14px; }
th { text-align:left; font-size:11px; color:var(--mut); text-transform:uppercase; padding:4px 6px; white-space:nowrap; }
td { padding:7px 6px; border-top:1px solid #f0eee7; vertical-align:top; }
tr.sel td { background:#f1f8f3; }
tr.more td { border-top:none; padding-top:0; }
.chip { display:inline-block; font-size:11px; font-weight:700; padding:2px 8px; border-radius:99px; background:#eef2f7; color:#3a5673; white-space:nowrap; }
.chip.sent, .chip.complete, .chip.q-selected { background:#eaf6ee; color:#2c7a4d; }
.chip.send_failed, .chip.problem, .chip.flag, .chip.q-declined { background:#faeeee; color:var(--err); }
.chip.quotes_in, .chip.vendor_selected, .chip.awaiting_payment_info, .chip.review { background:#fdf2e2; color:#a85a06; }
.chip.confirmed, .chip.paid, .chip.received, .chip.q-quoted { background:#e7f0fb; color:#2a5c9a; }
.chip.cancelled, .chip.q-rejected, .chip.dismissed { background:#eee; color:#777; }
.chip.cancelled { text-decoration:line-through; }
.chip.ok { background:#eaf6ee; color:#2c7a4d; }
.chip.promoted { background:#eaf6ee; color:#2c7a4d; }
.chip.new, .chip.reviewed { background:#fdf2e2; color:#a85a06; }
tr.clickable { cursor:pointer; }
tr.clickable:hover td { background:#f7f6f2; }
.track td:first-child { width:130px; color:var(--mut); font-size:13px; }
.track td:last-child { text-align:right; white-space:nowrap; }
form.inline { display:inline; margin:0; }
details { margin-top:6px; } details > summary { cursor:pointer; color:var(--accent); font-size:13px; font-weight:600; }
details[open] > summary { margin-bottom:6px; }
details.box { border:1px dashed var(--line); border-radius:8px; padding:8px 12px; margin-top:12px; }
pre { white-space:pre-wrap; background:#f5f3ec; border-radius:8px; padding:12px; font-size:13px; margin:0; }
dl.kv { display:grid; grid-template-columns:130px 1fr; gap:3px 12px; margin:0; font-size:14px; }
 .track-cluster { display:flex; flex-wrap:wrap; gap:6px 28px; margin:0 0 12px; padding:8px 10px;
   border:1px solid var(--line); border-radius:8px; background:#faf9f5; }
 .track-cluster > div { flex:0 1 auto; min-width:0; }
 .track-cluster .k { display:block; font-size:11px; color:var(--mut); text-transform:uppercase; letter-spacing:.4px; }
 .track-cluster .v { display:block; font-size:15px; font-weight:600; overflow-wrap:anywhere; }
 .page-label { font-size:12px; font-weight:700; letter-spacing:.08em; text-transform:uppercase; color:var(--accent); margin:0 0 4px; }
dl.kv dt { color:var(--mut); font-size:13px; } dl.kv dd { margin:0; }
.pm { border-top:1px solid #f0eee7; padding:8px 0; }
.combo { position:relative; }
.combo input[type=text] { padding-right:46px; }
.comboarrow { position:absolute; right:1px; top:1px; bottom:1px; width:42px; border:0; border-left:1px solid var(--line);
  background:#f7f6f2; border-radius:0 6px 6px 0; font-size:16px; color:var(--ink); cursor:pointer; touch-action:manipulation; }
.combolist { position:absolute; left:0; right:0; top:100%; z-index:20; margin:2px 0 0; padding:4px 0; list-style:none;
  max-height:min(320px, 50vh); overflow-y:auto; -webkit-overflow-scrolling:touch; background:#fff;
  border:1px solid var(--line); border-radius:8px; box-shadow:0 6px 18px rgba(0,0,0,.12); }
.combolist li { padding:10px 12px; min-height:44px; display:flex; justify-content:space-between; gap:10px;
  align-items:center; cursor:pointer; font-size:15px; }
.combolist li .cat { font-size:11px; color:var(--mut); white-space:nowrap; }
.combolist li.all { font-weight:700; color:var(--accent); border-bottom:1px solid #f0eee7; }
.combolist li.on, .combolist li:hover { background:#f1f8f3; }
.combolist li.none { color:var(--mut); cursor:default; }
@media (max-width:640px) { .wrap { margin:12px auto 40px; padding:0 12px; } .grid, .grid3 { grid-template-columns:1fr; }
  .nav .sp { display:none; } .btns .btn { flex:1 1 auto; text-align:center; min-height:44px; } dl.kv { grid-template-columns:1fr; } }
</style></head><body><div class=wrap>
<div class=nav>
  <a href="{{ url_for('.index') }}" class="{{ 'on' if tab=='orders' }}">Purchasing</a>
  <a href="{{ url_for('.vendor_list') }}" class="{{ 'on' if tab=='vendors' }}">Vendors</a>
  <a href="{{ url_for('.reply_list') }}" class="{{ 'on' if tab=='replies' }}">Replies</a>
  <a href="{{ url_for('.reports') }}" class="{{ 'on' if tab=='reports' }}">Reports</a>
  <a href="{{ url_for('.type_list') }}" class="{{ 'on' if tab=='types' }}">Order types</a>
  <span class=sp></span>
  <form method=post action="{{ url_for('.leave') }}" style="margin:0">
    <input type=hidden name=return_to value="{{ exit_to }}">
    <button class="btn sm" type=submit>Exit</button></form>
</div>
{% if msg %}<div class="banner {{ msg_kind }}">{{ msg }}</div>{% endif %}
{{ body|safe }}
</div>
<script>
function copyText(id, btn) {
  var t = document.getElementById(id).innerText;
  (navigator.clipboard ? navigator.clipboard.writeText(t) : Promise.reject()).then(
    function () { btn.textContent = 'Copied'; },
    function () { var r = document.createRange(); r.selectNode(document.getElementById(id));
                  getSelection().removeAllRanges(); getSelection().addRange(r); btn.textContent = 'Selected: copy it'; });
}
function filterSelect(inp, id) {
  var q = inp.value.toLowerCase(), sel = document.getElementById(id);
  Array.prototype.forEach.call(sel.options, function (o) { o.hidden = o.value && o.text.toLowerCase().indexOf(q) < 0; });
}
</script></body></html>"""

MACROS = """
{% macro inp(name, label, value='', type='text', req=False, ph='') -%}
<div><label class="{{ 'req' if req }}">{{ label }}</label>
<input type="{{ type }}" name="{{ name }}" value="{{ '' if value is none else value }}" placeholder="{{ ph }}"
 {{ 'required' if req }} {{ 'step=any' if type == 'number' }}></div>
{%- endmacro %}
{% macro sel(name, label, options, value='', blank='—') -%}
<div><label>{{ label }}</label><select name="{{ name }}">
{% if blank is not none %}<option value="">{{ blank }}</option>{% endif %}
{% for opt in options %}<option value="{{ opt }}" {{ 'selected' if value == opt }}>{{ opt.replace('_', ' ') }}</option>{% endfor %}
</select></div>
{%- endmacro %}
{% macro nexturl(u) %}<input type=hidden name=next value="{{ u }}">{% endmacro %}
{% macro vendor_fields(v, full=True) -%}
<div class=grid>
  {{ inp('name', 'Name', v.name if v, req=True) }}
  {{ sel('vendor_type', 'Type', vendor_types, v.vendor_type if v) }}
  {{ inp('phone', 'Phone / WhatsApp', v.phone if v, ph='+63 917 123 4567') }}
  {{ inp('contact_person', 'Contact person', v.contact_person if v) }}
  {{ inp('address_line1', 'Address', v.address_line1 if v) }}
  {{ inp('city', 'City', v.city if v) }}
  {{ inp('landmark', 'Landmark', v.landmark if v, ph='near Main St and 5th Ave, corner storefront') }}
  {% if full %}
  {{ sel('source', 'Source', vendor_sources, v.source if v) }}
  {{ inp('phone_alt', 'Other phone', v.phone_alt if v) }}
  {{ inp('email', 'Email', v.email if v) }}
  {{ inp('address_line2', 'Address line 2', v.address_line2 if v) }}
  {{ inp('barangay', 'Barangay', v.barangay if v) }}
  {{ inp('province', 'Province', v.province if v) }}
  {{ inp('postal_code', 'Postal code', v.postal_code if v) }}
  {{ inp('country', 'Country', v.country if v) }}
  {{ inp('hours', 'Hours', v.hours if v) }}
  {{ inp('source_url', 'Listing URL', v.source_url if v) }}
  {% endif %}
  <div>
    <label>Category</label>
    <select name="category_id">
      <option value="">—</option>
      {% for t in vendor_categories or [] %}
      <option value="{{ t.type_id }}" {{ 'selected' if v and v.category_id == t.type_id }}>{{ t.name }}</option>
      {% endfor %}
    </select>
  </div>
  {{ sel('reliability_grade', 'Reliability grade', reliability_grades, v.reliability_grade if v) }}
</div>
{% if full %}
<label>Processing Instruction</label>
<textarea name=processing_instructions placeholder="Login, search, shipping, payment, and bot-block notes">{{ v.processing_instructions or '' if v }}</textarea>
<label>Reliability</label>
<textarea name=reliability placeholder="Short finding, about 20 words">{{ v.reliability or '' if v }}</textarea>
<label>Notes</label><textarea name=notes>{{ v.notes or '' if v }}</textarea>
{% endif %}
{%- endmacro %}
{% macro quote_fields(q) -%}
<div class=grid3>
  {{ inp('price', 'Price', q.price if q, type='number') }}
  {{ sel('currency', 'Currency', currencies, (q.currency if q and q.currency) or 'PHP', blank=None) }}
  {{ inp('price_php', 'Price in PHP (typed)', q.price_php if q, type='number', ph='blank if PHP') }}
  {{ inp('unit', 'Unit', q.unit if q, ph='box of 100, kg') }}
  {{ inp('moq', 'MOQ', q.moq if q, type='number') }}
  {{ inp('qty_offered', 'Qty offered', q.qty_offered if q, type='number') }}
  {{ inp('shipping_cost', 'Shipping cost', q.shipping_cost if q, type='number') }}
  {{ inp('shipping_method', 'Shipping method', q.shipping_method if q) }}
  {{ inp('lead_time_days', 'Lead time (days)', q.lead_time_days if q, type='number') }}
</div>
<label>Quote notes</label><textarea name=notes style="min-height:44px">{{ q.notes or '' if q }}</textarea>
{%- endmacro %}
{% macro pm_fields(p) -%}
<div class=grid3>
  {{ sel('method', 'Method', pm_methods, p.method if p else 'bank', blank=None) }}
  {{ inp('account_name', 'Account name', p.account_name if p) }}
  {{ inp('account_no', 'Account / number', p.account_no if p) }}
  {{ inp('bank_name', 'Bank', p.bank_name if p) }}
  {{ inp('branch', 'Branch', p.branch if p) }}
  {{ inp('swift', 'SWIFT', p.swift if p) }}
  {{ inp('ifsc', 'IFSC', p.ifsc if p) }}
</div>
{%- endmacro %}
{% macro pm_list(pms, here) -%}
{% for p in pms %}
<div class=pm>
  <b>{{ p.method }}</b>{% if p.flagged_changed %} <span class="chip flag">CHANGED</span>{% endif %}
  {% if p.verified_at %}<span class="chip ok">looks right {{ when(p.verified_at) }}</span>{% else %}<span class="chip review">not checked</span>{% endif %}
  <span class=small>added {{ when(p.created_at) }}{% if p.received_order_id %} · order #{{ p.received_order_id }}{% endif %}</span>
  <div>{{ p.account_name or '' }} {{ p.account_no or '' }} {{ p.bank_name or '' }} {{ p.branch or '' }}
    {% if p.swift %}SWIFT {{ p.swift }}{% endif %} {% if p.ifsc %}IFSC {{ p.ifsc }}{% endif %}</div>
  {% if not p.verified_at %}
  <form class=inline method=post action="{{ url_for('.pm_verify', pm_id=p.pm_id) }}">{{ nexturl(here) }}
    <button class="btn sm primary" type=submit>Looks right</button></form>
  {% else %}
  <form class=inline method=post action="{{ url_for('.pm_verify', pm_id=p.pm_id) }}">{{ nexturl(here) }}
    <input type=hidden name=undo value=1><button class="btn sm" type=submit>Un-check</button></form>
  {% endif %}
  <details><summary>Edit</summary>
    <form method=post action="{{ url_for('.pm_save', pm_id=p.pm_id) }}">{{ nexturl(here) }}
      {{ pm_fields(p) }}<div class=btns><button class="btn sm primary" type=submit>Save</button></div></form>
    {% if p.raw_text %}<label>As received</label><pre>{{ p.raw_text }}</pre>{% endif %}
  </details>
</div>
{% else %}<p class=small>No payment methods on file.</p>{% endfor %}
{%- endmacro %}
{% macro pm_add(vendor_id, here, order_id=None) -%}
<details class=box><summary>Add payment method</summary>
<form method=post action="{{ url_for('.pm_add', vendor_id=vendor_id) }}">{{ nexturl(here) }}
  {% if order_id %}<input type=hidden name=order_id value="{{ order_id }}">{% endif %}
  {{ pm_fields(None) }}
  <label>Transcription (optional)</label><textarea name=raw_text placeholder="What the vendor said or wrote"></textarea>
  <label class=check><input type=checkbox name=verified value=1 checked> Looks right (I typed it from the vendor)</label>
  <div class=btns><button class="btn sm primary" type=submit>Add</button></div>
</form></details>
{%- endmacro %}
{% macro vendor_table(rows) -%}
<div class=scroll><table><thead><tr><th>Name</th><th>Category</th><th>Type</th><th>Grade</th><th>Phone</th><th>City</th><th>Orders</th><th>Quoted</th><th>Last used</th><th>Flags</th></tr></thead><tbody>
{% for v in rows %}
<tr><td><a href="{{ url_for('.vendor_page', vendor_id=v.vendor_id) }}">{{ v.name }}</a>{% if not v.active %} <span class=small>(inactive)</span>{% endif %}</td>
  <td>{{ v.category_name or '—' }}</td>
  <td>{{ v.vendor_type or '—' }}</td>
  <td>{{ v.reliability_grade or '—' }}</td>
  <td>{{ v.phone or '—' }}</td><td>{{ v.city or '—' }}</td>
  <td>{{ v.orders }}</td><td>{{ v.quoted_orders }}</td><td class=small>{{ when(v.last_used) if v.last_used else '—' }}</td>
  <td>{% if v.flagged %}<span class="chip flag">{{ v.flagged }} changed</span>{% endif %}</td></tr>
{% else %}<tr><td colspan=10 class=small>No vendors yet.</td></tr>{% endfor %}
</tbody></table></div>
{%- endmacro %}
"""

FORM = """
{% if not (o and o.order_id) %}
{# 2026-12-09: Receipts button moved here from the home screen's Financial card (the user). New Order page only. #}
<p class=receipts-link style="margin:0 0 8px"><a class="btn sm" href="/receipts/{{ '?return_to=albert' if from_albert }}">Receipts &rarr;</a></p>
{% endif %}
<h1>{{ 'Order #' ~ o.order_id if o and o.order_id else 'New order' }}
{% if o and o.order_id %} <span class="chip {{ o.status }}">{{ labels.get(o.status, o.status) }}</span>{% endif %}</h1>
<p class=sub>Fields from drugparms.md. <b>Send</b> saves the order and posts it to GrokSlack, leading with the Order Type.
<b>Save only</b> for a local purchase: then add the vendor under Quotes.</p>
<form method=post action="{{ url_for('.save', order_id=o.order_id) if o and o.order_id else url_for('.save') }}">
<div class=card>
  <h2>Order</h2>
  <div class=grid>
  <div><label class=req>Order Type</label>
  <select name=order_type_id id=order_type required>
    <option value="">— choose —</option>
    {% for t in types %}<option value="{{ t.type_id }}" {{ 'selected' if o and o.order_type_id == t.type_id }}>{{ t.name }}</option>{% endfor %}
  </select></div>
  <div><label>Source</label><select name=source>
    <option value=grok {{ 'selected' if not o or o.source != 'local' }}>Grok (internet price check)</option>
    <option value=local {{ 'selected' if o and o.source == 'local' }}>Local (street, pharmacy, market)</option>
  </select></div>
  </div>
  <div class=grid>
    <div><label class=req>Item name (generic, plus brand if it matters)</label>
      <input type=text name=item_name id=item_name list=item_options autocomplete=off value="{{ o.item_name or '' if o }}" placeholder="Pick from the masterlist or type any item" required>
      <datalist id=item_options>{% for n in lists.get(o.order_type_id if o else 0, []) %}<option value="{{ n }}">{% endfor %}</datalist>
      <span id=item_hint style="font-size:12px;color:var(--mut)"></span></div>
    <div><label class=req>Strength or size per unit</label>
      <input type=text name=strength_size value="{{ o.strength_size or '' if o }}" placeholder="1 kg bag, or 500 mg capsules" required></div>
    <div><label class=req>Form</label>
      <input type=text name=form list=forms value="{{ o.form or '' if o }}" placeholder="Powder, tablet, capsule, liquid" required>
      <datalist id=forms>{% for f in forms %}<option value="{{ f }}">{% endfor %}</datalist></div>
    <div><label class=req>Quantity to order</label>
      <input type=text name=quantity value="{{ o.quantity or '' if o }}" placeholder="2 bags, or 3 boxes of 100" required></div>
  </div>
</div>
<div class=card>
  <h2>Where and how</h2>
  <div class=grid>
    <div><label for=sites_to_check>Site(s) to check</label>
      <div class=combo id=sites_combo>
        <input type=text name=sites_to_check id=sites_to_check autocomplete=off autocapitalize=off spellcheck=false
               role=combobox aria-autocomplete=list aria-expanded=false aria-controls=sites_list
               value="{{ o.sites_to_check or '' if o }}" placeholder="Type a vendor, or tap the arrow">
        <button type=button class=comboarrow id=sites_arrow aria-label="Show all vendors" title="Show all vendors">&#9662;</button>
        <ul class=combolist id=sites_list role=listbox hidden></ul>
      </div>
      <span id=sites_hint class=small></span></div>
    <div><label>Brand or seller preference, or ones to avoid</label>
      <input type=text name=seller_preference value="{{ o.seller_preference or '' if o }}" placeholder="Official store only"></div>
    <div><label>Budget or maximum price</label>
      <input type=text name=budget value="{{ o.budget or '' if o }}" placeholder="Under PHP 1,500 total"></div>
    <div><label>Deadline or urgency</label>
      <input type=text name=deadline value="{{ o.deadline or '' if o }}" placeholder="Need within 7 days"></div>
  </div>
  <label class=check><input type=checkbox name=search_other_sites value=1 {{ 'checked' if o and o.search_other_sites }}> Search other sites too</label>
  <label>Delivery address, if not the default</label>
  <textarea name=delivery_address>{{ o.delivery_address or '' if o }}</textarea>
  <label class=check><input type=checkbox name=prescription_needed value=1 {{ 'checked' if o and o.prescription_needed }}> Prescription needed</label>
  <label>Where the Rx file is</label>
  <input type=text name=prescription_note value="{{ o.prescription_note or '' if o }}">
  <label>Notes (printed on the order PDF)</label>
  <textarea name=notes>{{ o.notes or '' if o }}</textarea>
</div>
<div class=btns>
  <button class="btn primary" type=submit name=action value=send>Send</button>
  <button class=btn type=submit name=action value=save>Save only</button>
  {% if o and o.order_id %}<a class=btn href="{{ url_for('.index') }}">New order</a>{% endif %}
</div>
</form>
<script>
(function () {
  // Item name pulldown follows the Order Type: each type's masterlist (item_lists()).
  var lists = {{ lists|tojson }};
  var sel = document.getElementById('order_type'), dl = document.getElementById('item_options'),
      hint = document.getElementById('item_hint');
  function fill() {
    var names = lists[sel.value] || [];
    dl.innerHTML = '';
    names.forEach(function (n) { var op = document.createElement('option'); op.value = n; dl.appendChild(op); });
    hint.textContent = !sel.value ? '' : names.length
      ? names.length + ' on the masterlist. Pick one or type your own.'
      : 'No masterlist for this Order Type. Type the item.';
  }
  sel.addEventListener('change', fill);
  fill();
})();
(function () {
  // Sites to check: a combo box of the vendors in the chosen Order Type's category
  // (2026-11-24: only that category, not every company). The arrow lists them;
  // typing filters by name (any part, any case). The first entry, All Vendors in
  // Category, means every one of them. Changing the Order Type refilters at once.
  // A value already in the box is never wiped: a vendor from another category is
  // kept (it is still checked) and flagged under the field. Free text is allowed.
  var ALL = {{ all_label|tojson }}, vendors = {{ site_vendors|tojson }};
  var inp = document.getElementById('sites_to_check'), list = document.getElementById('sites_list'),
      arrow = document.getElementById('sites_arrow'), hint = document.getElementById('sites_hint'),
      typeSel = document.getElementById('order_type'), box = document.getElementById('sites_combo');
  var items = [], on = -1;
  function inCat() { var t = +typeSel.value; return vendors.filter(function (v) { return t && v.category_id === t; }); }
  function typeName() { var o = typeSel.options[typeSel.selectedIndex]; return typeSel.value && o ? o.text : ''; }
  function close() { list.hidden = true; inp.setAttribute('aria-expanded', 'false'); on = -1; }
  function li(text, cls, cat, value) {
    var el = document.createElement('li'); el.setAttribute('role', 'option'); if (cls) el.className = cls;
    var a = document.createElement('span'); a.textContent = text; el.appendChild(a);
    if (cat) { var c = document.createElement('span'); c.className = 'cat'; c.textContent = cat; el.appendChild(c); }
    if (value !== undefined) {
      el.dataset.value = value;
      el.addEventListener('mousedown', function (e) { e.preventDefault(); });   // keep focus; no blur-before-click
      el.addEventListener('click', function () { pick(value); });
    }
    return el;
  }
  function open(all) {
    var q = all ? '' : inp.value.trim().toLowerCase(), cat = inCat(), tn = typeName();
    list.innerHTML = ''; items = [];
    if (!tn) {
      items.push(li('Pick an Order Type first to see its vendors.', 'none'));
    } else if (!cat.length) {
      items.push(li('No vendors in this category (' + tn + '). You can still type a site.', 'none'));
    } else {
      if (!q || ALL.toLowerCase().indexOf(q) >= 0) items.push(li(ALL, 'all', cat.length + ' in ' + tn, ALL));
      cat.forEach(function (v) {
        if (!q || v.name.toLowerCase().indexOf(q) >= 0) items.push(li(v.name, '', '', v.name));
      });
      if (!items.length) items.push(li('No ' + tn + ' vendor matches. Your text is kept as typed.', 'none'));
    }
    items.forEach(function (el) { list.appendChild(el); });
    list.hidden = false; inp.setAttribute('aria-expanded', 'true'); on = -1;
  }
  function pick(v) { inp.value = v; close(); show(); }
  function show() {
    var v = inp.value.trim();
    if (v.toLowerCase() === ALL.toLowerCase()) {
      var c = inCat(), tn = typeName();
      hint.textContent = !tn ? 'Pick an Order Type: every vendor of that type will be checked.'
        : c.length ? 'Checks all ' + c.length + ' ' + tn + ' vendors: ' + c.map(function (x) { return x.name; }).join(', ') + '.'
        : 'No vendors in ' + tn + ' yet. Add some on the Vendors tab, or pick a vendor.';
      return;
    }
    var m = vendors.filter(function (x) { return x.name.toLowerCase() === v.toLowerCase(); })[0];
    if (m && typeSel.value && m.category_id !== +typeSel.value) {
      hint.textContent = '\u26a0 ' + m.name + ' is not in ' + (typeName() || 'this Order Type') +
        (m.category_name ? ' (it is ' + m.category_name + ')' : '') + '. It will still be checked; pick another to change it.';
      return;
    }
    hint.textContent = m ? (m.source_url || '') : '';
  }
  function move(d) {
    var sel = items.filter(function (el) { return el.dataset.value !== undefined; });
    if (!sel.length) return;
    on = (on + d + sel.length) % sel.length;
    sel.forEach(function (el, i) { el.classList.toggle('on', i === on); });
    sel[on].scrollIntoView({block: 'nearest'});
  }
  inp.addEventListener('input', function () { open(false); show(); });
  inp.addEventListener('focus', function () { if (!inp.value) open(true); });
  inp.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { e.preventDefault(); if (list.hidden) open(!inp.value); else move(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); if (!list.hidden) move(-1); }
    else if (e.key === 'Enter' && !list.hidden) {
      var sel = items.filter(function (el) { return el.dataset.value !== undefined; });
      if (on >= 0 && sel[on]) { e.preventDefault(); pick(sel[on].dataset.value); }
      else if (sel.length === 1) { e.preventDefault(); pick(sel[0].dataset.value); }
    } else if (e.key === 'Escape') { close(); }
  });
  arrow.addEventListener('mousedown', function (e) { e.preventDefault(); });
  arrow.addEventListener('click', function () { if (list.hidden) { open(true); inp.focus({preventScroll: true}); } else close(); });
  document.addEventListener('click', function (e) { if (!box.contains(e.target)) close(); });
  typeSel.addEventListener('change', function () { show(); if (!list.hidden) open(false); });
  show();
})();
</script>
{{ cards|safe }}
{% if orders %}
<div class=card style="margin-top:16px">
  <h2>Recent orders</h2>
  <div class=scroll><table><thead><tr><th>#</th><th>Type</th><th>Item</th><th>Quantity</th><th>Vendor</th><th>Status</th><th>Reply Received</th><th>Entered</th><th></th></tr></thead><tbody>
  {% for r in orders %}
    <tr><td><a href="{{ url_for('.view', order_id=r.order_id) }}">{{ r.order_id }}</a></td><td>{{ r.order_type }}</td>
        <td><a href="{{ url_for('.view', order_id=r.order_id) }}">{{ r.item_name }}</a></td><td>{{ r.quantity }}</td>
        <td>{{ r.vendor_name or '—' }}</td>
        <td><span class="chip {{ r.status }}">{{ r.status_label }}</span></td>
        <td>{% if r.reply_received %}Yes{% endif %}</td>
        <td class=small>{{ r.created_at.strftime('%b') }} {{ r.created_at.day }}, {{ r.created_at.hour % 12 or 12 }}:{{ r.created_at.strftime('%M %p') }}</td>
        <td><form class=inline method=post action="{{ url_for('.order_delete', order_id=r.order_id) }}"
              onsubmit='return confirm({{ r.delete_confirm|tojson }})'>
          <button class="btn sm danger" type=submit>Delete</button></form></td></tr>
  {% endfor %}
  </tbody></table></div>
</div>
{% endif %}
"""

CARDS = """
{% set here = url_for('.view', order_id=o.order_id) %}
<div class=card style="margin-top:16px" id=grok>
  <h2>{{ 'Message sent to GrokSlack' if o.sent_at else 'Message for GrokSlack (not sent)' }}
    {% if o.send_error %}<span class="chip send_failed">send failed</span>{% endif %}</h2>
  {% if o.send_error %}<p class=small style="color:var(--err)">{{ o.send_error }}</p>{% endif %}
  <pre>{{ message }}</pre>
  {% if o.reply_status == 'answered' %}<h3>Grok replied {{ when(o.answered_at) }}</h3><pre>{{ o.slack_reply }}</pre>
  {% elif o.reply_status == 'waiting' %}<p class=small>Waiting on the Slack thread (checked automatically).</p>{% endif %}
  {# 2026-12-08: "Read vendors" (and its Paste Grok result box) replaced by Go to Replies.
     Total Replies = marketplace_replies rows linked to this order (o.reply_count, set in _form_page). #}
  <div class=btns>
    <a class="btn primary" href="{{ url_for('.reply_list', order=o.order_id) }}">Go to Replies</a>
    <span class=total-replies><b>Total Replies:</b> {{ o.reply_count or 0 }}</span>
  </div>
</div>

{% if sel_vendor %}
{% set v = sel_vendor %}
<div class=card id=vendor>
  <h2>Selected vendor</h2>
  <dl class=kv>
    <dt>Name</dt><dd><a href="{{ url_for('.vendor_page', vendor_id=v.vendor_id) }}">{{ v.name }}</a> {{ '· ' ~ v.vendor_type if v.vendor_type }}</dd>
    <dt>Phone</dt><dd>{% if v.phone %}<a href="{{ wa(v.phone) }}" target=_blank>{{ v.phone }}</a>{% else %}—{% endif %}</dd>
    <dt>Address</dt><dd>{{ [v.address_line1, v.address_line2, v.barangay, v.city, v.province, v.postal_code, v.country]|select|join(', ') or '—' }}</dd>
    <dt>Landmark</dt><dd>{{ v.landmark or '—' }}</dd>
    <dt>Contact person</dt><dd>{{ v.contact_person or '—' }}</dd>
    <dt>Hours</dt><dd>{{ v.hours or '—' }}</dd>
    <dt>Contacts</dt><dd>{% for c in sel_contacts %}{{ c.channel }}: {{ c.value }}{{ ', ' if not loop.last }}{% else %}—{% endfor %}</dd>
  </dl>
  <details><summary>Edit vendor</summary>
    <form method=post action="{{ url_for('.vendor_save', vendor_id=v.vendor_id) }}">{{ nexturl(here ~ '#vendor') }}
      {{ vendor_fields(v) }}<div class=btns><button class="btn sm primary" type=submit>Save vendor</button></div></form>
  </details>

  <h3>Payment methods on file</h3>
  {{ pm_list(sel_pms, here ~ '#vendor') }}
  {{ pm_add(v.vendor_id, here ~ '#vendor', o.order_id) }}

  <h3>Payment details from the vendor</h3>
  <div class=btns style="margin-top:4px">
    <form class=inline method=post action="{{ url_for('.request_payment', order_id=o.order_id) }}">
      <button class="btn sm {{ 'primary' if not req_msg }}" type=submit>{{ 'Make the request again' if req_msg else 'Request payment details' }}</button></form>
    <span class=small>Skippable: for a cash vendor, add a payment method of type cash.</span>
  </div>
  {% if req_msg %}
  <p class=small>Made {{ when(req_msg.sent_at) }}. Copy it into WhatsApp{% if v.phone %} (<a href="{{ wa(v.phone) }}" target=_blank>open chat</a>){% endif %}:</p>
  <pre id=reqmsg>{{ req_msg.body }}</pre>
  <div class=btns style="margin-top:6px"><button class="btn sm" type=button onclick="copyText('reqmsg', this)">Copy</button></div>
  {% endif %}
  <details class=box><summary>Paste payment reply</summary>
    <form method=post action="{{ url_for('.payment_paste', order_id=o.order_id) }}">
      <textarea name=text placeholder="The vendor's message with account details"></textarea>
      <div class=btns><button class="btn sm primary" type=submit>Read payment details</button></div></form></details>
</div>
{% endif %}

<div class=card id=tracking>
  <h2>Tracking <span class="chip {{ o.status }}">{{ labels.get(o.status, o.status) }}</span></h2>
  {# 2026-12-09: Strength / Quantity to Order / Form from the Order box (purchase_orders columns). #}
  <div class=track-cluster>
    <div><span class=k>Strength</span><span class=v>{{ o.strength_size or '—' }}</span></div>
    <div><span class=k>Quantity to Order</span><span class=v>{{ o.quantity or '—' }}</span></div>
    <div><span class=k>Form</span><span class=v>{{ o.form or '—' }}</span></div>
  </div>
  <table class=track><tbody>
  <tr><td>Sent</td><td>{{ when(o.sent_at) if o.sent_at else ('not sent' if o.source == 'grok' else 'local purchase') }}</td><td></td></tr>
  <tr><td>Replies</td><td class=total-replies>{{ o.reply_count or 0 }}</td><td></td></tr>
  {# TODO(replies-orders): Vendor will come from the Replies screen once a vendor is selected there.
     Not hooked up yet; shows the stored selected vendor if there is one, else a placeholder. #}
  <tr><td>Vendor</td><td>{{ o.vendor_name or '— (set from Replies)' }}</td><td></td></tr>
  <tr><td>Payment info</td><td>{% if verified %}{{ verified.method }} {{ verified.account_no or '' }} <span class="chip ok">checked</span>
      {% elif sel_vendor %}not checked yet{% else %}—{% endif %}
      {# 2026-12-09: Price from the Vendor particulars of the reply linked to the order's selected vendor. #}
      <div class=reply-price><b>Price:</b> {{ o.reply_price or '— (set from Replies)' }}</div></td><td></td></tr>
  <tr><td>Confirmed</td><td>{{ when(o.confirmed_at) }}
      {% if o.pdf_path %}<div><a href="{{ url_for('.order_pdf', order_id=o.order_id) }}" target=_blank>Order PDF</a></div>{% endif %}
      </td>
    {# TODO(replies-orders): "Confirmed — <Vendor>" will appear once the order is placed from
       Place An Order on the Replies screen. Static placeholder for now, not hooked to Replies. #}
    <td><span class="chip confirmed-msg">Confirmed — {{ o.vendor_name or '—' }}</span></td></tr>
  <tr><td>Paid</td><td>
      {% if o.paid_at %}{{ when(o.paid_at) }} · {{ o.paid_method or '' }} {{ money(o.paid_amount) }} {{ o.paid_currency or '' }}
        {% if o.paid_php is not none and o.paid_currency != 'PHP' %}(PHP {{ money(o.paid_php) }}){% endif %}
        {% if o.paid_ref %}<div class=small>Ref {{ o.paid_ref }}</div>{% endif %}{% endif %}
      <label class=check><input type=checkbox {{ 'checked' if o.paid_at }} onchange="document.getElementById('paidbox').hidden = !this.checked"> Paid</label>
      <div id=paidbox {{ '' if o.paid_at else 'hidden' }}>
      <form method=post action="{{ url_for('.paid', order_id=o.order_id) }}">
        <div class=grid3>
          {{ sel('paid_method', 'Method', paid_methods, o.paid_method or (verified.method if verified and verified.method in paid_methods else 'remitly'), blank=None) }}
          {{ inp('paid_ref', 'Reference', o.paid_ref) }}
          {{ inp('paid_at', 'Paid on', dtlocal(o.paid_at) or now_local, type='datetime-local') }}
          {{ inp('paid_amount', 'Amount sent', o.paid_amount, type='number', req=True) }}
          {{ sel('paid_currency', 'Currency', currencies, o.paid_currency or 'PHP', blank=None) }}
          {{ inp('paid_php', 'Amount in PHP (if not PHP)', o.paid_php if o.paid_currency != 'PHP' else '', type='number') }}
        </div>
        <div class=btns><button class="btn sm primary" type=submit>Save paid</button></div></form>
      {% if o.paid_at %}<form class=inline method=post action="{{ url_for('.paid_clear', order_id=o.order_id) }}" onsubmit="return confirm('Clear the payment record?')">
        <button class="btn sm danger" type=submit>Clear paid</button></form>{% endif %}
      </div></td><td></td></tr>
   <tr><td>Tracking Number and Company</td><td>
       {% set turl = track_url(o.tracking_number, o.tracking_company) %}
       {% if o.tracking_number %}<div class=saved-tracking>{{ o.tracking_number }}{% if o.tracking_company %} · {{ o.tracking_company }}{% endif %}
         · <a href="{{ turl }}" target=_blank rel=noopener>Track</a></div>{% endif %}
       <form method=post action="{{ url_for('.save_package_tracking', order_id=o.order_id) }}">
         <div class=grid>
           <div><label for=tracking_number>Tracking Number</label>
             <input type=text name=tracking_number id=tracking_number value="{{ o.tracking_number or '' }}" autocomplete=off></div>
           <div><label for=tracking_company>Company</label>
             <input type=text name=tracking_company id=tracking_company list=tracking_carriers value="{{ o.tracking_company or '' }}"
                    placeholder="Pick a carrier or type one" autocomplete=off></div>
         </div>
         <datalist id=tracking_carriers>{% for c in tracking_carriers %}<option value="{{ c }}">{% endfor %}</datalist>
         <div class=btns><button class="btn sm primary" type=submit>Save</button></div></form>
     </td><td></td></tr>
   <tr><td>Received</td><td>
      {% if receipts %}{% set r = receipts[0] %}{{ when(r.received_at) }} · {{ r.qty_received or '?' }} · {{ r.condition or '' }}
        {% if r.is_complete %}<span class="chip complete">complete</span>{% else %}<span class="chip problem">problem: {{ (r.problem_category or '').replace('_', ' ') }}</span>
        {% if r.problem_note %}<div class=small>{{ r.problem_note }}</div>{% endif %}{% endif %}
      {% elif o.received_at %}{{ when(o.received_at) }}{% else %}—{% endif %}
      <details {{ 'open' if o.status == 'paid' }}><summary>{{ 'Receive again (keeps history)' if receipts else 'Received…' }}</summary>
      <form method=post action="{{ url_for('.receive', order_id=o.order_id) }}">
        <div class=grid3>
          {{ inp('received_at', 'Received date', today, type='date', req=True) }}
          {{ inp('qty_received', 'Qty received', default_qty, type='number') }}
          {{ sel('condition', 'Condition', conditions, 'good', blank=None) }}
        </div>
        <label>Complete?</label>
        <label class=check><input type=radio name=is_complete value=yes checked> Yes, all good</label>
        <label class=check><input type=radio name=is_complete value=no> No, there's a problem</label>
        <div class=grid>{{ sel('problem_category', 'Problem (if no)', problems, '', blank='—') }}
          <div><label>Problem note</label><input type=text name=problem_note></div></div>
        <div class=btns><button class="btn sm primary" type=submit>Save receiving</button></div>
      </form></details>
      {% if receipts|length > 0 %}<details><summary>Receiving history ({{ receipts|length }})</summary>
        {% for r in receipts %}<div class=pm>{{ when(r.received_at) }} · qty {{ r.qty_received or '?' }} · {{ r.condition or '—' }} ·
          {{ 'complete' if r.is_complete else 'problem: ' ~ (r.problem_category or '') }} {{ r.problem_note or '' }}
          <details><summary>Edit</summary><form method=post action="{{ url_for('.receipt_save', receipt_id=r.receipt_id) }}">
            <div class=grid3>{{ inp('received_at', 'Received date', r.received_at.isoformat(), type='date', req=True) }}
              {{ inp('qty_received', 'Qty received', r.qty_received, type='number') }}
              {{ sel('condition', 'Condition', conditions, r.condition, blank='—') }}</div>
            <label class=check><input type=radio name=is_complete value=yes {{ 'checked' if r.is_complete }}> Complete</label>
            <label class=check><input type=radio name=is_complete value=no {{ 'checked' if not r.is_complete }}> Problem</label>
            <div class=grid>{{ sel('problem_category', 'Problem', problems, r.problem_category, blank='—') }}
              <div><label>Problem note</label><input type=text name=problem_note value="{{ r.problem_note or '' }}"></div></div>
            <div class=btns><button class="btn sm primary" type=submit>Save</button></div></form></details></div>
        {% endfor %}</details>{% endif %}
    </td><td></td></tr>
  <tr><td>Cancelled</td><td>{{ when(o.cancelled_at) }}</td>
    <td><form class=inline method=post action="{{ url_for('.track', order_id=o.order_id) }}"
          onsubmit='return confirm({{ ("Undo the cancel on order #" ~ o.order_id ~ "?" if o.status == "cancelled" else "Cancel order #" ~ o.order_id ~ "? It leaves every open list. You can undo this.")|tojson }})'>
      <input type=hidden name=what value=cancelled>{% if o.status == 'cancelled' %}<input type=hidden name=undo value=1>{% endif %}
      <button class="btn sm {{ '' if o.status == 'cancelled' else 'danger' }}" type=submit>{{ 'Undo cancel' if o.status == 'cancelled' else 'Cancel order' }}</button></form></td></tr>
  <tr><td>Delete</td><td class=small>Removes this order and its replies. The vendor list is not changed.</td>
    <td><form class=inline method=post action="{{ url_for('.order_delete', order_id=o.order_id) }}"
          onsubmit='return confirm({{ o.delete_confirm|tojson }})'>
      <button class="btn sm danger" type=submit>Delete order</button></form></td></tr>
  </tbody></table>
  <div class=btns>
    <form class=inline method=post action="{{ url_for('.set_status', order_id=o.order_id) }}"
          onsubmit="return confirm('Set order #{{ o.order_id }} to ' + this.status.value.replace(/_/g, ' ') + '?')">
      <select name=status style="width:auto">{% for s in statuses %}<option value="{{ s }}" {{ 'selected' if s == o.status }}>{{ labels[s] }}</option>{% endfor %}</select>
      <button class="btn sm" type=submit>Set status</button></form>
    <span class=small>For a purchase done in one sitting: Add Vendor to Vendor List → Add Reply with information in Replies Screen → Finish Payment Information in Place an Order on Replies Screen</span>
  </div>
  <details><summary>Edit dates</summary>
    <form method=post action="{{ url_for('.save_times', order_id=o.order_id) }}">
      <div class=grid3>
        {{ inp('sent_at', 'Sent', dtlocal(o.sent_at), type='datetime-local') }}
        {{ inp('confirmed_at', 'Confirmed', dtlocal(o.confirmed_at), type='datetime-local') }}
        {{ inp('paid_at', 'Paid', dtlocal(o.paid_at), type='datetime-local') }}
        {{ inp('received_at', 'Received', dtlocal(o.received_at), type='datetime-local') }}
        {{ inp('cancelled_at', 'Cancelled', dtlocal(o.cancelled_at), type='datetime-local') }}
      </div>
      <p class=small>A blank field clears that date. Status doesn't change here: use Set status.</p>
      <div class=btns><button class="btn sm primary" type=submit>Save dates</button></div></form>
  </details>
</div>

{% if msgs %}
<div class=card id=messages>
  <h2>Messages ({{ msgs|length }})</h2>
  {% for m in msgs %}
  <details><summary>{{ '→ out' if m.direction == 'out' else '← in' }} · {{ m.channel }}{{ ' · ' ~ m.vendor_name if m.vendor_name }} · {{ when(m.sent_at) }}</summary>
    <pre>{{ m.body }}</pre></details>
  {% endfor %}
</div>
{% endif %}
"""

VENDORS = """
<h1>Vendors</h1>
<p class=sub>Everyone who has quoted, sold or been asked: online sellers, pharmacies, street and market vendors.</p>
<div class=card>
  <details {{ 'open' if not rows }}><summary>New vendor</summary>
  <form method=post action="{{ url_for('.vendor_new') }}">{{ vendor_fields(None) }}
    <div class=btns><button class="btn primary" type=submit>Add vendor</button></div></form></details>
</div>
<div class=card>
  <h2>Filter</h2>
  <div class=btns style="margin-top:0">
    <a class="btn sm {{ 'primary' if not vtype }}" href="{{ url_for('.vendor_list') }}">All</a>
    {% for t in vendor_types %}<a class="btn sm {{ 'primary' if vtype == t }}" href="{{ url_for('.vendor_list', type=t) }}">{{ t }}</a>{% endfor %}
  </div>
</div>
<div class=card><h2>Vendors{{ ' · ' ~ vtype if vtype }}</h2>{{ vendor_table(rows) }}</div>
"""

VENDOR = """
{% set here = url_for('.vendor_page', vendor_id=v.vendor_id) %}
<h1>{{ v.name }} {% if not v.active %}<span class="chip cancelled">inactive</span>{% endif %}</h1>
<p class=sub>Vendor #{{ v.vendor_id }} · {{ v.vendor_type or 'type not set' }}{% for t in vendor_categories or [] if v.category_id == t.type_id %} · {{ t.name }}{% endfor %}{% if v.reliability_grade %} · grade {{ v.reliability_grade }}{% endif %} · added {{ when(v.created_at) }}
{% if v.first_seen_order_id %} · first seen on <a href="{{ url_for('.view', order_id=v.first_seen_order_id) }}">order #{{ v.first_seen_order_id }}</a>{% endif %}</p>
<div class=card>
  <h2>Vendor</h2>
  <form method=post action="{{ url_for('.vendor_save', vendor_id=v.vendor_id) }}">{{ nexturl(here) }}
    {{ vendor_fields(v) }}
    <label class=check><input type=checkbox name=active value=1 {{ 'checked' if v.active }}> Active (shows in the Add vendor list)</label>
    <input type=hidden name=has_active value=1>
    <div class=btns><button class="btn primary" type=submit>Save</button></div></form>
</div>
<div class=card>
  <h2>Contacts</h2>
  {% for c in cts %}<div class=pm>{{ c.channel }}: <b>{{ c.value }}</b>{% if c.is_primary %} <span class="chip ok">primary</span>{% endif %}
    <form class=inline method=post action="{{ url_for('.contact_delete', contact_id=c.contact_id) }}" onsubmit="return confirm('Remove this contact?')">
      <button class="btn sm danger" type=submit>Remove</button></form></div>
  {% else %}<p class=small>None yet. The phone above is added as a WhatsApp contact when saved.</p>{% endfor %}
  <form method=post action="{{ url_for('.contact_add', vendor_id=v.vendor_id) }}" class=btns>
    <select name=channel style="width:auto">{% for c in channels %}<option>{{ c }}</option>{% endfor %}</select>
    <input type=text name=value placeholder="+63 917 123 4567, email, or IndiaMart handle" style="flex:1 1 220px" required>
    <label class=check style="margin:0"><input type=checkbox name=is_primary value=1> primary</label>
    <button class="btn sm" type=submit>Add contact</button></form>
</div>
<div class=card>
  <h2>Payment history</h2>
  {{ pm_list(pms, here) }}
  {{ pm_add(v.vendor_id, here) }}
</div>
<div class=card>
  <h2>Quotes given ({{ qs|length }})</h2>
  <div class=scroll><table><thead><tr><th>Order</th><th>Item</th><th>Date</th><th>Price</th><th>PHP</th><th>Unit</th><th>Status</th></tr></thead><tbody>
  {% for q in qs %}<tr><td><a href="{{ url_for('.view', order_id=q.order_id) }}">#{{ q.order_id }}</a></td><td>{{ q.item_name }}</td>
    <td class=small>{{ when(q.quoted_at or q.created_at) }}</td><td>{{ money(q.price) }} {{ q.currency or '' }}</td>
    <td>{{ money(q.price_php) }}</td><td>{{ q.unit or '—' }}</td><td><span class="chip q-{{ q.status }}">{{ q.status }}</span></td></tr>
  {% else %}<tr><td colspan=7 class=small>No quotes yet.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
<div class=card>
  <h2>Orders ({{ ords|length }})</h2>
  <div class=scroll><table><thead><tr><th>Order</th><th>Item</th><th>Status</th><th>Confirmed</th><th>Paid (PHP)</th></tr></thead><tbody>
  {% for r in ords %}<tr><td><a href="{{ url_for('.view', order_id=r.order_id) }}">#{{ r.order_id }}</a></td><td>{{ r.item_name }} · {{ r.quantity }}</td>
    <td><span class="chip {{ r.status }}">{{ labels.get(r.status, r.status) }}</span></td><td class=small>{{ when(r.confirmed_at) }}</td><td>{{ money(r.paid_php) }}</td></tr>
  {% else %}<tr><td colspan=5 class=small>Not selected on any order yet.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
"""

REPORTS = """
<h1>Purchasing reports</h1>
<p class=sub>Plain tables. Amounts are PHP as typed on each payment.</p>
<div class=card>
  <h2>Open orders ({{ open|length }})</h2>
  <div class=scroll><table><thead><tr><th>#</th><th>Item</th><th>Status</th><th>Days in status</th><th>Vendor</th><th>Source</th></tr></thead><tbody>
  {% for r in open %}<tr><td><a href="{{ url_for('.view', order_id=r.order_id) }}">{{ r.order_id }}</a></td><td>{{ r.item_name }} · {{ r.quantity }}</td>
    <td><span class="chip {{ r.status }}">{{ labels.get(r.status, r.status) }}</span></td><td>{{ r.days }}</td>
    <td>{{ r.vendor_name or '—' }}</td><td>{{ r.source }}</td></tr>
  {% else %}<tr><td colspan=6 class=small>Nothing open.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
<div class=card>
  <h2>Problems ({{ probs|length }})</h2>
  <div class=scroll><table><thead><tr><th>#</th><th>Item</th><th>Vendor</th><th>Received</th><th>Category</th><th>Note</th></tr></thead><tbody>
  {% for r in probs %}<tr><td><a href="{{ url_for('.view', order_id=r.order_id) }}">{{ r.order_id }}</a></td><td>{{ r.item_name }}</td>
    <td>{{ r.vendor_name or '—' }}</td><td class=small>{{ when(r.received_at) }}</td>
    <td>{{ (r.problem_category or '—').replace('_', ' ') }}</td><td>{{ r.problem_note or '' }}</td></tr>
  {% else %}<tr><td colspan=6 class=small>No open problems.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
<div class=card>
  <h2>Spend by vendor</h2>
  <div class=scroll><table><thead><tr><th>Vendor</th><th>Type</th><th>Orders</th><th>Spent (PHP)</th><th>Problem rate</th><th>Last used</th></tr></thead><tbody>
  {% for r in spend %}<tr><td><a href="{{ url_for('.vendor_page', vendor_id=r.vendor_id) }}">{{ r.name }}</a></td><td>{{ r.vendor_type or '—' }}</td>
    <td>{{ r.orders }}</td><td>{{ money(r.spent_php) }}{% if r.unconverted %}<div class=small>{{ r.unconverted }} paid without a PHP amount</div>{% endif %}</td>
    <td>{{ '%d%%'|format(100 * r.problems / r.orders) if r.orders else '—' }}</td><td class=small>{{ when(r.last_used) }}</td></tr>
  {% else %}<tr><td colspan=6 class=small>No vendor selected on any order yet.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
<div class=card id=prices>
  <h2>Price history</h2>
  <form method=get action="{{ url_for('.reports') }}#prices" class=btns style="margin-top:0">{% if from_albert %}<input type=hidden name=return_to value=albert>{% endif %}
    <select name=item style="flex:1 1 240px"><option value="">— choose an item —</option>
      {% for i in items %}<option {{ 'selected' if i == item }}>{{ i }}</option>{% endfor %}</select>
    <button class="btn sm" type=submit>Show</button></form>
  {% if item %}
  <div class=scroll><table style="margin-top:10px"><thead><tr><th>Date</th><th>Vendor</th><th>Price (PHP)</th><th>Price</th><th>Unit</th><th>Order</th><th>Status</th></tr></thead><tbody>
  {% for r in history %}<tr><td class=small>{{ when(r.quoted_on) }}</td><td><a href="{{ url_for('.vendor_page', vendor_id=r.vendor_id) }}">{{ r.vendor_name }}</a></td>
    <td>{{ money(r.price_php) }}</td><td>{{ money(r.price) }} {{ r.currency or '' }}</td><td>{{ r.unit or '—' }}</td>
    <td><a href="{{ url_for('.view', order_id=r.order_id) }}">#{{ r.order_id }}</a></td><td><span class="chip q-{{ r.status }}">{{ r.status }}</span></td></tr>
  {% else %}<tr><td colspan=7 class=small>No priced quotes for {{ item }}.</td></tr>{% endfor %}
  </tbody></table></div>
  {% endif %}
</div>
<div class=card>
  <h2>Vendor list</h2>
  <div class=btns style="margin-top:0">
    <a class="btn sm {{ 'primary' if not vtype }}" href="{{ url_for('.reports') }}">All</a>
    {% for t in vendor_types %}<a class="btn sm {{ 'primary' if vtype == t }}" href="{{ url_for('.reports', type=t) }}">{{ t }}</a>{% endfor %}
    <a class="btn sm" href="{{ url_for('.vendor_list') }}">New vendor…</a>
  </div>
  {{ vendor_table(vrows) }}
</div>
"""

TYPES = """
<h1>Order types</h1>
<p class=sub>The choices in the Order Type dropdown (table purchase_type). Retired types stay on old orders but leave the dropdown.</p>
<div class=card>
  <h2>Types</h2>
  <table><thead><tr><th>Name</th><th>Order</th><th>In dropdown</th><th></th></tr></thead><tbody>
  {% for t in types %}
  <tr><form method=post action="{{ url_for('.type_save', type_id=t.type_id) }}">
    <td><input type=text name=name value="{{ t.name }}" required></td>
    <td style="width:90px"><input type=text name=sort_order value="{{ t.sort_order }}"></td>
    <td style="width:110px"><label class=check><input type=checkbox name=active value=1 {{ 'checked' if t.active }}> yes</label></td>
    <td style="width:80px"><button class="btn sm" type=submit>Save</button></td>
  </form></tr>
  {% endfor %}
  </tbody></table>
</div>
<div class=card>
  <h2>Add a type</h2>
  <form method=post action="{{ url_for('.type_add') }}" class=btns style="margin-top:0">
    <input type=text name=name placeholder="e.g. Sample request" required style="flex:1 1 220px">
    <button class="btn primary" type=submit>Add</button>
  </form>
</div>
"""


def page(body, tab="orders", msg=None, msg_kind="ok"):
    default = "home" if tab == "orders" else "purchasing"
    exit_to = exit_nav.resolve_key(default, module="purchasing")
    return render_template_string(PAGE, body=body, tab=tab, msg=msg, msg_kind=msg_kind,
                                  exit_to=exit_to)


def _flash_args():
    return request.args.get("msg"), request.args.get("kind", "ok")


def _go(msg, kind="ok", default=None):
    """Redirect to the form's `next` (only inside /purchasing) or `default`, with a flash."""
    target = request.form.get("next") or default or url_for(".index")
    if not target.startswith("/purchasing"):
        target = default or url_for(".index")
    base, _, frag = _with_albert(target).partition("#")
    sep = "&" if "?" in base else "?"
    return redirect(f"{base}{sep}{urlencode({'msg': msg, 'kind': kind})}" + (f"#{frag}" if frag else ""))


def _order_url(order_id, anchor=None):
    return url_for(".view", order_id=order_id) + (f"#{anchor}" if anchor else "")


def _confirm_state(cur, o):
    """(can_confirm, why not, verified payment method)."""
    if not o.get("selected_vendor_id"):
        return False, "Select a vendor first.", None
    pm = ps.verified_method(cur, o["selected_vendor_id"])
    if not pm:
        return False, "Confirm unlocks once a payment method is marked Looks right.", None
    return True, "", pm


def _cards(cur, o, vendor_categories=None):
    import datetime
    quotes = ps.quotes_for(cur, o["order_id"])
    sel_vendor = ps.get_vendor(cur, o["selected_vendor_id"]) if o.get("selected_vendor_id") else None
    can, why, verified = _confirm_state(cur, o)
    receipts = ps.receipts_for(cur, o["order_id"])
    sel_quote = next((q for q in quotes if q["status"] == "selected"), None)
    default_qty = (sel_quote or {}).get("qty_offered") or ps.to_int(o.get("quantity"))
    return render(
        CARDS, o=o, quotes=quotes, vendors=ps.vendor_choices(cur), message=order_message(o, cur),
        sel_vendor=sel_vendor, sel_contacts=ps.contacts(cur, sel_vendor["vendor_id"]) if sel_vendor else [],
        sel_pms=ps.payment_methods(cur, sel_vendor["vendor_id"]) if sel_vendor else [],
        req_msg=ps.last_out_whatsapp(cur, o["order_id"], sel_vendor["vendor_id"]) if sel_vendor else None,
        can_confirm=can, confirm_why=why, verified=verified, receipts=receipts,
        msgs=ps.messages_for(cur, o["order_id"]), default_qty=default_qty,
        today=datetime.date.today().isoformat(), now_local=_dtlocal(datetime.datetime.now().astimezone()),
        vendor_categories=vendor_categories or [])


def chosen_reply_price(cur, o):
    """Price (marketplace_replies.price_text) from the Vendor particulars of the reply chosen for this
    order: a reply on this order whose vendor_id is the order's selected vendor (set by
    Make Vendor/Place Order). Most recent first (last message, then promoted, then reply id).
    None when no vendor is selected or no such reply has a price."""
    if not o.get("selected_vendor_id"):
        return None
    cur.execute("""SELECT nullif(trim(r.price_text), '') AS price
                     FROM marketplace_replies r
                    WHERE r.order_id = %s AND r.vendor_id = %s
                      AND nullif(trim(r.price_text), '') IS NOT NULL
                    ORDER BY coalesce(r.last_received_at, r.received_at) DESC,
                             r.promoted_at DESC NULLS LAST, r.reply_id DESC
                    LIMIT 1""", (o["order_id"], o["selected_vendor_id"]))
    row = cur.fetchone()
    return row["price"] if row else None


def _form_page(o=None, msg=None, kind="ok"):
    with connect() as conn, conn.cursor() as cur:
        type_rows = order_types(cur)
        if o and o.get("order_id"):
            o = dict(o)
            cur.execute("SELECT count(*) AS n FROM marketplace_replies WHERE order_id = %s", (o["order_id"],))
            o["reply_count"] = cur.fetchone()["n"]
            o["delete_confirm"] = ps.order_delete_confirm(o["order_id"], o.get("item_name"), o["reply_count"])
            o["reply_price"] = chosen_reply_price(cur, o)
        cards = _cards(cur, o, vendor_categories=vendor_category_types(cur)) if o and o.get("order_id") and o.get("status") else ""
        body = render(FORM, o=o, types=type_rows, forms=FORMS, orders=recent(cur),
                      lists=item_lists(cur, type_rows), cards=cards,
                      site_vendors=[{"vendor_id": v["vendor_id"], "name": v["name"], "source_url": v["source_url"],
                                     "category_id": v["category_id"], "category_name": v["category_name"]}
                                    for v in site_vendors(cur)],
                      all_label=ALL_IN_CATEGORY,
                      vendor_categories=vendor_category_types(cur))
    return page(body, msg=msg, msg_kind=kind)


# ------------------------------------------------------------------ routes: orders
@purchasing_bp.get("/")
def index():
    return _form_page(None, *_flash_args())


@purchasing_bp.get("/<int:order_id>")
def view(order_id):
    with connect() as conn, conn.cursor() as cur:
        o = get_order(cur, order_id)
    if not o:
        return redirect(url_for(".index", msg="No such order.", kind="err"))
    return _form_page(o, *_flash_args())


@purchasing_bp.post("/save")
@purchasing_bp.post("/<int:order_id>/save")
def save(order_id=None):
    vals, missing = _clean(request.form)
    if missing:
        draft = dict(vals, order_id=order_id)
        return _form_page(draft, msg="Still needed: " + ", ".join(missing) + ".", kind="err")
    with tx() as cur:
        order_id = save_order(cur, vals, order_id)
    if request.form.get("action") == "send":
        ok, msg = send_order(order_id)
        return redirect(url_for(".view", order_id=order_id, msg=msg, kind="ok" if ok else "err"))
    return redirect(url_for(".view", order_id=order_id, msg=f"Order #{order_id} saved (not sent).", kind="ok"))


@purchasing_bp.post("/<int:order_id>/delete")
def order_delete(order_id):
    """Permanently delete this order and its replies. Vendors are kept. Nothing is posted."""
    import purchasing_pdf
    with tx() as cur:
        got = ps.delete_purchase_order(cur, order_id)
    if not got:
        return _go("That order isn't there.", "err", url_for(".index"))
    path = got.get("pdf_path")
    if path:
        root = os.path.realpath(purchasing_pdf.OUT_DIR)
        real = os.path.realpath(path)
        if real.startswith(root + os.sep) and os.path.isfile(real):
            try:
                os.remove(real)
            except OSError:
                pass
    name = got.get("item_name") or f"#{got['order_id']}"
    n = got.get("replies") or 0
    extra = f" and {n} {'reply' if n == 1 else 'replies'}" if n else ""
    return _go(f"Deleted order #{got['order_id']} ({name}){extra}.", "ok", url_for(".index"))


@purchasing_bp.post("/<int:order_id>/track")
def track(order_id):
    """Cancel order / Undo cancel (the other old buttons gave way to the quote flow)."""
    if request.form.get("what") != "cancelled":
        return redirect(url_for(".view", order_id=order_id, msg="Unknown action.", kind="err"))
    undo = request.form.get("undo") == "1"
    with tx() as cur:
        if undo:
            cur.execute("UPDATE purchase_orders SET cancelled_at = NULL WHERE order_id = %s", (order_id,))
            n = cur.rowcount
            if n:
                ps.set_status(cur, order_id, ps.derive_status(cur, order_id))
        else:
            n = ps.set_status(cur, order_id, "cancelled", stamp=True)
    if not n:
        return redirect(url_for(".index", msg="No such order.", kind="err"))
    return redirect(url_for(".view", order_id=order_id,
                            msg=f"Order #{order_id}: cancel undone." if undo else f"Order #{order_id} cancelled."))


@purchasing_bp.post("/<int:order_id>/status")
def set_status(order_id):
    status = request.form.get("status") or ""
    if status not in ps.STATUSES:
        return _go("Unknown status.", "err", _order_url(order_id, "tracking"))
    with tx() as cur:
        ps.set_status(cur, order_id, status, stamp=True)
    return _go(f"Order #{order_id} set to {ps.STATUS_LABEL[status]}.", "ok", _order_url(order_id, "tracking"))


@purchasing_bp.post("/<int:order_id>/times")
def save_times(order_id):
    try:
        with tx() as cur:
            ps.save_times(cur, order_id, request.form)
    except ValueError as e:
        return _go(str(e), "err", _order_url(order_id, "tracking"))
    return _go("Dates saved.", "ok", _order_url(order_id, "tracking"))


# ------------------------------------------------------------------ routes: quotes
@purchasing_bp.post("/<int:order_id>/grok_paste")
def grok_paste(order_id):
    import purchasing_ingest
    with tx() as cur:
        msg, ids = purchasing_ingest.ingest_grok_result(cur, order_id, request.form.get("text"))
    return _go(msg, "ok" if ids else "err", _order_url(order_id, "quotes"))


@purchasing_bp.post("/<int:order_id>/quotes/add")
def quote_add(order_id):
    f = request.form
    try:
        with tx() as cur:
            vid = int(f.get("vendor_id") or 0)
            if not vid:
                vals = ps.clean_vendor(f)
                vals.pop("notes", None)                  # that box is the quote's notes
                if not vals.get("name"):
                    raise ValueError("Pick an existing vendor or type the new vendor's name.")
                vals["source"] = vals.get("source") or "manual"
                vid, _created = ps.match_or_create_vendor(cur, vals.pop("name"), vals.pop("phone", None),
                                                          order_id, **vals)
            q = {k: f.get(k) for k in ps.QUOTE_FIELDS}
            status = f.get("status") or ("quoted" if ps.to_decimal(f.get("price")) is not None else "contacted")
            _qid, created = ps.add_quote(cur, order_id, vid, q, status=status)
            name = ps.get_vendor(cur, vid)["name"]
    except ValueError as e:
        return _go(str(e), "err", _order_url(order_id, "quotes"))
    return _go(f"{name} added to order #{order_id}." if created else f"{name} was already on this order; "
               "blank fields filled in.", "ok", _order_url(order_id, "quotes"))


@purchasing_bp.post("/quotes/<int:quote_id>/save")
def quote_save(quote_id):
    f = request.form
    status = f.get("status") or None
    try:
        with tx() as cur:
            q = ps.get_quote(cur, quote_id)
            if not q:
                return _go("That quote is gone.", "err")
            ps.save_quote(cur, quote_id, {k: f.get(k) for k in ps.QUOTE_FIELDS if k in f},
                          status=None if status == "selected" else status, confirm=f.get("confirm") == "1")
            if status == "selected" and q["status"] != "selected":
                ps.select_quote(cur, quote_id)
    except ValueError as e:
        return _go(str(e), "err", _order_url(q["order_id"], "quotes"))
    return _go("Fields confirmed." if f.get("confirm") == "1" else "Quote saved.", "ok",
               _order_url(q["order_id"], "quotes"))


@purchasing_bp.post("/quotes/<int:quote_id>/paste")
def quote_paste(quote_id):
    import purchasing_ingest
    with tx() as cur:
        q = ps.get_quote(cur, quote_id)
        if not q:
            return _go("That quote is gone.", "err")
        msg = purchasing_ingest.ingest_quote_reply(cur, quote_id, request.form.get("text"))
    return _go(msg, "ok", _order_url(q["order_id"], "quotes"))


@purchasing_bp.post("/quotes/<int:quote_id>/select")
def quote_select(quote_id):
    with tx() as cur:
        order_id = ps.select_quote(cur, quote_id)
    if not order_id:
        return _go("That quote is gone.", "err")
    return _go("Vendor selected.", "ok", _order_url(order_id, "vendor"))


@purchasing_bp.post("/quotes/<int:quote_id>/delete")
def quote_delete(quote_id):
    with tx() as cur:
        order_id = ps.delete_quote(cur, quote_id)
    if not order_id:
        return _go("That quote is gone.", "err")
    return _go("Removed from the order.", "ok", _order_url(order_id, "quotes"))


# ------------------------------------------------------------------ routes: payment
@purchasing_bp.post("/<int:order_id>/request_payment")
def request_payment(order_id):
    import purchasing_ingest
    with tx() as cur:
        o = get_order(cur, order_id)
        if not o or not o.get("selected_vendor_id"):
            return _go("Select a vendor first.", "err", _order_url(order_id, "quotes"))
        v = ps.get_vendor(cur, o["selected_vendor_id"])
        q = next((x for x in ps.quotes_for(cur, order_id) if x["status"] == "selected"), None)
        try:
            text = purchasing_ingest.payment_request(o, v, q)
        except (OSError, KeyError) as e:
            return _go(f"The message template couldn't be read ({e}).", "err", _order_url(order_id, "vendor"))
        ps.log_message(cur, order_id, v["vendor_id"], "out", "whatsapp", text)
        ps.advance(cur, order_id, "awaiting_payment_info")
    return _go("Request ready: copy it into WhatsApp.", "ok", _order_url(order_id, "vendor"))


@purchasing_bp.post("/<int:order_id>/payment_paste")
def payment_paste(order_id):
    import purchasing_ingest
    with tx() as cur:
        o = get_order(cur, order_id)
        if not o or not o.get("selected_vendor_id"):
            return _go("Select a vendor first.", "err", _order_url(order_id, "quotes"))
        msg, pm_id = purchasing_ingest.ingest_payment_reply(cur, order_id, o["selected_vendor_id"],
                                                            request.form.get("text"))
    return _go(msg, "ok" if pm_id else "err", _order_url(order_id, "vendor"))


@purchasing_bp.post("/vendors/<int:vendor_id>/payment")
def pm_add(vendor_id):
    f = request.form
    order_id = int(f.get("order_id") or 0) or None
    with tx() as cur:
        if not ps.get_vendor(cur, vendor_id):
            return _go("That vendor is gone.", "err")
        _pm, flagged = ps.add_payment_method(cur, vendor_id, f, raw_text=f.get("raw_text"), order_id=order_id,
                                             verified=bool(f.get("verified")))
    return _go("Payment method added." + (" It differs from the account on file: marked CHANGED." if flagged else ""),
               "ok", url_for(".vendor_page", vendor_id=vendor_id))


@purchasing_bp.post("/payment/<int:pm_id>/save")
def pm_save(pm_id):
    with tx() as cur:
        vid = ps.save_payment_method(cur, pm_id, request.form)
    if not vid:
        return _go("That payment method is gone.", "err")
    return _go("Payment method saved.", "ok", url_for(".vendor_page", vendor_id=vid))


@purchasing_bp.post("/payment/<int:pm_id>/verify")
def pm_verify(pm_id):
    undo = request.form.get("undo") == "1"
    with tx() as cur:
        vid = ps.verify_payment_method(cur, pm_id, undo=undo)
    if not vid:
        return _go("That payment method is gone.", "err")
    return _go("Marked not checked." if undo else "Marked Looks right.", "ok",
               url_for(".vendor_page", vendor_id=vid))


# ------------------------------------------------------------------ routes: confirm / paid / receiving
@purchasing_bp.post("/<int:order_id>/confirm")
def confirm(order_id):
    import purchasing_pdf
    with tx() as cur:
        o = get_order(cur, order_id)
        if not o:
            return redirect(url_for(".index", msg="No such order.", kind="err"))
        can, why, pm = _confirm_state(cur, o)
        if not can:
            return redirect(url_for(".view", order_id=order_id, msg=why, kind="err"))
        v = ps.get_vendor(cur, o["selected_vendor_id"])
        q = next((x for x in ps.quotes_for(cur, order_id) if x["status"] == "selected"), None)
        ps.confirm_order(cur, order_id, None)
        o = get_order(cur, order_id)
        try:
            path = purchasing_pdf.build(o, v, ps.contacts(cur, v["vendor_id"]), q, pm)
        except Exception as e:                                       # noqa: BLE001
            cur.connection.rollback()
            return redirect(url_for(".view", order_id=order_id, msg=f"The PDF failed: {e}", kind="err"))
        cur.execute("UPDATE purchase_orders SET pdf_path = %s WHERE order_id = %s", (path, order_id))
    return redirect(url_for(".order_pdf", order_id=order_id))


@purchasing_bp.get("/<int:order_id>/pdf")
def order_pdf(order_id):
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT pdf_path FROM purchase_orders WHERE order_id = %s", (order_id,))
        r = cur.fetchone()
    path = r and r["pdf_path"]
    if not path or not os.path.isfile(path):
        return redirect(url_for(".view", order_id=order_id, msg="No PDF yet: Confirm order makes one.", kind="err"))
    return send_file(path, mimetype="application/pdf", download_name=os.path.basename(path))


@purchasing_bp.post("/<int:order_id>/paid")
def paid(order_id):
    if ps.to_decimal(request.form.get("paid_amount")) is None:
        return _go("Type the amount sent.", "err", _order_url(order_id, "tracking"))
    try:
        with tx() as cur:
            ps.set_paid(cur, order_id, request.form)
    except ValueError as e:
        return _go(str(e), "err", _order_url(order_id, "tracking"))
    return _go(f"Order #{order_id} marked paid.", "ok", _order_url(order_id, "tracking"))


@purchasing_bp.post("/<int:order_id>/paid/clear")
def paid_clear(order_id):
    with tx() as cur:
        ps.clear_paid(cur, order_id)
    return _go("Payment record cleared.", "ok", _order_url(order_id, "tracking"))


@purchasing_bp.post("/<int:order_id>/package_tracking")
def save_package_tracking(order_id):
    """Tracking > Tracking Number and Company: save both on the order. Blank clears a value.
    Does not touch Paid or the order status."""
    number = (request.form.get("tracking_number") or "").strip() or None
    company = (request.form.get("tracking_company") or "").strip() or None
    with tx() as cur:
        cur.execute("UPDATE purchase_orders SET tracking_number = %s, tracking_company = %s "
                    "WHERE order_id = %s RETURNING order_id", (number, company, order_id))
        if not cur.fetchone():
            return _go("No such order.", "err", url_for(".index"))
    if number:
        msg = f"Tracking saved for order #{order_id}: {number}" + (f" ({company})" if company else "") + "."
    elif company:
        msg = f"Tracking company saved for order #{order_id}: {company}. No tracking number yet."
    else:
        msg = f"Tracking number and company cleared for order #{order_id}."
    return _go(msg, "ok", _order_url(order_id, "tracking"))


@purchasing_bp.post("/<int:order_id>/receive")
def receive(order_id):
    try:
        vals = ps.clean_receipt(request.form)
        with tx() as cur:
            ps.add_receipt(cur, order_id, vals)
    except ValueError as e:
        return _go(f"Not saved: {e}", "err", _order_url(order_id, "tracking"))
    return _go(f"Order #{order_id} received: " + ("complete." if vals["is_complete"] else "problem recorded."),
               "ok" if vals["is_complete"] else "err", _order_url(order_id, "tracking"))


@purchasing_bp.post("/receipts/<int:receipt_id>/save")
def receipt_save(receipt_id):
    try:
        vals = ps.clean_receipt(request.form)
        with tx() as cur:
            order_id = ps.save_receipt(cur, receipt_id, vals)
    except ValueError as e:
        return _go(f"Not saved: {e}", "err")
    if not order_id:
        return _go("That receipt is gone.", "err")
    return _go("Receiving record saved.", "ok", _order_url(order_id, "tracking"))


# ------------------------------------------------------------------ routes: marketplace replies
REPLIES = """
<h1>Vendor replies</h1>
<p class=sub>Every vendor reply to an IndiaMART request: email, IndiaMART, WhatsApp, SMS, calls and DrugMaster's Slack thread,
one row per vendor per order. Open one, check it, then <b>Make Vendor/Place Order</b> by clicking on the Vendor Name when ready to order.</p>
<div class=card>
  <h2>Watching for replies</h2>
  {% if watching %}
  <div class=scroll><table><thead><tr><th>Order</th><th>Since</th><th>Replies</th><th>Last found</th><th>Gmail checked</th><th></th></tr></thead><tbody>
  {% for w in watching %}<tr>
    <td><a href="{{ url_for('.view', order_id=w.order_id) }}">#{{ w.order_id }}</a> {{ w.item_name }} {{ w.strength_size }} · {{ w.quantity }}</td>
    <td class=small>{{ when(w.started_at) }}</td>
    <td><a href="{{ url_for('.reply_list', order=w.order_id) }}">{{ w.replies }}</a></td>
    <td class=small>{{ when(w.last_found_at) if w.last_found_at else '—' }}</td>
    <td class=small>{{ when(w.gmail_checked_at) if w.gmail_checked_at else 'not yet' }}</td>
    <td><form class=inline method=post action="{{ url_for('.watch_stop', order_id=w.order_id) }}" onsubmit="return confirm('Stop watching for replies to this order?')">
      <button class="btn sm" type=submit>Stop watching</button></form></td>
  </tr>{% endfor %}
  </tbody></table></div>
  <p class=small>Gmail every 10 minutes and DrugMaster's Slack thread every 2 minutes, until you choose a vendor (or 3 weeks).
    WhatsApp, SMS and calls come in as your phone forwards them.{% if cap.gmail_error %} <b>Gmail check failed:</b> {{ cap.gmail_error }}{% endif %}
    {% if cap.slack_error %} <b>Slack check failed:</b> {{ cap.slack_error }}{% endif %}</p>
  <form method=post action="{{ url_for('.reply_check') }}"><button class="btn sm primary" type=submit>Check now</button></form>
  {% else %}
  <p class=small>Not watching any order. Sending an order with IndiaMART in Sites to check starts watching; or start one here.</p>
  {% endif %}
  <form method=post action="{{ url_for('.watch_start') }}" class=btns>
    <input name=order_id type=number placeholder="Order #" style="max-width:140px" required>
    <button class="btn sm" type=submit>Start watching</button></form>
</div>
{% if forwards %}
<div class=card>
  <h2>Recent phone forwards</h2>
  <div class=scroll><table><thead><tr><th>When</th><th>App</th><th>Sender</th><th>Result</th></tr></thead><tbody>
  {% for f in forwards[:10] %}<tr><td class=small>{{ when(f.at) }}</td><td>{{ f.app or '—' }}</td><td>{{ f.sender or '—' }}</td><td class=small>{{ f.result }}</td></tr>{% endfor %}
  </tbody></table></div>
  <p class=small>What your phone sent since the last restart. Message text isn't shown; IndiaMART login codes are kept 10 minutes for the login, never filed here.</p>
</div>
{% endif %}
<div class=card>
  <h2>Filter</h2>
  <div class=btns style="margin-top:0">
    <a class="btn sm {{ 'primary' if not status }}" href="{{ url_for('.reply_list', order=order_id, source=entry_source) }}">All</a>
    {% for s in reply_statuses %}
    <a class="btn sm {{ 'primary' if status == s }}" href="{{ url_for('.reply_list', status=s, order=order_id, source=entry_source) }}">{{ s }}</a>
    {% endfor %}
    {% if order_id %}<a class="btn sm" href="{{ url_for('.reply_list', status=status, source=entry_source) }}">All orders</a>{% endif %}
  </div>
  <div class=btns>
    <a class="btn sm {{ 'primary' if not entry_source }}" href="{{ url_for('.reply_list', status=status, order=order_id) }}">All sources</a>
    <a class="btn sm {{ 'primary' if entry_source == 'internet' }}" href="{{ url_for('.reply_list', status=status, order=order_id, source='internet') }}">Internet</a>
    <a class="btn sm {{ 'primary' if entry_source == 'other' }}" href="{{ url_for('.reply_list', status=status, order=order_id, source='other') }}">Other</a>
  </div>
  <p class=small>Source is how the reply was found: Grok / DrugMaster replies show their channel (Slack, email, IndiaMART, WhatsApp).
    Not Listed entries show Internet or Other.</p>
</div>
<div class=card>
  <h2>Replies{{ ' · order #' ~ order_id if order_id }}{{ ' · ' ~ status if status }}{{ ' · ' ~ (entry_source|capitalize) if entry_source }} ({{ rows|length }})</h2>
  <div class=scroll><table><thead><tr>
    <th>Last</th><th>Order</th><th>Vendor</th><th>WhatsApp / phone</th><th>Email</th><th>Price</th><th>Via</th><th>Msgs</th><th>Status</th>
  </tr></thead><tbody>
  {% for r in rows %}
  <tr class=clickable onclick="location.href='{{ url_for('.reply_page', reply_id=r.reply_id) }}'">
    <td class=small>{{ when(r.last_at) }}</td>
    <td>{% if r.order_id %}#{{ r.order_id }}{% if r.order_item %} <span class=small>{{ r.order_item }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.vendor_name %}<b>{{ r.vendor_name }}</b>{% else %}<span class=small>unknown</span>{% endif %}
      {% if r.linked_vendor_name %}<div class=small>→ {{ r.linked_vendor_name }}</div>{% endif %}</td>
    <td>{{ r.whatsapp or r.phone or '—' }}{% if r.whatsapp %} <span class=small>WA</span>{% endif %}</td>
    <td class=small>{{ r.email or '—' }}</td>
    <td class=small>{{ r.price_text or '—' }}</td>
    <td class=small>{{ reply_via(r) }}</td>
    <td>{{ r.message_count or 1 }}</td>
    <td onclick="event.stopPropagation()"><span class="chip {{ r.status }}">{{ r.status }}</span>
      {% if r.needs_review %}<span class="chip review">review</span>{% endif %}
      <form class=inline method=post action="{{ url_for('.reply_delete', reply_id=r.reply_id) }}"
            onsubmit="return confirm('Delete this reply?\n\nThe order is not changed.\n\nOK = Yes\nCancel = No')">
        <button class="btn sm danger" type=submit>Delete</button></form></td>
  </tr>
  {% else %}<tr><td colspan=9 class=small>No replies yet. They appear here as they come in; you can also paste one below.</td></tr>{% endfor %}
  </tbody></table></div>
</div>
<div class=card>
  <h2>Not Listed</h2>
  <p class=small>A quote from a vendor already on the Vendor list, found on the internet or another source
    (not Grok / DrugMaster, and not a local street / pharmacy / market purchase).
    To add someone new, use <a href="{{ url_for('.vendor_list') }}">New vendor</a> on the Vendors page first.</p>
  <form method=post action="{{ url_for('.reply_not_listed') }}" id=nl_form>
    <div class=grid>
      <div>
        <label class=req>Order number</label>
        <select name=order_id required>
          <option value="">Choose an order…</option>
          {% for o in orders or [] %}
          <option value="{{ o.order_id }}" {{ 'selected' if order_id and order_id == o.order_id }}>{{ o.label }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label class=req>Vendor</label>
        <div class=combo id=nl_vendor_combo>
          <input type=text name=vendor_name id=nl_vendor_name autocomplete=off autocapitalize=off spellcheck=false
                 role=combobox aria-autocomplete=list aria-expanded=false aria-controls=nl_vendor_list
                 placeholder="Type to find a vendor" required>
          <button type=button class=comboarrow id=nl_vendor_arrow aria-label="Show all vendors" title="Show all vendors">&#9662;</button>
          <ul class=combolist id=nl_vendor_list role=listbox hidden></ul>
        </div>
        <input type=hidden name=vendor_id id=nl_vendor_id value="">
      </div>
      <div><label>WhatsApp</label>
        <input type=text name=whatsapp id=nl_whatsapp placeholder="+91 98765 43210"></div>
      <div><label>Phone</label>
        <input type=text name=phone id=nl_phone placeholder="+91 98765 43210"></div>
      <div><label>Email</label>
        <input type=text name=email id=nl_email></div>
      {{ inp('price_text', 'Price', '') }}
      <div><label>Contact</label>
        <input type=text name=contact_person id=nl_contact></div>
      <div>
        <label class=req>Source</label>
        <select name=entry_source required>
          <option value="">Choose…</option>
          <option value="internet">Internet</option>
          <option value="other">Other</option>
        </select>
      </div>
      {{ inp('entry_source_detail', 'Other source (if Other)', '', ph='Where you found them') }}
    </div>
    <label>Message</label>
    <textarea name=message style="min-height:80px" placeholder="Quote, terms, or a note about this vendor"></textarea>
    <p class=small>Pick a vendor from the list (type to find the name). WhatsApp, phone, email and contact fill in from the Vendor list and you can edit them for this reply. The order's Reply Received column will show Yes after you save.</p>
    <div class=btns><button class="btn primary" type=submit>Save not listed</button></div>
  </form>
  <script>
  (function () {
    var vendors = {{ nl_vendors|tojson }};
    var inp = document.getElementById('nl_vendor_name'), hid = document.getElementById('nl_vendor_id'),
        list = document.getElementById('nl_vendor_list'), arrow = document.getElementById('nl_vendor_arrow'),
        box = document.getElementById('nl_vendor_combo');
    if (!inp || !list || !hid) return;
    var items = [], on = -1;
    function close() { list.hidden = true; inp.setAttribute('aria-expanded', 'false'); on = -1; }
    function norm(s) { return (s || '').replace(/\\s+/g, ' ').trim().toLowerCase(); }
    function find(q) {
      q = (q || '').trim().toLowerCase();
      return vendors.filter(function (v) { return !q || (v.name || '').toLowerCase().indexOf(q) >= 0; });
    }
    function exact(q) {
      q = norm(q);
      if (!q) return null;
      return vendors.filter(function (v) { return norm(v.name) === q; })[0] || null;
    }
    function fill(v) {
      hid.value = v.vendor_id;
      inp.value = v.name;
      var wa = document.getElementById('nl_whatsapp'), ph = document.getElementById('nl_phone'),
          em = document.getElementById('nl_email'), cp = document.getElementById('nl_contact');
      if (wa) wa.value = v.whatsapp || v.phone || '';
      if (ph) ph.value = v.phone || '';
      if (em) em.value = v.email || '';
      if (cp) cp.value = v.contact_person || '';
    }
    function li(text, v) {
      var el = document.createElement('li'); el.setAttribute('role', 'option'); el.textContent = text;
      if (v) {
        el.dataset.value = String(v.vendor_id);
        el.addEventListener('mousedown', function (e) { e.preventDefault(); });
        el.addEventListener('click', function () { fill(v); close(); });
      } else el.className = 'none';
      return el;
    }
    function open(all) {
      var hits = find(all ? '' : inp.value);
      list.innerHTML = ''; items = [];
      if (!vendors.length) items.push(li('No vendors on the list yet. Add one on the Vendors page.', null));
      else if (!hits.length) items.push(li('No vendor matches. Add them with New vendor on the Vendors page.', null));
      else hits.forEach(function (v) { items.push(li(v.name, v)); });
      items.forEach(function (el) { list.appendChild(el); });
      list.hidden = false; inp.setAttribute('aria-expanded', 'true'); on = -1;
    }
    function move(d) {
      var sel = items.filter(function (el) { return el.dataset.value; });
      if (!sel.length) return;
      on = (on + d + sel.length) % sel.length;
      sel.forEach(function (el, i) { el.classList.toggle('on', i === on); });
      sel[on].scrollIntoView({block: 'nearest'});
    }
    function sync() {
      var v = exact(inp.value);
      if (v) fill(v); else hid.value = '';
    }
    inp.addEventListener('input', function () { sync(); open(false); });
    inp.addEventListener('focus', function () { open(!inp.value); });
    inp.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); if (list.hidden) open(!inp.value); else move(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); if (!list.hidden) move(-1); }
      else if (e.key === 'Enter' && !list.hidden) {
        var sel = items.filter(function (el) { return el.dataset.value; });
        if (on >= 0 && sel[on]) {
          e.preventDefault();
          var id = +sel[on].dataset.value;
          var v = vendors.filter(function (x) { return x.vendor_id === id; })[0];
          if (v) fill(v);
          close();
        }
      } else if (e.key === 'Escape') close();
    });
    inp.addEventListener('blur', function () { setTimeout(close, 150); });
    if (arrow) arrow.addEventListener('mousedown', function (e) { e.preventDefault(); });
    if (arrow) arrow.addEventListener('click', function () { if (list.hidden) { inp.focus(); open(true); } else close(); });
    document.addEventListener('click', function (e) { if (box && !box.contains(e.target)) close(); });
  })();
  </script>
</div>
"""

REPLY = """
{% set here = url_for('.reply_page', reply_id=r.reply_id) %}
<p class=page-label>Order Page</p>
<h1>{% if r.vendor_name %}{{ r.vendor_name }}{% else %}Marketplace reply{% endif %}
  <span class="chip {{ r.status }}">{{ r.status }}</span>
  {% if r.needs_review %}<span class="chip review">needs review</span>{% endif %}</h1>
<p class=sub>Reply #{{ r.reply_id }} · {{ r.marketplace }} · {{ reply_via(r) }} · {{ r.message_count or 1 }} message{{ 's' if (r.message_count or 1) > 1 }} · first {{ when(r.received_at) }}{% if r.last_received_at and r.last_received_at != r.received_at %} · last {{ when(r.last_received_at) }}{% endif %}
  {% if r.order_id %} · order <a href="{{ url_for('.view', order_id=r.order_id) }}">#{{ r.order_id }}</a>{% if r.order_item %} ({{ r.order_item }}){% endif %}{% endif %}
  {% if r.vendor_id %} · on Vendors as <a href="{{ url_for('.vendor_page', vendor_id=r.vendor_id) }}">{{ r.linked_vendor_name or ('#' ~ r.vendor_id) }}</a>{% endif %}
</p>
<p><a class="btn sm" href="{{ url_for('.reply_list') }}">← All replies</a>{% if r.order_id %} <a class="btn sm" href="{{ url_for('.reply_list', order=r.order_id) }}">Replies to order #{{ r.order_id }}</a>{% endif %}</p>

<div class=card>
  <h2>Make Vendor</h2>
  {% if r.order_id %}
  <p>Puts <b>{{ r.vendor_name or r.whatsapp or r.phone or 'this vendor' }}</b> on the Vendor list with everything on this page, selects them on
    order #{{ r.order_id }}{% if r.order_item %} ({{ r.order_item }}){% endif %} and marks it ordered, stops watching for more replies, then opens
    {% if contact_kind == 'whatsapp' %}<b>WhatsApp</b> to {{ contact_to }}{% elif contact_kind == 'gmail' %}<b>Gmail</b> to {{ contact_to }}{% else %}nothing (no WhatsApp, phone or email yet){% endif %}
    with <i>{{ order_text }}</i> for you to finish. Nothing is sent.</p>
  {% else %}
  <p class=small>Saves <b>{{ r.vendor_name or r.whatsapp or r.phone or 'this vendor' }}</b> to the Vendor list with everything on this page:
    a new vendor is created, or an existing one is updated where the fields differ. No Order # is set, so nothing is ordered.</p>
  {% endif %}
  {# The button submits the Vendor particulars form below, so unsaved edits on this screen are used. #}
  <div class=btns><button class="btn primary" type=submit form=reply_fields
        formaction="{{ url_for('.reply_order', reply_id=r.reply_id) }}">Make Vendor/Place Order</button></div>
</div>

<div class=card>
  <h2>Vendor particulars</h2>
  <form method=post action="{{ url_for('.reply_save', reply_id=r.reply_id) }}" id=reply_fields>{{ nexturl(here) }}
    <div class=grid>
      {{ inp('vendor_name', 'Vendor name', r.vendor_name) }}
      {{ inp('phone', 'Phone', r.phone, ph='+91 98765 43210') }}
      {{ inp('whatsapp', 'WhatsApp', r.whatsapp, ph='+91 98765 43210') }}
      <div><label for=reply_price>Price</label>
        <input type=text name=price_text id=reply_price value="{{ r.price_text or '' }}"></div>
      {{ inp('quantity_text', 'Quantity / MOQ', r.quantity_text) }}
      {{ inp('phone_alt', 'Other phone', r.phone_alt) }}
      {{ inp('email', 'Email', r.email) }}
      {{ inp('contact_person', 'Contact person', r.contact_person) }}
      {{ inp('source_url', 'Listing URL', r.source_url) }}
      {{ inp('address_line1', 'Address', r.address_line1) }}
      {{ inp('city', 'City', r.city) }}
      {{ inp('country', 'Country', r.country) }}
      {{ inp('subject', 'Subject / title', r.subject) }}
      {{ inp('order_id', 'Order #', r.order_id or '', type='number') }}
      {{ sel('marketplace', 'Marketplace', reply_marketplaces, r.marketplace or 'indiamart', blank=None) }}
      {{ sel('channel', 'Channel', reply_channels, r.channel or 'indiamart', blank=None) }}
      {{ sel('entry_source', 'Source (Not Listed)', ('internet', 'other'), r.entry_source) }}
      {{ inp('entry_source_detail', 'Other source detail', r.entry_source_detail) }}
      {{ sel('status', 'Status', reply_statuses, r.status, blank=None) }}
    </div>
    <label>Notes</label><textarea name=notes>{{ r.notes or '' }}</textarea>
    <label class=check><input type=checkbox name=confirm value=1 {{ 'checked' if not r.needs_review }}> Fields look right (clears needs review)</label>
    <div class=btns>
      <button class="btn primary" type=submit>Save</button>
    </div>
  </form>
  {% if r.status != 'promoted' %}
  <form method=post action="{{ url_for('.reply_dismiss', reply_id=r.reply_id) }}" style="margin-top:10px"
        onsubmit="return confirm('Dismiss this reply?')">
    <button class="btn sm danger" type=submit>Dismiss</button>
  </form>
  {% endif %}
</div>

<div class=card>
  <h2>Add to Vendor list</h2>
  {% if r.status == 'promoted' and r.vendor_id %}
  <p>Already on the Vendor list as
    <a href="{{ url_for('.vendor_page', vendor_id=r.vendor_id) }}">{{ r.linked_vendor_name or ('vendor #' ~ r.vendor_id) }}</a>
    {% if r.promoted_at %} · promoted {{ when(r.promoted_at) }}{% endif %}.</p>
  {% else %}
  <p class=small>Uses the name and phone above. If that phone or name is already a vendor, it links there and fills any blank fields — no duplicate.</p>
  <form method=post action="{{ url_for('.reply_promote', reply_id=r.reply_id) }}">
    <div class=btns><button class="btn primary" type=submit>Add to Vendor list</button></div>
  </form>
  {% endif %}
</div>

<div class=card>
  <h2>As received</h2>
  <pre>{{ r.raw_text }}</pre>
  {% if r.parsed_json %}
  <details style="margin-top:10px"><summary>Parsed JSON</summary>
    <pre>{{ r.parsed_json }}</pre></details>
  {% endif %}
</div>

<div class=card>
  <h2>Paste another reply</h2>
  <form method=post action="{{ url_for('.reply_paste') }}">
    <input type=hidden name=marketplace value="{{ r.marketplace or 'indiamart' }}">
    <input type=hidden name=channel value="{{ r.channel or 'indiamart' }}">
    {% if r.order_id %}<input type=hidden name=order_id value="{{ r.order_id }}">{% endif %}
    <label class=req>Reply text</label>
    <textarea name=text style="min-height:100px" placeholder="Paste another IndiaMart or WhatsApp reply" required></textarea>
    <div class=btns><button class="btn primary" type=submit>Save reply</button></div>
  </form>
</div>
"""


ORDERED = """
{% if c.vendor_msg %}<div class="banner ok">{{ c.vendor_msg }}</div>{% endif %}
<h1>Ordered from {{ c.vendor_name }}</h1>
<p class=sub>Order <a href="{{ url_for('.view', order_id=c.order_id) }}">#{{ c.order_id }}</a> · {{ c.order.item_name }} {{ c.order.strength_size }} · {{ c.order.quantity }}
  · vendor <a href="{{ url_for('.vendor_page', vendor_id=c.vendor_id) }}">{{ c.vendor_name }}</a> {{ '(new on the Vendor list)' if c.vendor_created else '(already on the Vendor list)' }}
  · marked ordered · stopped watching for replies.</p>
<div class=card>
  {% if c.url %}
  <p><a class="btn primary" href="{{ c.url }}" rel=noopener>Open {{ 'WhatsApp' if c.kind == 'whatsapp' else 'Gmail' }} to {{ c.to }}</a></p>
  <p class=small>The message starts below; finish it there and send it yourself. Nothing has been sent.</p>
  {% else %}
  <p>No WhatsApp, phone or email for this vendor yet. Copy the message and contact them yourself.</p>
  {% endif %}
  <pre>{{ c.text }}</pre>
</div>
"""

@purchasing_bp.get("/replies")
def reply_list():
    import reply_capture
    status = request.args.get("status") if request.args.get("status") in ps.REPLY_STATUSES else None
    order_id = ps.to_int(request.args.get("order"))
    entry_source = request.args.get("source") if request.args.get("source") in ("internet", "other") else None
    with connect() as conn, conn.cursor() as cur:
        body = render(REPLIES, rows=ps.list_marketplace_replies(cur, status=status, order_id=order_id,
                                                               entry_source=entry_source),
                      status=status, order_id=order_id, entry_source=entry_source,
                      orders=ps.list_order_choices(cur),
                      nl_vendors=ps.list_vendor_picker(cur),
                      watching=reply_capture.watches(cur),
                      cap=reply_capture.status(), forwards=reply_capture.recent_forwards())
    return page(body, tab="replies", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


@purchasing_bp.post("/replies/check")
def reply_check():
    import reply_capture
    got = reply_capture.poll_once(force=True)
    st = reply_capture.status()
    errs = "; ".join(f"{k.split('_')[0].title()}: {v}" for k, v in st.items() if k.endswith("_error") and v)
    msg = f"Checked: {got['gmail']} from Gmail, {got['slack']} from Slack." + (f" {errs}" if errs else "")
    return _go(msg, "err" if errs else "ok", url_for(".reply_list"))


@purchasing_bp.post("/replies/watch")
def watch_start():
    import reply_capture
    order_id = ps.to_int(request.form.get("order_id"))
    with tx() as cur:
        if not order_id or not get_order(cur, order_id):
            return _go("No such order.", "err", url_for(".reply_list"))
        reply_capture.start_watch(cur, order_id)
    return _go(f"Watching for replies to order #{order_id}.", "ok", url_for(".reply_list"))


@purchasing_bp.post("/replies/watch/<int:order_id>/stop")
def watch_stop(order_id):
    import reply_capture
    with tx() as cur:
        reply_capture.stop_watch(cur, order_id, "stopped by hand")
    return _go(f"Stopped watching order #{order_id}.", "ok", url_for(".reply_list"))


def _inbound_ok():
    """The phone forwarder: the box itself, or Albert's token (header X-Albert-Token, ?token= or token field)."""
    if request.remote_addr in ("127.0.0.1", "::1"):
        return True
    tok = os.environ.get("ALBERT_TOKEN", "")
    if not tok:
        return False
    data = request.get_json(silent=True) or {}
    given = request.headers.get("X-Albert-Token") or request.args.get("token") or request.form.get("token") \
        or data.get("token")
    return given == tok


@purchasing_bp.post("/replies/inbound")
def reply_inbound():
    """WhatsApp / SMS / call notifications forwarded from the user's phone (JSON or form:
    app, sender, text; optional channel, phone). Files a vendor reply while an order is watched."""
    import reply_capture
    if not _inbound_ok():
        return {"ok": False, "error": "token required"}, 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form.to_dict() or reply_capture.tolerant_json(request.get_data(as_text=True))
    try:
        with tx() as cur:
            rid, why = reply_capture.ingest_forwarded(cur, data)
    except Exception as e:                                        # noqa: BLE001 -- tell the phone, keep a trace
        reply_capture.note_forward(data, f"error: {type(e).__name__}")
        return {"ok": False, "error": type(e).__name__}, 500
    reply_capture.note_forward(data, why if rid is None else f"{why} (reply #{rid})")
    return {"ok": True, "reply_id": rid, "result": why}


def _strictly_local():
    """The box itself, not a request relayed by `tailscale serve` (which also arrives from 127.0.0.1)."""
    return request.remote_addr in ("127.0.0.1", "::1") and not request.headers.get("X-Forwarded-For") \
        and not any(h.lower().startswith("tailscale-") for h in request.headers.keys())


@purchasing_bp.get("/indiamart/otp")
def indiamart_otp():
    """The freshest IndiaMART login code, for whatever does the login.
    ?since=<unix seconds or ISO time>  only a code received at/after then (default: last 10 minutes)
    ?wait=<seconds, max 120>           hold the request until one arrives
    Needs Albert's token (X-Albert-Token or ?token=) unless called on the box itself."""
    import datetime as _dt
    import reply_capture
    tok = os.environ.get("ALBERT_TOKEN", "")
    given = request.headers.get("X-Albert-Token") or request.args.get("token")
    if not _strictly_local() and not (tok and given == tok):
        return {"ok": False, "error": "token required"}, 401
    since = None
    raw = (request.args.get("since") or "").strip()
    if raw:
        try:
            since = _dt.datetime.fromtimestamp(float(raw), _dt.timezone.utc)
        except ValueError:
            try:
                since = _dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if since.tzinfo is None:
                    since = since.astimezone()
            except ValueError:
                return {"ok": False, "error": "since: unix seconds or ISO time"}, 400
    try:
        wait = float(request.args.get("wait") or 0)
    except ValueError:
        wait = 0
    r = reply_capture.wait_for_otp(since, wait)
    if not r:
        return {"ok": False, "error": "no code yet"}, 404
    return {"ok": True, "code": r["code"], "source": r["source"], "received_at": r["received_at"].isoformat(),
            "age_s": int((reply_capture._now() - r["received_at"]).total_seconds())}


@purchasing_bp.post("/replies/<int:reply_id>/order")
def reply_order(reply_id):
    """Make Vendor/Place Order (2026-12-08). The button submits the Vendor particulars form, so the
    reply is first saved with whatever is in those fields. Then the vendor is created, or updated
    where fields changed. With an Order # on the reply the existing place-order steps run (vendor
    selected, order marked ordered, watch stopped, WhatsApp/Gmail page in a new tab); without one
    only the vendor is saved and the reply page shows the result. Nothing is sent."""
    import reply_capture
    try:
        with tx() as cur:
            if not ps.get_marketplace_reply(cur, reply_id):
                return _go("That reply is gone.", "err", url_for(".reply_list"))
            if "vendor_name" in request.form:          # came from the Vendor particulars form
                ps.update_marketplace_reply(cur, reply_id, ps.clean_marketplace_reply(request.form),
                                            confirm=bool(request.form.get("confirm")))
            r = ps.get_marketplace_reply(cur, reply_id)
            if r.get("order_id"):
                c = reply_capture.choose_vendor(cur, reply_id)
                saved = None
            else:
                c = None
                saved = ps.save_vendor_from_reply(cur, reply_id)
    except ValueError as e:
        return _go(str(e), "err", url_for(".reply_page", reply_id=reply_id))
    if c is not None:
        return page(render(ORDERED, c=c), tab="replies")
    return _go(ps.vendor_save_message(saved), "ok", url_for(".reply_page", reply_id=reply_id))


@purchasing_bp.post("/replies/not-listed")
def reply_not_listed():
    """Not Listed box: file an Internet/Other quote against a vendor already on the Vendor list.
    The Vendor list is not created or updated here — use New vendor on the Vendors page."""
    f = request.form
    order_id = ps.to_int(f.get("order_id"))
    vendor_id = ps.to_int(f.get("vendor_id"))
    raw_name = (f.get("vendor_name") or "").strip()
    source = (f.get("entry_source") or "").strip().lower()
    if source not in ("internet", "other"):
        return _go("Pick Internet or Other as the source.", "err", url_for(".reply_list"))
    detail = (f.get("entry_source_detail") or "").strip() or None
    if source != "other":
        detail = None
    phone = (f.get("phone") or "").strip() or None
    whatsapp = (f.get("whatsapp") or "").strip() or None
    if not phone and whatsapp:
        phone = whatsapp
    email = (f.get("email") or "").strip() or None
    price = (f.get("price_text") or "").strip() or None
    contact = (f.get("contact_person") or "").strip() or None
    message = (f.get("message") or "").strip()
    not_on_list = ("That vendor isn't on the Vendor list. Add them with New vendor on the "
                   "Vendors page, then come back.")
    try:
        with tx() as cur:
            if not order_id or not get_order(cur, order_id):
                return _go("Pick an order number from the list.", "err", url_for(".reply_list"))
            vendor = ps.get_vendor(cur, vendor_id) if vendor_id else None
            if not vendor and raw_name:
                vendor = ps.find_vendor(cur, name=raw_name)
            if not vendor:
                return _go(not_on_list, "err", url_for(".reply_list"))
            name = (vendor.get("name") or "").strip()
            lines = [f"Not listed vendor ({source})", f"Order #{order_id}",
                     f"Vendor: {name}", f"WhatsApp: {whatsapp}" if whatsapp else None,
                     f"Phone: {phone}" if phone else None, f"Email: {email}" if email else None,
                     f"Price: {price}" if price else None, f"Contact: {contact}" if contact else None,
                     f"Source detail: {detail}" if detail else None, message or None]
            raw_text = "\n".join(x for x in lines if x)
            vals = {
                "order_id": order_id, "vendor_name": name, "phone": phone, "whatsapp": whatsapp,
                "email": email, "price_text": price, "contact_person": contact,
                "channel": "other", "marketplace": "indiamart",
                "entry_source": source, "entry_source_detail": detail,
                "notes": message or None, "subject": f"Not listed ({source})",
            }
            rid = ps.add_marketplace_reply(cur, raw_text, vals, parsed={"entry_source": source,
                                                                       "vendor_id": vendor["vendor_id"]},
                                           needs_review=False)
            cur.execute("UPDATE marketplace_replies SET vendor_id = %s WHERE reply_id = %s",
                        (vendor["vendor_id"], rid))
    except ValueError as e:
        return _go(str(e), "err", url_for(".reply_list"))
    return _go(f"Saved not-listed reply #{rid} for order #{order_id} ({name}).",
               "ok", url_for(".reply_list", order=order_id))


@purchasing_bp.post("/replies/paste")
def reply_paste():
    import purchasing_ingest as ingest
    f = request.form
    text = f.get("text") or ""
    order_id = ps.to_int(f.get("order_id"))
    marketplace = (f.get("marketplace") or "indiamart").strip() or "indiamart"
    channel = (f.get("channel") or "indiamart").strip() or "indiamart"
    subject = (f.get("subject") or "").strip() or None
    with tx() as cur:
        msg, reply_id = ingest.ingest_marketplace_reply(
            cur, text, order_id=order_id, marketplace=marketplace, channel=channel, subject=subject)
    if not reply_id:
        return _go(msg, "err", url_for(".reply_list"))
    kind = "err" if "couldn't be read" in msg.lower() else "ok"
    return redirect(url_for(".reply_page", reply_id=reply_id, msg=msg, kind=kind))


@purchasing_bp.get("/replies/<int:reply_id>")
def reply_page(reply_id):
    with connect() as conn, conn.cursor() as cur:
        r = ps.get_marketplace_reply(cur, reply_id)
        if not r:
            return redirect(url_for(".reply_list", msg="No such reply.", kind="err"))
        # parsed_json may be a dict from psycopg; show it as text in the template
        if r.get("parsed_json") is not None and not isinstance(r["parsed_json"], str):
            import json
            r = dict(r)
            r["parsed_json"] = json.dumps(r["parsed_json"], indent=2, default=str)
        import reply_capture
        kind, to = reply_capture.contact_for(r)
        cur.execute("SELECT * FROM purchase_orders WHERE order_id = %s", (r.get("order_id"),))
        o = cur.fetchone()
        body = render(REPLY, r=r, contact_kind=kind, contact_to=to,
                      order_text=reply_capture.order_line(o).strip() if o else "")
    return page(body, tab="replies", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


@purchasing_bp.post("/replies/<int:reply_id>/save")
def reply_save(reply_id):
    vals = ps.clean_marketplace_reply(request.form)
    confirm = bool(request.form.get("confirm"))
    with tx() as cur:
        if not ps.get_marketplace_reply(cur, reply_id):
            return _go("That reply is gone.", "err", url_for(".reply_list"))
        ps.update_marketplace_reply(cur, reply_id, vals, confirm=confirm)
    return _go("Reply saved.", "ok", url_for(".reply_page", reply_id=reply_id))


@purchasing_bp.post("/replies/<int:reply_id>/promote")
def reply_promote(reply_id):
    try:
        with tx() as cur:
            vid, created = ps.promote_marketplace_reply_to_vendor(cur, reply_id)
    except ValueError as e:
        return _go(str(e), "err", url_for(".reply_page", reply_id=reply_id))
    what = "Added to Vendor list" if created else "Linked to existing vendor"
    # Flash with a plain path; the banner is text-only, so put the vendor id in the message.
    return redirect(url_for(".reply_page", reply_id=reply_id,
                            msg=f"{what} (vendor #{vid}). Open Vendors to see them.", kind="ok"))


@purchasing_bp.post("/replies/<int:reply_id>/dismiss")
def reply_dismiss(reply_id):
    with tx() as cur:
        got = ps.dismiss_marketplace_reply(cur, reply_id)
    if not got:
        return _go("That reply is gone or already promoted.", "err",
                   url_for(".reply_page", reply_id=reply_id))
    return _go("Reply dismissed.", "ok", url_for(".reply_page", reply_id=reply_id))


@purchasing_bp.post("/replies/<int:reply_id>/delete")
def reply_delete(reply_id):
    """Remove one reply from the Replies screen. The purchase order is not changed.
    Message ids are kept so the next poll will not file the same reply again."""
    with tx() as cur:
        got = ps.delete_marketplace_reply(cur, reply_id)
    if not got:
        return _go("That reply isn't there.", "err",
                   url_for(".reply_list"))
    return _go("Reply deleted.", "ok", url_for(".reply_list"))


# ------------------------------------------------------------------ routes: vendors
@purchasing_bp.get("/vendors")
def vendor_list():
    vtype = request.args.get("type") if request.args.get("type") in ps.VENDOR_TYPES else None
    with connect() as conn, conn.cursor() as cur:
        body = render(VENDORS, rows=ps.vendor_rows(cur, vtype), vtype=vtype,
                      vendor_categories=vendor_category_types(cur))
    return page(body, tab="vendors", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


@purchasing_bp.post("/vendors/new")
def vendor_new():
    vals = ps.clean_vendor(request.form)
    vals["source"] = vals.get("source") or "manual"
    try:
        with tx() as cur:
            vid = ps.save_vendor(cur, vals)
    except ValueError as e:
        return _go(str(e), "err", url_for(".vendor_list"))
    return redirect(url_for(".vendor_page", vendor_id=vid, msg="Vendor added."))


@purchasing_bp.get("/vendors/<int:vendor_id>")
def vendor_page(vendor_id):
    with connect() as conn, conn.cursor() as cur:
        v = ps.get_vendor(cur, vendor_id)
        if not v:
            return redirect(url_for(".vendor_list", msg="No such vendor.", kind="err"))
        body = render(VENDOR, v=v, cts=ps.contacts(cur, vendor_id), pms=ps.payment_methods(cur, vendor_id),
                      qs=ps.vendor_quotes(cur, vendor_id), ords=ps.vendor_orders(cur, vendor_id),
                      vendor_categories=vendor_category_types(cur))
    return page(body, tab="vendors", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


@purchasing_bp.post("/vendors/<int:vendor_id>/save")
def vendor_save(vendor_id):
    vals = ps.clean_vendor(request.form)
    if "name" in request.form and not vals.get("name"):
        return _go("A vendor needs a name.", "err", url_for(".vendor_page", vendor_id=vendor_id))
    if request.form.get("has_active"):
        vals["active"] = bool(request.form.get("active"))
    with tx() as cur:
        if not ps.get_vendor(cur, vendor_id):
            return _go("That vendor is gone.", "err")
        ps.save_vendor(cur, vals, vendor_id)
    return _go("Vendor saved.", "ok", url_for(".vendor_page", vendor_id=vendor_id))


@purchasing_bp.post("/vendors/<int:vendor_id>/contacts")
def contact_add(vendor_id):
    f = request.form
    channel = f.get("channel") if f.get("channel") in ps.CHANNELS else "whatsapp"
    try:
        with tx() as cur:
            ps.add_contact(cur, vendor_id, channel, f.get("value"), bool(f.get("is_primary")))
    except ValueError as e:
        return _go(str(e), "err", url_for(".vendor_page", vendor_id=vendor_id))
    return _go("Contact added.", "ok", url_for(".vendor_page", vendor_id=vendor_id))


@purchasing_bp.post("/contacts/<int:contact_id>/delete")
def contact_delete(contact_id):
    with tx() as cur:
        vid = ps.delete_contact(cur, contact_id)
    if not vid:
        return _go("That contact is gone.", "err")
    return _go("Contact removed.", "ok", url_for(".vendor_page", vendor_id=vid))


# ------------------------------------------------------------------ routes: reports
@purchasing_bp.get("/reports")
def reports():
    item = (request.args.get("item") or "").strip() or None
    vtype = request.args.get("type") if request.args.get("type") in ps.VENDOR_TYPES else None
    with connect() as conn, conn.cursor() as cur:
        body = render(REPORTS, open=ps.open_orders(cur), probs=ps.problems(cur), spend=ps.spend_by_vendor(cur),
                      items=ps.quoted_items(cur), item=item, history=ps.price_history(cur, item) if item else [],
                      vrows=ps.vendor_rows(cur, vtype), vtype=vtype)
    return page(body, tab="reports", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


# ------------------------------------------------------------------ routes: order types
@purchasing_bp.get("/types")
def type_list():
    with connect() as conn, conn.cursor() as cur:
        body = render_template_string(TYPES, types=types(cur, active_only=False))
    return page(body, tab="types", msg=request.args.get("msg"), msg_kind=request.args.get("kind", "ok"))


@purchasing_bp.post("/types/add")
def type_add():
    name = (request.form.get("name") or "").strip()
    if not name:
        return redirect(url_for(".type_list", msg="Type a name.", kind="err"))
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO purchase_type (name, sort_order) "
                        "VALUES (%s, coalesce((SELECT max(sort_order) FROM purchase_type), 0) + 10)", (name,))
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return redirect(url_for(".type_list", msg=f"{name} is already a type.", kind="err"))
    return redirect(url_for(".type_list", msg=f"Added {name}.", kind="ok"))


@purchasing_bp.post("/types/<int:type_id>/save")
def type_save(type_id):
    name = (request.form.get("name") or "").strip()
    try:
        sort_order = int(request.form.get("sort_order") or 0)
    except ValueError:
        sort_order = 0
    if not name:
        return redirect(url_for(".type_list", msg="A type needs a name.", kind="err"))
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE purchase_type SET name=%s, sort_order=%s, active=%s WHERE type_id=%s",
                        (name, sort_order, bool(request.form.get("active")), type_id))
            conn.commit()
    except psycopg.errors.UniqueViolation:
        return redirect(url_for(".type_list", msg=f"{name} is already a type.", kind="err"))
    return redirect(url_for(".type_list", msg=f"Saved {name}.", kind="ok"))


@purchasing_bp.post("/exit")
def leave():
    """Return to the caller, Purchasing, or Hippocampus. Never stops the server."""
    return exit_nav.leave_redirect("home", module="purchasing")
