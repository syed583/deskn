"""ODIN adapter.

OdinServer.exe (C:\\ODINFEED, headless) hooks the running ODIN client and
publishes every tick of the symbols in its config.json watch map. Desk never
writes to the ODIN folder and never logs in to ODIN.

Format, confirmed from the server script packed inside OdinServer.exe:
  * TCP (config ports.tcp, 3006): newline-delimited JSON, one tick per line.
    No login and no subscribe message: a client connects and receives every
    watched symbol.
  * Tick: {"symbol", "source", "token", "close", "open", "high", "low",
    "ltp", "atp", "bid", "ask"}. "source" is the exchange: NSE-EQ, NSE-FO
    or MCX. A price is null when ODIN has not sent it. There is no timestamp,
    so Desk stamps the arrival time.
  * HTTP (3005, Basic auth with a user from config.json): GET /api/prices
    and others. Desk does not need it.
  * Webhooks: the server can also POST each tick to a URL. Desk accepts
    these on POST /api/odin/tick.

A symbol with a futures (or MCX) token is quoted from that segment only; its
NSE-EQ ticks are ignored so cash and futures prices never mix on one card.

Every tick becomes {source: "odin", symbol, exch, bid, ask, ltp, ts}.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Callable

_SYMBOL_KEYS = ("symbol", "sym", "tradingsymbol", "trading_symbol", "name", "scrip")
_TOKEN_KEYS = ("token", "tk", "instrument_token", "scrip_token", "scripcode")
_BID_KEYS = ("bid", "bp", "bp1", "best_bid", "bid_price", "buy_price", "bestbuyprice")
_ASK_KEYS = ("ask", "sp", "sp1", "best_ask", "ask_price", "sell_price", "offer", "bestsellprice")
_LTP_KEYS = ("ltp", "lp", "last", "last_price", "lasttradedprice")
_TS_KEYS = ("ts", "time", "timestamp", "ltt")


def _pick(raw: dict, keys) -> object:
    lower = {str(k).lower(): v for k, v in raw.items()}
    for k in keys:
        if k in lower and lower[k] not in (None, ""):
            return lower[k]
    return None


def _num(value) -> float | None:
    try:
        f = float(value)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def normalize_tick(raw: dict, token_to_symbol: dict[str, str] | None = None,
                   futures_symbols=None) -> dict | None:
    """Normalise one ODIN tick. Returns None when it has no symbol or no
    usable bid/ask, or when it is a cash (NSE-EQ) tick for a symbol that is
    watched through its futures / MCX token."""
    if not isinstance(raw, dict):
        return None
    exch = str(raw.get("source") or raw.get("exch") or "").upper()
    symbol = _pick(raw, _SYMBOL_KEYS)
    if not symbol and token_to_symbol:
        token = _pick(raw, _TOKEN_KEYS)
        symbol = token_to_symbol.get(str(token)) if token is not None else None
    bid, ask = _num(_pick(raw, _BID_KEYS)), _num(_pick(raw, _ASK_KEYS))
    if not symbol or bid is None or ask is None:
        return None
    if exch == "NSE-EQ" and futures_symbols and str(symbol).upper() in futures_symbols:
        return None
    ts = _num(_pick(raw, _TS_KEYS)) or time.time()
    if ts > 1e12:                       # milliseconds
        ts /= 1000.0
    return {"source": "odin", "symbol": str(symbol).upper(), "exch": exch, "bid": bid, "ask": ask,
            "ltp": _num(_pick(raw, _LTP_KEYS)) or 0.0, "ts": ts}


def load_token_map(data_dir: str | Path) -> dict[str, str]:
    """Read config.json READ-ONLY and return {symbol: token}. Only the watch
    map is read: symbol -> {nse_eq_token, nse_fo_token, mcx_token}. The
    futures token is used when present, else the MCX token. Nothing else from
    the file (it holds plaintext passwords) is kept or logged."""
    path = Path(data_dir) / "config.json"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    watch = None
    if isinstance(data, dict):
        for key in ("watch", "watch_map", "watchlist", "symbols"):
            if isinstance(data.get(key), dict):
                watch = data[key]
                break
    out: dict[str, str] = {}
    for symbol, entry in (watch or {}).items():
        if not isinstance(entry, dict):
            continue
        for key in ("nse_fo_token", "mcx_token"):
            token = entry.get(key)
            # -1 means "does not trade on that segment".
            if isinstance(token, int) and not isinstance(token, bool) and token > 0:
                out[str(symbol).upper()] = str(token)
                break
    del data
    return out


class OdinTcpAdapter:
    """Keeps a read-only TCP link to the ODIN server and feeds normalised
    ticks to `on_tick`. Reconnects with a back-off. `on_status(connected, note)` is
    called on every state change."""

    def __init__(self, host: str, port: int, token_map: dict[str, str],
                 on_tick: Callable[[dict], None],
                 on_status: Callable[[bool, str], None] | None = None):
        self.host, self.port = host, port
        self.token_map = token_map
        self._by_token = {v: k for k, v in token_map.items()}
        self.on_tick = on_tick
        self.on_status = on_status or (lambda ok, note: None)
        self.symbols: list[str] = []
        self.connected = False
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None

    def start(self, symbols: list[str]) -> None:
        self.symbols = sorted(set(symbols))
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._set(False, "disconnected")

    async def subscribe(self, symbols: list[str]) -> None:
        """Nothing to send: the server streams every watched symbol."""
        self.symbols = sorted(set(symbols))

    def _set(self, ok: bool, note: str) -> None:
        if ok != self.connected or not ok:
            self.connected = ok
            self.on_status(ok, note)

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port), timeout=5)
                self._writer = writer
                self._set(True, f"connected to {self.host}:{self.port}")
                delay = 1.0
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    self._handle(line)
            except asyncio.CancelledError:
                raise
            except (OSError, asyncio.TimeoutError) as exc:
                self._set(False, f"ODIN link down: {type(exc).__name__}")
            finally:
                if self._writer:
                    self._writer.close()
                    self._writer = None
            self._set(False, "ODIN link closed; retrying")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15.0)

    def _handle(self, line: bytes) -> None:
        try:
            data = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return
        for raw in data if isinstance(data, list) else [data]:
            tick = normalize_tick(raw, self._by_token, self.token_map)
            if tick:
                self.on_tick(tick)
