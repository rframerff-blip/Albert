#!/usr/bin/env python3
"""portfolio_store.py -- Albert's own line to Robinhood.

    python portfolio_store.py login      # once, in a terminal: approve the device / enter the code
    python portfolio_store.py refresh    # pull holdings, write a snapshot
    python portfolio_store.py show       # print the latest snapshot as Albert would say it

Credentials live in ~/.config/hippocampus/secrets.env (sourced by starthippo):
    ROBINHOOD_USERNAME=you@example.com
    ROBINHOOD_PASSWORD=...
    ROBINHOOD_TOTP=BASE32SECRET      # optional: the authenticator-app secret, for unattended logins

How login works. robin_stocks stores a session in ~/.tokens/robinhood.pickle
after one successful login. Robinhood's first login on a new device wants an
approval in the phone app or a texted code -- that is interactive, so do it
once with `login` in a terminal. With ROBINHOOD_TOTP set, later logins need no
hands at all; without it the pickled session is reused until it expires
(about a day), then `login` is needed again.

Data model (migrate_add_portfolio.sql): every refresh writes one row to
portfolio_snapshots and one per holding to portfolio_positions. Questions
read the latest snapshot; Albert refreshes first when it is older than
MAX_AGE_MIN. Nothing here places orders; the client is used read-only.
"""
import datetime
import os
import sys
import albert_settings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DB = albert_settings.hippo_db()
MAX_AGE_MIN = int(os.environ.get("PORTFOLIO_MAX_AGE_MIN", "15"))
PICKLE_DIR = os.path.expanduser("~/.tokens")


class PortfolioError(Exception):
    pass


def _connect():
    import psycopg
    from psycopg.rows import dict_row
    return psycopg.connect(dbname=DB, row_factory=dict_row)


# ------------------------------------------------------------------ robinhood
def _creds():
    u = os.environ.get("ROBINHOOD_USERNAME", "").strip()
    p = os.environ.get("ROBINHOOD_PASSWORD", "").strip()
    if not u or not p:
        raise PortfolioError("ROBINHOOD_USERNAME / ROBINHOOD_PASSWORD are not set "
                             "(put them in ~/.config/hippocampus/secrets.env).")
    return u, p


def login(interactive=False):
    """Log in (or reuse the stored session). Non-interactive unless asked:
    when Robinhood wants a device approval or a code and we are inside the
    server, raise instead of blocking on input()."""
    import robin_stocks.robinhood as rh
    u, p = _creds()
    mfa = None
    secret = os.environ.get("ROBINHOOD_TOTP", "").strip()
    if secret:
        import pyotp
        mfa = pyotp.TOTP(secret).now()
    if not interactive:
        # robin_stocks calls input() for a challenge code. Inside Flask that
        # would hang a worker; make it fail loudly instead.
        import builtins
        real_input = builtins.input

        def no_input(prompt=""):
            raise PortfolioError("Robinhood wants a device approval or a code. "
                                 "On this computer run:  python portfolio_store.py login")
        builtins.input = no_input
        try:
            res = rh.login(u, p, mfa_code=mfa, store_session=True)
        finally:
            builtins.input = real_input
    else:
        res = rh.login(u, p, mfa_code=mfa, store_session=True)
    if not res or not res.get("access_token"):
        raise PortfolioError(f"Robinhood login failed: {res.get('detail') if isinstance(res, dict) else res}")
    return rh


def _num(x):
    try:
        return float(x) if x not in (None, "", "None") else None
    except (TypeError, ValueError):
        return None


def fetch():
    """Live holdings + account totals from Robinhood -> (snapshot dict, [positions])."""
    rh = login()
    holdings = rh.build_holdings() or {}
    port = rh.load_portfolio_profile() or {}
    acct = rh.load_account_profile() or {}
    equity = _num(port.get("extended_hours_equity")) or _num(port.get("equity"))
    prev = _num(port.get("adjusted_portfolio_equity_previous_close")) or _num(port.get("equity_previous_close"))
    market_value = _num(port.get("extended_hours_market_value")) or _num(port.get("market_value"))
    cash = _num(acct.get("portfolio_cash")) or _num(acct.get("cash"))
    day_change = (equity - prev) if equity is not None and prev else None
    day_pct = (day_change / prev * 100) if day_change is not None and prev else None
    positions = []
    for sym, h in holdings.items():
        qty, price, avg = _num(h.get("quantity")), _num(h.get("price")), _num(h.get("average_buy_price"))
        eq = _num(h.get("equity")) or ((qty or 0) * (price or 0))
        cost = (qty or 0) * (avg or 0)
        positions.append({
            "symbol": sym, "name": h.get("name"), "asset_type": h.get("type"),
            "quantity": qty, "avg_cost": avg, "price": price, "equity": eq,
            "day_change_pct": _num(h.get("percent_change")),
            "total_return": _num(h.get("equity_change")) if h.get("equity_change") not in (None, "") else (eq - cost if qty else None),
            "total_return_pct": ((eq - cost) / cost * 100) if cost else None,
            "weight_pct": _num(h.get("percentage")),
        })
    positions.sort(key=lambda p: -(p["equity"] or 0))
    snap = {"equity": equity, "market_value": market_value, "cash": cash,
            "day_change": day_change, "day_change_pct": day_pct, "positions": len(positions)}
    return snap, positions


# ------------------------------------------------------------------ database
def refresh(conn=None):
    """Fetch and write a snapshot. Returns (snapshot row, positions)."""
    snap, positions = fetch()
    own = conn is None
    conn = conn or _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO portfolio_snapshots (equity, market_value, cash, day_change, day_change_pct, positions)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING snapshot_id, as_of""",
                (snap["equity"], snap["market_value"], snap["cash"], snap["day_change"],
                 snap["day_change_pct"], snap["positions"]))
            row = cur.fetchone()
            sid, as_of = row["snapshot_id"], row["as_of"]
            for p in positions:
                cur.execute(
                    """INSERT INTO portfolio_positions
                         (snapshot_id, as_of, symbol, name, asset_type, quantity, avg_cost, price, equity,
                          day_change_pct, total_return, total_return_pct, weight_pct)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (sid, as_of, p["symbol"], p["name"], p["asset_type"], p["quantity"], p["avg_cost"],
                     p["price"], p["equity"], p["day_change_pct"], p["total_return"], p["total_return_pct"],
                     p["weight_pct"]))
        conn.commit()
        snap.update(snapshot_id=sid, as_of=as_of)
        return snap, positions
    finally:
        if own:
            conn.close()


def latest(conn=None):
    """(snapshot row or None, [position rows]) from the most recent refresh."""
    own = conn is None
    conn = conn or _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM portfolio_snapshots ORDER BY as_of DESC LIMIT 1")
            snap = cur.fetchone()
            if not snap:
                return None, []
            cur.execute("SELECT * FROM portfolio_positions WHERE snapshot_id = %s ORDER BY equity DESC NULLS LAST",
                        (snap["snapshot_id"],))
            return dict(snap), [dict(r) for r in cur.fetchall()]
    finally:
        if own:
            conn.close()


def age_minutes(snap):
    if not snap or not snap.get("as_of"):
        return None
    now = datetime.datetime.now(datetime.timezone.utc)
    return (now - snap["as_of"]).total_seconds() / 60


def current(conn=None, max_age_min=None):
    """Latest snapshot, refreshed first if missing or older than max_age_min.
    Falls back to the stale snapshot (flagged) when Robinhood is unreachable."""
    max_age_min = MAX_AGE_MIN if max_age_min is None else max_age_min
    snap, positions = latest(conn)
    age = age_minutes(snap)
    if snap is not None and age is not None and age <= max_age_min:
        return snap, positions, None
    try:
        snap, positions = refresh(conn)
        return snap, positions, None
    except Exception as e:                                        # noqa: BLE001
        if snap is None:
            raise PortfolioError(str(e)) from e
        return snap, positions, str(e)                            # stale but something


# ------------------------------------------------------------------ speech
def money(x, cents=False):
    if x is None:
        return "unknown"
    x = float(x)
    if cents:
        return f"{x:,.2f} dollars"                  # a share price: "121.50 dollars"
    return f"{round(x):,} dollars"                  # a total: whole dollars are enough for the ear


def _pct(x):
    return f"{abs(float(x)):.1f} percent" if x is not None else ""


def _updown(x):
    return "up" if x is not None and float(x) >= 0 else "down"


def summary_speech(snap, positions, stale_reason=None, limit=8):
    """Sentences for the whole portfolio."""
    if not snap:
        return ["I have no portfolio snapshot yet."]
    s = [f"Your portfolio is worth {money(snap.get('equity'))}"]
    if snap.get("day_change") is not None:
        s[0] += f", {_updown(snap['day_change'])} {money(abs(snap['day_change']))} today"
        if snap.get("day_change_pct") is not None:
            s[0] += f", {_pct(snap['day_change_pct'])}"
    s[0] += "."
    if snap.get("cash") is not None:
        s.append(f"Cash {money(snap['cash'])}.")
    n = len(positions)
    if n:
        s.append(f"{n} position{'' if n == 1 else 's'}, largest first.")
        for p in positions[:limit]:
            s.append(position_speech(p, brief=True))
        if n > limit:
            s.append(f"And {n - limit} more.")
    when = snap.get("as_of")
    if stale_reason:
        s.append(f"That is from {say_when(when)}; I couldn't reach Robinhood just now.")
    return s


def position_speech(p, brief=False):
    sym = p.get("symbol") or ""
    name = (p.get("name") or "").strip()
    who = sym if brief or not name else f"{name}, {sym},"
    parts = [f"{who} {money(p.get('equity'))}"]
    if p.get("day_change_pct") is not None:
        parts.append(f"{_updown(p['day_change_pct'])} {_pct(p['day_change_pct'])} today")
    if not brief:
        if p.get("quantity") is not None and p.get("price") is not None:
            q = float(p["quantity"])
            qs = f"{q:g}" if q != int(q) else f"{int(q)}"
            parts.append(f"{qs} share{'' if q == 1 else 's'} at {money(p['price'], cents=True)}")
        if p.get("total_return") is not None:
            parts.append(f"{_updown(p['total_return'])} {money(abs(p['total_return']))} overall")
            if p.get("total_return_pct") is not None:
                parts[-1] += f", {_pct(p['total_return_pct'])}"
    return ", ".join(parts) + "."


def say_when(ts):
    if not ts:
        return "an unknown time"
    local = ts.astimezone()
    label = f"{local.hour % 12 or 12}:{local:%M %p on %B} {local.day}"
    return label.replace("AM", "a.m.").replace("PM", "p.m.")


# ------------------------------------------------------------------ CLI
def main():
    import argparse
    ap = argparse.ArgumentParser(description="Albert's Robinhood connection")
    ap.add_argument("cmd", choices=["login", "refresh", "show"])
    a = ap.parse_args()
    if a.cmd == "login":
        rh = login(interactive=True)
        prof = rh.load_account_profile() or {}
        print("Logged in. Account:", prof.get("account_number", "?"), "-- session stored in", PICKLE_DIR)
        return 0
    if a.cmd == "refresh":
        snap, positions = refresh()
        print(f"snapshot {snap['snapshot_id']} at {snap['as_of']}: equity {snap['equity']}, {len(positions)} positions")
        for p in positions:
            print(f"  {p['symbol']:8} {p['quantity']!s:>10}  @ {p['price']!s:>10}  = {p['equity']!s:>12}")
        return 0
    snap, positions, stale = current()
    for s in summary_speech(snap, positions, stale):
        print(s)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PortfolioError as e:
        print("error:", e, file=sys.stderr)
        sys.exit(1)
