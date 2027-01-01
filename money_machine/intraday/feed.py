"""Alpaca market data. The only file that knows the vendor.

Checked against Alpaca's docs on 2026-11-29:
  websocket  wss://stream.data.alpaca.markets/v2/iex
  auth       {"action":"auth","key","secret"} then {"action":"subscribe","bars":[...]}
  minute bar {"T":"b","S","o","h","l","c","v","t"}  (t is the bar start, RFC-3339)
  history    GET https://data.alpaca.markets/v2/stocks/bars
             ?symbols=&timeframe=1Min&start=&end=&feed=iex|sip&limit=10000
  asset      GET https://paper-api.alpaca.markets/v2/assets/{symbol}
Free Basic plan: IEX realtime, 30 symbols, SIP history once it is 15 minutes old.
"""
import datetime as dt
from zoneinfo import ZoneInfo

from money_machine import config
from money_machine.collectors.http import get_json

ET = ZoneInfo("America/New_York")
BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
ASSET_URL = "https://paper-api.alpaca.markets/v2/assets/{symbol}"
STREAM_URL = "wss://stream.data.alpaca.markets/v2/iex"
BACKOFF = (1, 2, 5, 10, 30)


class FeedError(RuntimeError):
    pass


def headers():
    if not config.ALPACA_KEY_ID or not config.ALPACA_SECRET_KEY:
        raise FeedError("ALPACA_KEY_ID and ALPACA_SECRET_KEY are not set")
    return {
        "APCA-API-KEY-ID": config.ALPACA_KEY_ID,
        "APCA-API-SECRET-KEY": config.ALPACA_SECRET_KEY,
    }


def _stamp(text):
    moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment


def parse_bar(symbol, raw):
    if not all(k in raw for k in ("t", "o", "h", "l", "c", "v")):
        return None
    return {
        "symbol": symbol,
        "ts": _stamp(raw["t"]),
        "open": raw["o"], "high": raw["h"], "low": raw["l"], "close": raw["c"],
        "volume": int(raw["v"]),
    }


def fetch_bars(symbols, start, end, feed="iex", getter=None):
    """1-minute bars for the symbols between start and end, inclusive. One feed."""
    symbols = [s.upper() for s in symbols if s]
    if not symbols:
        return []
    getter = getter or (lambda url, params: get_json(url, params, headers=headers()))
    out = []
    token = None
    while True:
        params = {
            "symbols": ",".join(symbols),
            "timeframe": "1Min",
            "start": start.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "end": end.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "feed": feed,
            "limit": 10000,
            "adjustment": "raw",
        }
        if token:
            params["page_token"] = token
        try:
            payload = getter(BARS_URL, params)
        except RuntimeError as err:
            raise FeedError(str(err)) from err
        for symbol, rows in (payload.get("bars") or {}).items():
            for raw in rows:
                bar = parse_bar(symbol.upper(), raw)
                if bar:
                    out.append(bar)
        token = payload.get("next_page_token")
        if not token:
            return out


def lookup_asset(symbol, getter=None):
    """An active US stock or ETF, or None. getter(url) -> dict, for tests."""
    symbol = (symbol or "").upper().strip()
    if not symbol:
        return None
    getter = getter or (lambda url: get_json(url, headers=headers()))
    try:
        payload = getter(ASSET_URL.format(symbol=symbol))
    except RuntimeError as err:
        if "HTTP 404" in str(err):
            return None
        raise FeedError(str(err)) from err
    if not payload or payload.get("class") != "us_equity" or payload.get("status") != "active":
        return None
    name = payload.get("name") or symbol
    kind = "etf" if ("ETF" in name.upper() or "ETN" in name.upper()) else "stock"
    return {"symbol": (payload.get("symbol") or symbol).upper(), "name": name, "kind": kind}


def parse_stream_message(payload):
    """Closed minute bars (T == 'b') from one websocket message. Updated bars are ignored."""
    if isinstance(payload, dict):
        payload = [payload]
    out = []
    for item in payload or []:
        if item.get("T") != "b":
            continue
        bar = parse_bar(item.get("S") or "", item)
        if bar:
            out.append(bar)
    return out


class MinuteStream:
    """One IEX websocket. subscribe() replaces the symbol list. recv() yields closed bars."""

    def __init__(self, connect=None):
        self._connect = connect
        self._ws = None
        self.symbols = []

    def subscribe(self, symbols):
        symbols = sorted({s.upper() for s in symbols})
        if symbols == self.symbols and self._ws is not None:
            return
        self.symbols = symbols
        self._ensure()
        self._ws.send(json_dumps({"action": "subscribe", "bars": symbols}))

    def recv(self, timeout):
        self._ensure()
        raw = self._ws.recv(timeout=timeout)
        import json
        return parse_stream_message(json.loads(raw))

    def close(self):
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _ensure(self):
        if self._ws is not None:
            return
        connect = self._connect or _connect
        self._ws = connect(STREAM_URL)
        import json
        hello = json.loads(self._ws.recv(timeout=10))
        if not any(item.get("msg") == "connected" for item in hello):
            raise FeedError(f"unexpected handshake {hello}")
        key = headers()
        self._ws.send(json_dumps({
            "action": "auth", "key": key["APCA-API-KEY-ID"], "secret": key["APCA-API-SECRET-KEY"],
        }))
        auth = json.loads(self._ws.recv(timeout=10))
        if not any(item.get("msg") == "authenticated" for item in auth):
            raise FeedError(f"Alpaca rejected the keys: {auth}")


def json_dumps(payload):
    import json
    return json.dumps(payload)


def _connect(url):
    from websockets.sync.client import connect
    return connect(url, open_timeout=10)
