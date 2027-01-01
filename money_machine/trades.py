"""Realized trades: Robinhood's "Realized profit & loss" list into mm.realized_trades.

The Money Machine has no live broker connection. A saved copy of the list
(the same rows the app's P&L hub shows: timestamp, symbol, side, quantity,
price, realized_gain) is imported by hand:

    python -m money_machine.trades import FILE.json      (FILE "-" reads stdin)
    python -m money_machine.trades inbox                 (every *.json in INBOX)
    python -m money_machine.trades new-total             (New cohort count and P&L sum)

inbox prints one stable SUMMARY line after the per-file results, so a routine
can read the New total without a second ad-hoc query:

    SUMMARY fetched=29 new=5 dup=24 new_status_count=N new_status_total=1234.56

fetched/new/dup are this run (rows in the files, rows added, rows already
present). new_status_count / new_status_total are the count and sum of
realized_gain for every trade currently in the New cohort (cohort = 'new',
i.e. at or after NEW_EXPERIMENT_START). There is no status column. new-total
prints only those two New fields, same key names and 2-decimal total.

The daily import (This computer has no Robinhood login of its own): a routine reads
the history through the Robinhood connector (read-only, span=week), saves the
result unedited as INBOX/pnl-YYYYMMDD.json and runs `inbox`. Each file is
imported and moved to INBOX/done/; a file that fails goes to INBOX/failed/.
INBOX is ~/.local/state/hippocampus/rh_pnl_inbox (MM_TRADES_INBOX overrides).

FILE is either
  * the Robinhood connector's get_pnl_trade_history result as it comes back:
    {"data": {"account_number": "...", "span": "week", "trades": [...]}, ...}
    (only the last 4 digits of the account number are kept), or
  * {"account_last4": "1234", "source": "...", "trades": [...]}.
A trade may carry "order_type" (market/limit), read off the app; the P&L list
itself does not have it. Re-importing is safe: a trade already recorded (same
account, time, symbol, action and quantity) is skipped, so the daily routine
can send an overlapping window (span=week) every day.

Old / New (2026-11-26): a trade before config.NEW_EXPERIMENT_START is "old"
(before the user's new trading experiment), anything at or after it is "new".

Shapes in the broker's list:
    sell, quantity  11, price  151.33  -> a long position sold
    buy,  quantity  -2, price -239.845 -> a short bought back ("buy to close")
"""
import datetime as dt
import json
import sys
from decimal import Decimal, ROUND_HALF_UP

from zoneinfo import ZoneInfo

from money_machine.config import NEW_EXPERIMENT_START

MANILA = ZoneInfo("Asia/Manila")
MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December")


def month_of(traded_at, tz=MANILA):
    """(year, month, 'November 2026') of a trade's close time in Manila."""
    when = traded_at if isinstance(traded_at, dt.datetime) else \
        dt.datetime.fromisoformat(str(traded_at).replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError(f"trade time without a zone: {traded_at!r}")
    local = when.astimezone(tz)
    return local.year, local.month, f"{MONTH_NAMES[local.month - 1]} {local.year}"

_START = dt.datetime.fromisoformat(NEW_EXPERIMENT_START)


def cohort_of(traded_at):
    """'old' before the new experiment started, else 'new'."""
    when = traded_at if isinstance(traded_at, dt.datetime) else \
        dt.datetime.fromisoformat(str(traded_at).replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError(f"trade time without a zone: {traded_at!r}")
    return "old" if when < _START else "new"

ORDER_TYPES = {"market", "limit", "stop", "stop_limit", "trailing_stop"}


def _dec(value):
    return None if value in (None, "") else Decimal(str(value))


def cost_basis(action, quantity, price, gain, gain_pct=None):
    """What went into the trade, the same figure the app's % uses.

    A long sold: proceeds minus the gain. A short bought back: the cover
    cost plus the gain (what the short was sold for). If price is missing,
    invert the stored % (gain / (gain_pct / 100)). Never guessed."""
    qty, px, g = _dec(quantity), _dec(price), _dec(gain)
    if qty is not None and px is not None and g is not None and action in ("sell", "buy_to_close"):
        value = qty * px
        basis = (value - g) if action == "sell" else (value + g)
        if basis:
            return basis
    pct = _dec(gain_pct)
    if g is not None and pct not in (None, 0):
        return g / (pct / Decimal(100))
    return None


def normalize(t, account_last4, source):
    """One broker P&L row -> a mm.realized_trades row (dict). Raises ValueError
    on a row that is not a closing trade."""
    side = (t.get("side") or "").strip().lower()
    qty, price, gain = _dec(t.get("quantity")), _dec(t.get("price")), _dec(t.get("realized_gain"))
    if qty is None or gain is None or not t.get("timestamp") or not t.get("symbol"):
        raise ValueError(f"incomplete trade: {t!r}")
    if side == "sell" and qty > 0:
        action = "sell"
    elif side == "buy" and qty < 0:
        action = "buy_to_close"
    else:
        raise ValueError(f"not a closing trade (side={side!r}, quantity={qty}): {t!r}")
    qty = abs(qty)
    price = abs(price) if price is not None else None
    pct = None
    basis = cost_basis(action, qty, price, gain)
    if basis:
        pct = (gain / basis * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    order_type = (t.get("order_type") or "").strip().lower() or None
    if order_type is not None and order_type not in ORDER_TYPES:
        raise ValueError(f"unknown order type {order_type!r}")
    return {"broker": "robinhood", "account_last4": str(account_last4)[-4:], "traded_at": t["timestamp"],
            "symbol": t["symbol"].strip().upper(), "action": action, "quantity": qty, "price": price,
            "realized_gain": gain, "gain_pct": pct, "order_type": order_type, "source": source,
            "cohort": cohort_of(t["timestamp"]),
            **dict(zip(("trade_year", "trade_month", "month_label"), month_of(t["timestamp"])))}


COLS = ("broker", "account_last4", "traded_at", "symbol", "action", "quantity", "price",
        "realized_gain", "gain_pct", "order_type", "source", "cohort",
        "trade_year", "trade_month", "month_label")


def import_trades(conn, trades, account_last4, source):
    """Insert the closing trades not already recorded. Returns (added, skipped)
    as lists of row dicts. The caller commits."""
    added, skipped = [], []
    with conn.cursor() as cur:
        for t in trades:
            row = normalize(t, account_last4, source)
            cur.execute(
                f"""INSERT INTO mm.realized_trades ({", ".join(COLS)})
                    VALUES ({", ".join(["%s"] * len(COLS))})
                    ON CONFLICT (broker, account_last4, traded_at, symbol, action, quantity) DO NOTHING
                    RETURNING id""",
                [row[c] for c in COLS])
            (added if cur.fetchone() else skipped).append(row)
    close_finished_months(conn)
    return added, skipped


def close_finished_months(conn, now=None):
    """Save every finished month of New trades in mm.monthly_summary (the
    month before the current Manila month and earlier). Idempotent: a month
    already saved is left alone unless a late trade changed its figures, in
    which case the figures are refreshed (closed_at stays). Returns the
    number of rows written. The caller commits."""
    when = now or dt.datetime.now(dt.timezone.utc)
    year, month, _ = month_of(when)
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO mm.monthly_summary
                      (year, month, label, win_count, win_amount, loss_count, loss_amount, total, trade_count)
               SELECT trade_year, trade_month, max(month_label),
                      count(*) FILTER (WHERE realized_gain > 0),
                      coalesce(sum(realized_gain) FILTER (WHERE realized_gain > 0), 0),
                      count(*) FILTER (WHERE realized_gain < 0),
                      coalesce(sum(realized_gain) FILTER (WHERE realized_gain < 0), 0),
                      sum(realized_gain), count(*)
                 FROM mm.realized_trades
                WHERE cohort = 'new' AND (trade_year, trade_month) < (%s, %s)
                GROUP BY trade_year, trade_month
               ON CONFLICT (year, month) DO UPDATE
                  SET win_count = EXCLUDED.win_count, win_amount = EXCLUDED.win_amount,
                      loss_count = EXCLUDED.loss_count, loss_amount = EXCLUDED.loss_amount,
                      total = EXCLUDED.total, trade_count = EXCLUDED.trade_count
                WHERE (mm.monthly_summary.win_count, mm.monthly_summary.win_amount,
                       mm.monthly_summary.loss_count, mm.monthly_summary.loss_amount,
                       mm.monthly_summary.total, mm.monthly_summary.trade_count)
                      IS DISTINCT FROM
                      (EXCLUDED.win_count, EXCLUDED.win_amount, EXCLUDED.loss_count,
                       EXCLUDED.loss_amount, EXCLUDED.total, EXCLUDED.trade_count)""",
            (year, month))
        return cur.rowcount


def parse(data):
    """(trades, account_last4, source) from either accepted file shape."""
    if isinstance(data, dict) and isinstance(data.get("data"), dict) and "trades" in data["data"]:
        d = data["data"]                                   # the connector's result, unedited
        acct = str(d.get("account_number") or "")
        if not acct:
            raise ValueError("the connector result has no account_number")
        return d["trades"], acct[-4:], f"robinhood get_pnl_trade_history (span={d.get('span') or '?'})"
    if isinstance(data, dict) and "trades" in data and data.get("account_last4"):
        return data["trades"], str(data["account_last4"])[-4:], data.get("source") or "robinhood realized P&L"
    raise ValueError("expected the connector's get_pnl_trade_history result or "
                     "{account_last4, source, trades}")


def load(path):
    if path == "-":
        return parse(json.load(sys.stdin))
    with open(path) as f:
        return parse(json.load(f))


def inbox_dir():
    import os
    return os.path.expanduser(os.environ.get("MM_TRADES_INBOX") or "~/.local/state/hippocampus/rh_pnl_inbox")


def new_totals(conn):
    """Count and realized P&L sum of every trade in the New cohort.

    'New' is mm.realized_trades.cohort = 'new' (at or after NEW_EXPERIMENT_START),
    not a status column. The total is sum(realized_gain), quantized to 2 decimal
    places the same way the /money screen shows it. Named columns are used so a
    dict_row cursor cannot raise KeyError: 0.
    """
    with conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) AS n,
                      coalesce(sum(realized_gain), 0) AS total
                 FROM mm.realized_trades
                WHERE cohort = 'new'""")
        row = cur.fetchone() or {"n": 0, "total": 0}
        n = int(row["n"])
        total = Decimal(row["total"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return n, total


def format_summary(fetched, added, skipped, new_count, new_total):
    """The stable inbox SUMMARY line. Totals are always two decimal places."""
    return (f"SUMMARY fetched={int(fetched)} new={int(added)} dup={int(skipped)} "
            f"new_status_count={int(new_count)} new_status_total={new_total:.2f}")


def format_new_total(new_count, new_total):
    """The stable new-total SUMMARY line (same New keys as inbox)."""
    return f"SUMMARY new_status_count={int(new_count)} new_status_total={new_total:.2f}"


def inbox_counts(results):
    """(fetched, added, skipped) from run_inbox's per-file tuples."""
    added = sum(len(a) for _, a, _, _ in results)
    skipped = sum(len(sk) for _, _, sk, _ in results)
    return added + skipped, added, skipped


def run_inbox(conn, folder=None):
    """Import every *.json in the inbox, oldest name first; move each to done/
    (or failed/). Returns [(file name, added, skipped, error)]."""
    import os
    import shutil
    folder = folder or inbox_dir()
    os.makedirs(os.path.join(folder, "done"), mode=0o700, exist_ok=True)
    os.makedirs(os.path.join(folder, "failed"), mode=0o700, exist_ok=True)
    out = []
    for name in sorted(n for n in os.listdir(folder) if n.endswith(".json")):
        path = os.path.join(folder, name)
        try:
            tr, last4, source = load(path)
            added, skipped = import_trades(conn, tr, last4, source)
            conn.commit()
            out.append((name, added, skipped, None))
            dest = "done"
        except Exception as e:                       # noqa: BLE001 -- keep the file, report it
            conn.rollback()
            out.append((name, [], [], str(e)))
            dest = "failed"
        shutil.move(path, os.path.join(folder, dest, name))
    return out


def _log_run(conn, rows_in, message, ok=True):
    try:
        conn.execute("""INSERT INTO mm.job_runs (job, finished_at, status, rows_in, message)
                        VALUES ('trades', now(), %s, %s, %s)""", ("ok" if ok else "error", rows_in, message))
        conn.commit()
    except Exception:                                # noqa: BLE001 -- the import itself already stands
        conn.rollback()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    from money_machine.db import connect
    if argv == ["new-total"]:
        with connect() as conn:
            n, total = new_totals(conn)
            print(format_new_total(n, total))
        return
    if argv == ["inbox"]:
        with connect() as conn:
            results = run_inbox(conn)
            n_add = sum(len(a) for _, a, _, _ in results)
            errors = [f"{n}: {e}" for n, _, _, e in results if e]
            for name, added, skipped, err in results:
                print(f"{name}: " + (f"FAILED {err}" if err else f"{len(added)} added, {len(skipped)} already there"))
            if not results:
                print("inbox empty")
            fetched, added, skipped = inbox_counts(results)
            n, total = new_totals(conn)
            print(format_summary(fetched, added, skipped, n, total))
            _log_run(conn, n_add, "; ".join(errors) or f"{len(results)} file(s)", ok=not errors)
        if errors:
            raise SystemExit(1)
        return
    if len(argv) != 2 or argv[0] != "import":
        raise SystemExit("usage: python -m money_machine.trades import FILE.json | inbox | new-total")
    trades, last4, source = load(argv[1])
    with connect() as conn:
        added, skipped = import_trades(conn, trades, last4, source)
        conn.commit()
    for label, rows in (("added", added), ("already there", skipped)):
        for r in rows:
            print(f"{label:13} {r['cohort']:3} {r['traded_at']}  {r['symbol']:5} {r['action']:12} {r['quantity']} "
                  f"@ {r['price']}  {r['realized_gain']:+} ({r['gain_pct']}%)")
    print(f"{len(added)} added, {len(skipped)} already there")


if __name__ == "__main__":
    main()
