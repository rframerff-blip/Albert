"""Add and remove focus stocks. The only writes go through mm.focus_add and mm.focus_remove."""
import re

from blueprints.money.parser import Catalog

MAX_STREAM = 30
TICKER = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")


def catalog(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM mm.instruments")
        symbols = {row["symbol"]: row["name"] for row in cur.fetchall()}
        cur.execute("SELECT alias, symbol FROM mm.instrument_aliases")
        aliases = {row["alias"]: row["symbol"] for row in cur.fetchall()}
    return Catalog(symbols, aliases)


def benchmark_for(symbol, sector_etf):
    """The stock's sector ETF, or SPY. SPCX stays on SPY: UFO is too thin minute by minute."""
    if symbol in ("SPCX", "SPY") or not sector_etf:
        return "SPY"
    return sector_etf


def stream_symbols(rows, extra=None, bench=None):
    """Focus symbols, their benchmarks, and SPY. extra is a symbol being added."""
    symbols = {"SPY"}
    active = set()
    for row in rows:
        symbols.add(row["symbol"])
        symbols.add(row["bench"])
        active.add(row["symbol"])
    if extra and extra not in active:
        symbols.add(extra)
        symbols.add(bench or "SPY")
    return symbols


def add_text(conn, text, lookup):
    """Resolve a ticker or a company name and put it on the focus list."""
    found = catalog(conn)
    resolved = found.resolve(text)
    suggestions = found.suggestions(text)
    if resolved:
        return _add_known(conn, resolved[0], resolved[1])
    token = "".join((text or "").split()).upper()
    if TICKER.fullmatch(token):
        try:
            asset = lookup(token) if lookup else None
        except Exception as err:
            return {"ok": False, "error": str(err).split("\n", 1)[0], "suggestions": suggestions}
        if not asset:
            return {"ok": False, "error": "No US stock with that ticker.", "suggestions": suggestions}
        return _insert(conn, asset["symbol"], asset["name"], asset["kind"], "SPY")
    if suggestions:
        return {"ok": False, "error": "No match. Did you mean one of these?", "suggestions": suggestions}
    return {"ok": False, "error": "No US stock with that ticker.", "suggestions": []}


def _add_known(conn, symbol, name):
    with conn.cursor() as cur:
        cur.execute("SELECT sector_etf, kind FROM mm.instruments WHERE symbol = %s", (symbol,))
        row = cur.fetchone()
    bench = benchmark_for(symbol, row["sector_etf"] if row else None)
    kind = row["kind"] if row else "stock"
    return _insert(conn, symbol, name, kind, bench)


def _insert(conn, symbol, name, kind, bench):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT symbol, bench FROM mm.focus_stocks WHERE removed_at IS NULL""")
        rows = cur.fetchall()
    symbols = stream_symbols(rows, symbol, bench)
    if len(symbols) > MAX_STREAM:
        return {
            "ok": False,
            "error": (f"Adding {symbol} would put the live feed at {len(symbols)} symbols. "
                      "The free feed carries 30 (focus stocks, their benchmarks, and SPY)."),
            "suggestions": [],
        }
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT mm.focus_add(%s::text, %s::text, %s::text, %s::text)",
                (symbol, name, kind, bench))
    except Exception as err:
        message = str(err).split("\n", 1)[0]
        if "20 focus" in message:
            message = "The focus list holds 20 stocks. Remove one first."
        return {"ok": False, "error": message, "suggestions": []}
    return {"ok": True, "symbol": symbol, "name": name, "bench": bench}


def remove(conn, symbol):
    with conn.cursor() as cur:
        cur.execute("SELECT mm.focus_remove(%s::text)", ((symbol or "").upper(),))
    return {"ok": True, "symbol": (symbol or "").upper()}
