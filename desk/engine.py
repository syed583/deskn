"""Desk engine: watchlist, accounts, quotes, rule evaluation, order flow, log."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import rules
from .config import ROOT, Settings
from .mt_client import MTClient, MTError, fill_confirmed
from .expiry_tokens import load_futures
from .matching import expiry_symbol, match_all, mt_month
from .odin_adapter import OdinTcpAdapter, load_token_map
from .simulator import DEMO_SYMBOLS, Simulator, demo_mt_symbols

log = logging.getLogger("desk")
STALE_SECONDS = 5.0
FEED_SILENCE_SECONDS = 10.0   # no ODIN tick at all for this long = feed lost
PRICE_FREEZE_SECONDS = 10.0   # a watched stock's ODIN price unchanged this long = feed not coming for it
STATE_FILE = ROOT / "data" / "desk_state.json"


@dataclass
class Quote:
    bid: float
    ask: float
    ltp: float
    ts: float


def login_error_text(exc: Exception) -> str:
    """One message per failure kind, used in the page and in the log.
    The password is never part of these messages."""
    kind = getattr(exc, "kind", "bridge")
    status = getattr(exc, "status", None)
    if kind == "timeout":
        return "ConnectEx timed out. The bridge or Lotus server did not respond."
    if kind == "gateway":
        return f"ConnectEx HTTP {status}. The bridge or Lotus server did not respond."
    if kind == "network":
        return "Could not reach the MT API bridge from this PC. Check the internet connection and try again."
    msg = getattr(exc, "message", None) or str(exc)
    code = getattr(exc, "code", None)
    if str(code) == "CONNECT_ERROR":
        # The bridge could not reach the server or got no login reply: a timeout, not a refusal.
        m = re.search(r"held for (\d+) more seconds", msg)
        wait = f" Connects are held for {m.group(1)} more seconds. Do not press Connect until then." if m else ""
        return ("The bridge could not reach the LotusFx server (no connection or no login reply). "
                "This is a bridge or network timeout, not a broker refusal." + wait)
    # The bridge answered with an error. The bridge and the broker both report this way,
    # and the reply does not say which one refused, so the message says so.
    extra = f" (code {code})" if code not in (None, "") else ""
    extra = f" (code {code})" if code not in (None, "") else ""
    return (f"Login refused by the bridge reply: {msg}{extra}. "
            "The reply does not say whether the broker or the bridge refused it.")


@dataclass
class Account:
    id: str
    name: str
    login: str
    server: str
    investor: bool = False
    cooldown_s: int = 30
    connected: bool = True
    currency: str = ""
    proxy: dict | None = None                      # {host, port, user}; no proxy password
    reason: str = ""                               # why the account is OFFLINE (last login failure)
    token: str = field(default="", repr=False)     # session token; server-side only
    symbols: list[str] | None = field(default=None, repr=False)
    auto: bool = False                             # per-account Auto; never saved, starts OFF

    def public(self) -> dict:
        """What the browser may see. No token, no password (never stored)."""
        return {"id": self.id, "name": self.name, "login": self.login,
                "server": self.server, "investor": self.investor,
                "cooldown_s": self.cooldown_s, "connected": self.connected,
                "currency": self.currency, "auto": self.auto, "reason": self.reason,
                "proxy": ({"host": self.proxy["host"], "port": self.proxy["port"],
                           "user": self.proxy.get("user", "")} if self.proxy else None)}


@dataclass
class Pair:
    id: str
    odin_symbol: str
    account_id: str
    mt_symbol: str
    spread_pct: float = 0.2
    qty: float = 1
    minutes: float = 20
    gap: float | None = None
    threshold: float | None = None
    state: str = "waiting for quotes"
    last_action: str = ""
    busy: bool = False
    sig_on: bool = False

    def saved(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id", "odin_symbol", "account_id", "mt_symbol", "spread_pct", "qty", "minutes")}


class DeskError(Exception):
    pass


class Desk:
    def __init__(self, settings: Settings, mt: MTClient | None = None,
                 now: Callable[[], float] = time.time, sim: Simulator | None = None,
                 state_file: Path | None = STATE_FILE):
        self.settings = settings
        self.mode = settings.mode
        self.mt = mt
        self.now = now
        self.sim = sim or Simulator()
        self.state_file = state_file
        self.interval_ms = 1000
        self.orders_switch = False                 # always OFF at start
        self.accounts: dict[str, Account] = {}
        self.pairs: dict[str, Pair] = {}
        self.odin_quotes: dict[str, Quote] = {}
        self.mt_quotes: dict[tuple[str, str], Quote] = {}
        self.locks = rules.LockBook()
        self.background_quotes = False            # True while run() is active (live)
        self._quote_tasks: dict[str, asyncio.Task] = {}
        self.cooldowns = rules.CooldownBook()
        self.logs: deque[dict] = deque(maxlen=2000)
        self._log_id = 0
        self.trades: deque[dict] = deque(maxlen=5000)
        self.trades_file = (state_file.parent / "trades.jsonl") if state_file else None
        self._load_trades()
        self._warned: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()
        self._demo_ticket = 1000
        self.odin_connected = False
        self.odin_note = ""
        self.odin_last_tick = 0.0                  # last time any ODIN tick arrived
        self.odin_moved: dict[str, float] = {}     # symbol -> last time its price changed
        self.feed_state = ""                       # "" | "lost" | "back"
        self.alert: dict | None = None             # popup shown in the page
        self._alert_id = 0
        self.token_map: dict[str, str] = {}
        self.adapter: OdinTcpAdapter | None = None
        self._saved_cooldowns: dict[str, int] = {}
        if self.mode == "demo":
            self.odin_connected = True
            for i, (name, server) in enumerate(
                    (("Demo Lots", "DemoBroker-Live"), ("Demo Shares", "DemoBroker-Trade")), 1):
                self.accounts[f"demo-{i}"] = Account(
                    id=f"demo-{i}", name=name, login=f"90000{i}", server=server,
                    currency="INR", symbols=demo_mt_symbols())
        elif settings.odin_data_dir:
            self.token_map = load_token_map(settings.odin_data_dir)
        self._load_state()
        self.expiry_check(log=True)

    # ---- log -----------------------------------------------------------
    def add_log(self, level: str, symbol: str, message: str) -> None:
        self._log_id += 1
        self.logs.append({"id": self._log_id, "ts": self.now(), "level": level,
                          "symbol": symbol, "message": message})
        log.info("%s %s %s", level, symbol or "-", message)

    def _warn_once(self, key: str, symbol: str, message: str, every: float = 30.0) -> None:
        now = self.now()
        if now - self._warned.get(key, -1e9) >= every:
            self._warned[key] = now
            self.add_log("WARN", symbol, message)

    # ---- trade history ---------------------------------------------------
    def _load_trades(self) -> None:
        if not self.trades_file or not self.trades_file.is_file():
            return
        try:
            lines = self.trades_file.read_text(encoding="utf-8").splitlines()[-5000:]
        except OSError:
            return
        for line in lines:
            try:
                self.trades.append(json.loads(line))
            except ValueError:
                continue

    def _record(self, p: "Pair", acct: "Account", side: str, price: float,
                order: dict | None = None, status: str = "", error: str = "") -> None:
        """One row per order attempt. No passwords or tokens are stored."""
        order = order or {}
        row = {"ts": self.now(), "account": acct.name, "symbol": p.odin_symbol,
               "mt_symbol": p.mt_symbol, "side": side, "qty": p.qty,
               "price": price, "ticket": order.get("ticket") or "",
               "state": order.get("state", "") if order else "",
               "status": status, "error": error, "mode": self.mode}
        self._write_trade(row)

    def _write_trade(self, row: dict) -> None:
        self.trades.append(row)
        if self.trades_file:
            try:
                self.trades_file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.trades_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
            except OSError:
                pass

    def set_account_auto(self, account_id: str, enabled: bool) -> None:
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if enabled and acct.investor:
            raise DeskError("Investor (read-only) accounts cannot trade.")
        acct.auto = bool(enabled)
        note = "ON" if acct.auto else "OFF"
        extra = "" if self.orders_effective() else " (the global Auto trading switch is still OFF)"
        self.add_log("WARN" if acct.auto else "OK", "", f"Auto {note} on {acct.name}{extra}")

    async def positions(self, account_id: str) -> list[dict]:
        """Read-only. Each open MT5 position of one account, with its ticket."""
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if self.mode == "demo" or not acct.token:
            return []
        try:
            rows = await self.mt.opened_orders(acct.token)
        except MTError as exc:
            raise DeskError(f"Could not read positions: {exc}") from None
        out = []
        for r in rows:
            t = r.get("type", r.get("Type"))
            is_sell = t in (1, "1") or str(t).upper() in ("SELL", "ORDER_TYPE_SELL")
            out.append({"ticket": int(r.get("ticket") or r.get("Ticket") or 0),
                        "symbol": str(r.get("symbol") or r.get("Symbol") or ""),
                        "side": "SELL" if is_sell else "BUY",
                        "volume": float(r.get("volume") or r.get("Volume") or 0),
                        "open_price": float(r.get("price") or r.get("openPrice") or 0),
                        "profit": round(float(r.get("profit") or r.get("Profit") or 0), 2)})
        return [p for p in out if p["ticket"]]

    async def close_position(self, account_id: str, ticket: int, volume: float = 0) -> dict:
        """Close one open position of one account. volume 0 = the whole position.
        The ticket must be an open position on this account right now."""
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if acct.investor:
            raise DeskError("Investor (read-only) accounts cannot close trades.")
        if self.mode == "demo":
            raise DeskError("Demo mode has no real positions to close.")
        if not acct.token:
            raise DeskError("Account is not connected.")
        pos = next((p for p in await self.positions(account_id) if p["ticket"] == int(ticket)), None)
        if not pos:
            raise DeskError("That position is no longer open on this account.")
        if pos["side"] == "BUY":
            # Closing a long position is a SELL: the same hold guard applies.
            for p in self.pairs.values():
                if p.account_id != account_id or p.mt_symbol.upper() != pos["symbol"].upper():
                    continue
                left = self._sell_hold_left(p.odin_symbol, account_id, pos["symbol"], pos["volume"],
                                            p.id, "manual close")
                if left > 0:
                    raise DeskError(f"Close blocked by the minutes lock: {p.odin_symbol} was bought "
                                    f"within the last {p.minutes} min. {int(left // 60) + 1} min left.")
        lots = pos["volume"] if not volume else min(float(volume), pos["volume"])
        if lots <= 0:
            raise DeskError("Volume must be above 0.")
        try:
            res = await self.mt.order_close(acct.token, pos["ticket"], lots=lots)
        except MTError as exc:
            self.add_log("ERR", "", f"CLOSE ticket {pos['ticket']} {pos['symbol']} on {acct.name} failed: {exc}")
            raise DeskError(f"Close failed: {exc}") from None
        filled = fill_confirmed(res)
        row = {"ts": self.now(), "account": acct.name, "symbol": "", "mt_symbol": pos["symbol"],
               "side": f"CLOSE {pos['side']}", "qty": lots, "price": res.get("closePrice") or res.get("price") or "",
               "ticket": pos["ticket"], "state": res.get("state", ""),
               "status": "FILLED" if filled else "NOT FILLED", "error": "", "mode": self.mode}
        self._write_trade(row)
        self.add_log("OK" if filled else "WARN", "",
                     f"CLOSE {lots:g} of ticket {pos['ticket']} {pos['symbol']} on {acct.name}: "
                     f"{'closed' if filled else 'not confirmed, check MT5'}")
        return row

    def trades_list(self, limit: int = 500) -> list[dict]:
        return list(self.trades)[-limit:][::-1]

    def logs_after(self, after: int = 0) -> list[dict]:
        return [e for e in self.logs if e["id"] > after]

    # ---- persistence (no secrets) -----------------------------------------
    def _load_state(self) -> None:
        if not self.state_file or not self.state_file.is_file():
            return
        data = self._read_state_file(self.state_file)
        if data is None:
            # Main file unreadable: fall back to the last good copy, and say so.
            backup = self.state_file.with_suffix(".json.bak")
            data = self._read_state_file(backup) if backup.is_file() else None
            if data is None:
                self.add_log("ERR", "", "Saved cards file is unreadable and no backup exists. "
                             "Cards were NOT loaded. Do not Remove anything; check data/desk_state.json.")
                return
            self.add_log("WARN", "", "Saved cards file was unreadable: loaded the backup copy.")
        data = data.get(self.mode, {})
        self.interval_ms = int(min(5000, max(250, data.get("interval_ms", 1000))))
        self._saved_cooldowns = {k: int(v) for k, v in data.get("cooldowns", {}).items()}
        for acct in self.accounts.values():
            acct.cooldown_s = self._saved_cooldowns.get(acct.id, acct.cooldown_s)
        for row in data.get("pairs", []):
            try:
                self.pairs[row["id"]] = Pair(**row)
            except (TypeError, KeyError):
                continue
        # Minutes locks survive a restart: a SELL stays blocked until the saved time.
        self.locks.load(data.get("locks", []), self.now())

    @staticmethod
    def _read_state_file(path: Path) -> dict | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def save_state(self) -> None:
        """Write atomically: a temp file, then replace. The last good copy is kept as .bak,
        so a crash or power cut during a save cannot lose the cards."""
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            data = self._read_state_file(self.state_file) or {}
            self._saved_cooldowns.update({a.id: a.cooldown_s for a in self.accounts.values()})
            data[self.mode] = {"interval_ms": self.interval_ms,
                               "cooldowns": self._saved_cooldowns,
                               "pairs": [p.saved() for p in self.pairs.values()],
                               "locks": self.locks.export(self.now())}
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
            if self.state_file.is_file():
                os.replace(self.state_file, self.state_file.with_suffix(".json.bak"))
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    # ---- orders switch -------------------------------------------------
    def _alert(self, level: str, text: str, title: str = "") -> None:
        self._alert_id += 1
        self.alert = {"id": self._alert_id, "level": level, "text": text, "title": title,
                      "ts": self.now()}
        self.add_log("ERR" if level == "error" else "OK", "", text)

    def _feed_lost(self, reason: str) -> None:
        """ODIN is down or silent. Auto trading goes OFF and stays OFF until a person turns it on."""
        if self.feed_state == "lost":
            return
        was_on = self.orders_switch
        self.orders_switch = False
        self.feed_state = "lost"
        self._alert("error", f"ODIN feed lost: {reason}. "
                    + ("Auto trading turned OFF." if was_on else "Auto trading is OFF."))

    def _feed_back(self) -> None:
        if self.feed_state != "lost":
            return
        self.feed_state = "back"
        self._alert("ok", "ODIN feed is back. Auto trading is still OFF. "
                    "Press Auto trading to turn it ON again.")

    def _market_quiet_watchdog(self, now: float) -> None:
        """Auto trading turns OFF only when EVERY watched stock's ODIN price has been
        still for PRICE_FREEZE_SECONDS (ODIN or the market has stopped). One quiet
        stock only blocks its own card; see _evaluate."""
        if not self.orders_switch:
            return
        syms = {p.odin_symbol for p in self.pairs.values() if p.odin_symbol in self.odin_quotes}
        if not syms:
            return
        if all(now - self.odin_moved.get(s, now) > PRICE_FREEZE_SECONDS for s in syms):
            self.orders_switch = False
            self.feed_state = "quiet"
            self._alert("error", f"No ODIN price has moved for {PRICE_FREEZE_SECONDS:g} s on any "
                        "watched stock. ODIN or the market may be closed. Auto trading turned OFF. "
                        "Press Auto trading to turn it ON again once prices are moving.")

    def _feed_watchdog(self, now: float) -> None:
        if not self.orders_switch:
            return
        if not self.odin_connected:
            self._feed_lost("ODIN disconnected")
        elif now - self.odin_last_tick > FEED_SILENCE_SECONDS:
            self._feed_lost(f"no ODIN tick for {FEED_SILENCE_SECONDS:g} s")

    def orders_effective(self) -> bool:
        """Auto trading is on only when the one switch is on. It starts OFF on
        every Desk start."""
        return self.orders_switch

    def set_orders(self, enabled: bool) -> None:
        if enabled and not self.odin_connected:
            raise DeskError("ODIN feed is not connected. Connect ODIN before turning Auto trading ON.")
        self.orders_switch = bool(enabled)
        self.feed_state = ""
        if self.mode == "demo":
            note = "ON (demo: fills are simulated, nothing is sent to MT)" if self.orders_switch else "OFF"
        else:
            note = "ON: real MT5 orders will be sent automatically" if self.orders_switch else "OFF"
        self.add_log("WARN" if self.orders_switch else "OK", "", f"Auto trading {note}")

    def set_interval(self, ms: int) -> None:
        self.interval_ms = int(min(5000, max(250, ms)))
        self.save_state()

    # ---- accounts ------------------------------------------------------
    async def add_account(self, name: str, login: str, password: str, server: str,
                          investor: bool, account_id: str | None = None,
                          proxy: dict | None = None) -> Account:
        """proxy = {host, port, user, password} (SOCKS5) or None. The proxy
        password is used for the connect call only and is not stored."""
        login, server = str(login).strip(), server.strip()
        if not login.isdigit() or not server or not password:
            raise DeskError("Login (numbers only), password and server are required.")
        if proxy:
            if not proxy.get("host") or not str(proxy.get("port", "")).isdigit():
                raise DeskError("Proxy needs a host and a port number.")
            if not 1 <= int(proxy["port"]) <= 65535:
                raise DeskError("Proxy port must be 1-65535.")
        acct_id = account_id or f"mt-{login}"
        if acct_id in self.accounts:
            raise DeskError("This account is already connected.")
        acct = Account(id=acct_id, name=name.strip() or f"MT5 {login}", login=login,
                       server=server, investor=bool(investor),
                       cooldown_s=self._saved_cooldowns.get(acct_id, 30),
                       proxy=({"host": proxy["host"].strip(), "port": int(proxy["port"]),
                               "user": (proxy.get("user") or "").strip()} if proxy else None))
        if self.mode == "demo":
            acct.currency, acct.symbols = "INR", demo_mt_symbols()
        else:
            try:
                if proxy:
                    acct.token = await self.mt.connect_ex_proxy(
                        login, password, server, proxy["host"].strip(), int(proxy["port"]),
                        (proxy.get("user") or "").strip(), proxy.get("password") or "")
                elif ":" in server:
                    host, port = server.rsplit(":", 1)
                    acct.token = await self.mt.connect(login, password, host, int(port))
                else:
                    acct.token = await self.mt.connect_ex(login, password, server)
                summary = await self.mt.account_summary(acct.token)
                acct.currency = str(summary.get("currency") or "")
            except (MTError, ValueError) as exc:
                text = login_error_text(exc)
                self.add_log("ERR", "", f"Connect failed for {acct.name}: {text}")
                raise DeskError(text) from None
        self.accounts[acct_id] = acct
        self.add_log("OK", "", f"MT5 account connected: {acct.name}"
                               f"{' (investor, read-only)' if acct.investor else ''}"
                               f"{' via SOCKS5 proxy ' + acct.proxy['host'] if acct.proxy else ''}")
        if self.mode == "live" and not acct.investor:
            await self.auto_add_current_month(acct)
        return acct

    async def auto_add_current_month(self, acct: Account) -> int:
        """On connect: add a card for every ODIN stock whose token is in the running
        expiry month and whose MT5 contract exists on this account. Existing cards are
        kept. Cards do not trade unless Auto trading is turned ON (it starts OFF)."""
        exp = self.settings.expiry.strip().upper()[:3]
        try:
            if not acct.symbols:
                acct.symbols = await self.mt.symbol_list(acct.token)
        except MTError as exc:
            self.add_log("WARN", "", f"Could not read {acct.name} symbols: {exc}")
            return 0
        odin = sorted(s for s in self.odin_symbols() if self.odin_month(s) == exp)
        if not odin:
            self.add_log("WARN", "", f"No ODIN stock has a {exp} token in config.json: nothing auto-added")
            return 0
        before = len(self.pairs)
        try:
            self.add_pairs(odin, acct.id, "", exp)
        except DeskError as exc:
            self.add_log("WARN", "", f"Auto-add on {acct.name}: {exc}")
            return 0
        added = len(self.pairs) - before
        self.add_log("OK", "", f"Auto-added {added} {exp} card(s) on {acct.name}. "
                     "They do not trade until Auto trading is turned ON.")
        return added

    async def reconnect_account(self, account_id: str, password: str,
                                proxy: dict | None = None) -> Account:
        """Reconnect an existing account with the same login and server. Its cards,
        timers and Auto flag stay. The password is used once and never stored.
        If the new connection fails, the account is left exactly as it was."""
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if not password:
            raise DeskError("Type the MT5 password to reconnect.")
        new_proxy = None
        if proxy:
            if not proxy.get("host") or not str(proxy.get("port", "")).isdigit():
                raise DeskError("Proxy needs a host and a port number.")
            if not 1 <= int(proxy["port"]) <= 65535:
                raise DeskError("Proxy port must be 1-65535.")
            new_proxy = {"host": proxy["host"].strip(), "port": int(proxy["port"]),
                         "user": (proxy.get("user") or "").strip()}
        if self.mode == "demo":
            acct.proxy = new_proxy
            self.add_log("OK", "", f"{acct.name} reconnected (demo)")
            return acct
        try:
            if new_proxy:
                token = await self.mt.connect_ex_proxy(
                    acct.login, password, acct.server, new_proxy["host"], new_proxy["port"],
                    new_proxy["user"], (proxy.get("password") or ""))
            elif ":" in acct.server:
                host, port = acct.server.rsplit(":", 1)
                token = await self.mt.connect(acct.login, password, host, int(port))
            else:
                token = await self.mt.connect_ex(acct.login, password, acct.server)
            summary = await self.mt.account_summary(token)
        except (MTError, ValueError) as exc:
            # A failed login means this account is OFFLINE: no trades, no quotes,
            # until a login succeeds. Its cards and timers are kept.
            text = login_error_text(exc)
            old_token = acct.token
            acct.connected, acct.token, acct.auto = False, "", False
            acct.reason = text
            if old_token:
                try:
                    await self.mt.disconnect(old_token)
                except MTError:
                    pass
            self.add_log("ERR", "", f"{acct.name} is OFFLINE: {text} Cards kept.")
            raise DeskError(text) from None
        old_token = acct.token
        acct.token = token
        acct.proxy = new_proxy
        acct.currency = str(summary.get("currency") or acct.currency)
        acct.symbols = None                       # reload the symbol list on the new session
        acct.connected = True
        acct.reason = ""
        acct.auto = False                         # a new session starts with Auto OFF; you turn it ON
        if old_token and old_token != token:
            try:
                await self.mt.disconnect(old_token)
            except MTError:
                pass
        self.add_log("OK", "", f"{acct.name} reconnected (Auto OFF)"
                     f"{' via SOCKS5 proxy ' + new_proxy['host'] if new_proxy else ''}. Cards kept.")
        return acct

    async def remove_account(self, account_id: str) -> dict:
        acct = self.accounts.pop(account_id, None)
        if not acct:
            raise DeskError("Unknown account.")
        cards = [p for p in self.pairs.values() if p.account_id == account_id]
        stocks = len({p.odin_symbol for p in cards})
        for p in cards:
            del self.pairs[p.id]
        if self.mode == "live" and acct.token:
            try:
                await self.mt.disconnect(acct.token)
            except MTError:
                pass
        for key in [k for k in self.mt_quotes if k[0] == account_id]:
            del self.mt_quotes[key]
        self.save_state()
        self._resubscribe()
        text = (f"{acct.name} is disconnected. Removed {stocks} stock(s) and "
                f"{len(cards)} card(s) from the watchlist.")
        self._alert("ok", text, title="Account disconnected")
        return {"stocks": stocks, "cards": len(cards)}

    def set_cooldown(self, account_id: str, seconds: int) -> None:
        if seconds not in rules.COOLDOWN_CHOICES:
            raise DeskError("Cool-down must be one of 0, 10, 20, 30, 40, 60 seconds.")
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        acct.cooldown_s = seconds
        self.save_state()

    async def account_symbols(self, account_id: str) -> list[str]:
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if acct.symbols is None:
            try:
                acct.symbols = await self.mt.symbol_list(acct.token)
            except MTError as exc:
                raise DeskError(f"Could not read the symbol list: {exc}") from None
        return acct.symbols

    def odin_symbols(self) -> list[str]:
        if self.mode == "demo":
            return sorted(DEMO_SYMBOLS)
        return sorted(set(self.token_map) | set(self.odin_quotes))

    # ---- watchlist -----------------------------------------------------
    def odin_month(self, sym: str) -> str | None:
        """Month (JAN, DEC...) of the ODIN futures token that config.json has for this symbol.
        None when the token is not a futures token or the ODIN file is not available."""
        token = self.token_map.get(sym)
        if not token:
            return None
        if not hasattr(self, "_futures"):
            if not self.settings.odin_data_dir:
                return None
            self._futures = load_futures(Path(self.settings.odin_data_dir) / "instruments.json")
        for code, t in self._futures.get(sym, {}).items():
            if t == str(token):
                return code[:3]
        return None

    def expiry_problem(self, p: Pair) -> str | None:
        """Why this card must not trade, or None. A card is blocked when its ODIN
        token and its MT5 symbol are in different expiry months."""
        odin = self.odin_month(p.odin_symbol)
        mt = mt_month(p.mt_symbol)
        if odin and mt and odin != mt:
            return f"ODIN token is {odin}, MT5 symbol is {mt}"
        return None

    def expiry_check(self, log: bool = False) -> list[str]:
        """Flag every existing card whose ODIN and MT5 expiries differ."""
        problems = []
        for p in self.pairs.values():
            text = self.expiry_problem(p)
            if text:
                problems.append(f"{p.odin_symbol} on {p.mt_symbol}: {text}")
                if log:
                    self.add_log("WARN", p.odin_symbol, f"Card blocked: {text}")
        return problems

    def add_pairs(self, odin_symbols: list[str], account_id: str,
                  mt_symbol: str = "", expiry: str = "") -> tuple[list[Pair], list[str]]:
        """Add one card per ODIN symbol.

        With one ODIN symbol and an MT5 symbol picked, that pair is used.
        Otherwise each ODIN symbol is matched to its expiry-month MT5 symbol
        (ABB -> ABBDEC). Returns (added cards, ODIN symbols with no match)."""
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Pick a connected MT5 account.")
        odin = []
        for s in odin_symbols:
            s = s.strip().upper()
            if s and s not in odin:
                odin.append(s)
        if not odin:
            raise DeskError("Pick at least one ODIN symbol.")
        mt_symbol = (mt_symbol or "").strip()
        exp = (expiry or self.settings.expiry).strip().upper()[:3]
        if len(odin) == 1 and mt_symbol:
            pairs_to_add = {odin[0]: mt_symbol}
            missing: list[str] = []
            odin_m = self.odin_month(odin[0])
            if odin_m and odin_m != exp:
                raise DeskError(f"{odin[0]}: ODIN token is {odin_m}, not {exp}. Pick the {exp} "
                                "ODIN symbol or change the expiry.")
            if mt_month(mt_symbol) not in (None, exp):
                raise DeskError(f"{odin[0]}: MT5 symbol {mt_symbol} is {mt_month(mt_symbol)}, "
                                f"not {exp}.")
        else:
            names = acct.symbols or []
            pairs_to_add, missing = match_all(odin, names, exp)
            for sym in list(pairs_to_add):
                odin_m = self.odin_month(sym)
                if odin_m and odin_m != exp:
                    # Never add a symbol from a different expiry.
                    self.add_log("WARN", sym, f"Not added: ODIN token is {odin_m}, not {exp}")
                    pairs_to_add.pop(sym)
                    missing.append(sym)
            if not pairs_to_add:
                raise DeskError(f"No {exp} MT5 symbol found for these ODIN symbols on {acct.name}. "
                                "Pick an MT5 symbol by hand.")
        added = []
        for sym, mt in pairs_to_add.items():
            if any(p.odin_symbol == sym and p.account_id == account_id
                   and p.mt_symbol == mt for p in self.pairs.values()):
                continue
            pair = Pair(id=uuid.uuid4().hex[:10], odin_symbol=sym,
                        account_id=account_id, mt_symbol=mt)
            self.pairs[pair.id] = pair
            added.append(pair)
        if added:
            self.add_log("OK", "", f"Watching {len(added)} pair(s) on {acct.name}")
        for sym in missing:
            self.add_log("WARN", sym, f"No {self.settings.expiry} MT5 symbol on {acct.name}: not added")
        self.save_state()
        self._resubscribe()
        return added, missing

    def update_pair(self, pair_id: str, spread_pct: float | None = None,
                    qty: float | None = None, minutes: float | None = None) -> Pair:
        pair = self.pairs.get(pair_id)
        if not pair:
            raise DeskError("Unknown watch card.")
        if spread_pct is not None:
            if not 0 < spread_pct <= 100:
                raise DeskError("Spread % must be above 0 and at most 100.")
            pair.spread_pct = spread_pct
        if qty is not None:
            if qty <= 0:
                raise DeskError("Quantity must be above 0.")
            pair.qty = qty
        if minutes is not None:
            if not 0 <= minutes <= 1440:
                raise DeskError("Minutes lock must be between 0 and 1440.")
            pair.minutes = minutes
        self.save_state()
        return pair

    async def holdings(self, account_id: str) -> list[dict]:
        """Read-only. Open MT5 positions of one account, netted per symbol.
        buy/sell are lots; net = buy - sell. Demo accounts have no positions."""
        acct = self.accounts.get(account_id)
        if not acct:
            raise DeskError("Unknown account.")
        if self.mode == "demo" or not acct.token:
            return []
        try:
            rows = await self.mt.opened_orders(acct.token)
        except MTError as exc:
            raise DeskError(f"Could not read holdings: {exc}") from None
        out: dict[str, dict] = {}
        for r in rows:
            sym = str(r.get("symbol") or r.get("Symbol") or "").strip().upper()
            if not sym:
                continue
            t = r.get("type", r.get("Type"))
            is_sell = t in (1, "1") or str(t).upper() in ("SELL", "ORDER_TYPE_SELL")
            vol = float(r.get("volume") or r.get("Volume") or 0)
            item = out.setdefault(sym, {"symbol": sym, "buy": 0.0, "sell": 0.0,
                                        "positions": 0, "profit": 0.0})
            item["sell" if is_sell else "buy"] += vol
            item["positions"] += 1
            item["profit"] += float(r.get("profit") or r.get("Profit") or 0)
        result = []
        for item in sorted(out.values(), key=lambda x: x["symbol"]):
            item["net"] = round(item["buy"] - item["sell"], 4)
            item["buy"], item["sell"] = round(item["buy"], 4), round(item["sell"], 4)
            item["profit"] = round(item["profit"], 2)
            result.append(item)
        return result

    def remove_all_pairs(self) -> int:
        """Remove every watch card. Accounts stay connected."""
        n = len(self.pairs)
        self.pairs.clear()
        self.save_state()
        self._resubscribe()
        self._alert("ok", f"Removed all {n} card(s) from the watchlist.", title="Watchlist cleared")
        return n

    def remove_pair(self, pair_id: str) -> None:
        if not self.pairs.pop(pair_id, None):
            raise DeskError("Unknown watch card.")
        self.save_state()
        self._resubscribe()

    # ---- ODIN ----------------------------------------------------------
    def on_odin_tick(self, tick: dict) -> None:
        now = self.now()
        sym = tick["symbol"]
        new = Quote(tick["bid"], tick["ask"], tick.get("ltp") or 0.0, now)
        old = self.odin_quotes.get(sym)
        if old is None or (old.bid, old.ask, old.ltp) != (new.bid, new.ask, new.ltp):
            self.odin_moved[sym] = now
        self.odin_quotes[sym] = new
        self.odin_last_tick = now
        if self.feed_state == "lost":
            self._feed_back()

    def _odin_status(self, ok: bool, note: str) -> None:
        was = self.odin_connected
        if ok != was:
            self.add_log("OK" if ok else "WARN", "", f"ODIN: {note}")
        self.odin_connected, self.odin_note = ok, note
        if ok:
            self.odin_last_tick = self.now()      # grace period after (re)connect
            self._feed_back()
        elif was or self.orders_switch:
            self._feed_lost("ODIN disconnected")

    def _resubscribe(self) -> None:
        if self.adapter and self.mode == "live":
            symbols = [p.odin_symbol for p in self.pairs.values()]
            self._spawn(self.adapter.subscribe(symbols))

    async def odin_connect(self) -> None:
        if self.mode == "demo":
            self.odin_connected = True
            self.add_log("OK", "", "ODIN (demo feed) connected")
            return
        if not self.adapter:
            self.adapter = OdinTcpAdapter(self.settings.odin_host, self.settings.odin_tcp_port,
                                          self.token_map, self.on_odin_tick, self._odin_status)
        self.adapter.start([p.odin_symbol for p in self.pairs.values()])

    async def odin_disconnect(self) -> None:
        if self.mode == "demo":
            self._odin_status(False, "demo feed disconnected")
            return
        if self.adapter:
            await self.adapter.stop()
        self._odin_status(False, "disconnected")

    # ---- loop ----------------------------------------------------------
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run(self) -> None:
        # Live: each account polls its own prices in the background, so one slow
        # broker cannot hold up the screen or the other accounts.
        self.background_quotes = True
        while True:
            try:
                await self.tick(wait_orders=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:              # keep the desk alive
                self._warn_once("loop", "", f"engine error: {type(exc).__name__}: {exc}")
            await asyncio.sleep(self.interval_ms / 1000)

    async def tick(self, wait_orders: bool = True) -> None:
        now = self.now()
        await self._refresh_quotes(now)
        self._feed_watchdog(now)
        self._market_quiet_watchdog(now)
        jobs = [job for job in (self._evaluate(p, now) for p in list(self.pairs.values())) if job]
        # Several symbols can fire at once: all of them are traded.
        if wait_orders:
            if jobs:
                await asyncio.gather(*jobs)
        else:
            for job in jobs:
                self._spawn(job)

    async def _refresh_quotes(self, now: float) -> None:
        if self.mode == "demo":
            if self.odin_connected:
                for sym in {p.odin_symbol for p in self.pairs.values()}:
                    b, a, l = self.sim.odin_quote(sym)
                    self.on_odin_tick({"symbol": sym, "bid": b, "ask": a, "ltp": l})
            for p in self.pairs.values():
                acct = self.accounts.get(p.account_id)
                if acct and acct.connected:
                    b, a, l = self.sim.mt_quote(p.account_id, p.mt_symbol)
                    self.mt_quotes[(p.account_id, p.mt_symbol)] = Quote(b, a, l, now)
            return
        if self.background_quotes:
            self._ensure_quote_tasks()
            return
        wanted: dict[str, set[str]] = {}
        for p in self.pairs.values():
            acct = self.accounts.get(p.account_id)
            if acct and acct.connected and acct.token:
                wanted.setdefault(p.account_id, set()).add(p.mt_symbol)
        if wanted:
            await asyncio.gather(*(self._poll_account(self.accounts[a], sorted(s))
                                   for a, s in wanted.items()))

    def _ensure_quote_tasks(self) -> None:
        for acct_id in list(self.accounts):
            task = self._quote_tasks.get(acct_id)
            if task is None or task.done():
                self._quote_tasks[acct_id] = asyncio.create_task(self._account_quote_loop(acct_id))

    async def _account_quote_loop(self, acct_id: str) -> None:
        while True:
            acct = self.accounts.get(acct_id)
            if acct is None:
                return                             # account removed: the task ends
            symbols = sorted({p.mt_symbol for p in self.pairs.values() if p.account_id == acct_id})
            if acct.connected and acct.token and symbols:
                try:
                    await self._poll_account(acct, symbols)
                except Exception as exc:          # keep this account's loop alive
                    self._warn_once(f"qloop-{acct_id}", "", f"quote loop {acct.name}: {type(exc).__name__}")
            await asyncio.sleep(max(0.25, self.interval_ms / 1000))

    async def _poll_account(self, acct: Account, symbols: list[str]) -> None:
        try:
            quotes = await self.mt.get_quote_many(acct.token, symbols, timeout=4.0)
        except MTError as exc:
            self._warn_once(f"q-{acct.id}", "", f"MT quotes failed for {acct.name}: {exc}")
            return
        now = self.now()
        wanted = set(symbols)
        got: set[str] = set()
        for q in quotes:
            try:
                self.mt_quotes[(acct.id, str(q["symbol"]))] = Quote(
                    float(q["bid"]), float(q["ask"]), float(q.get("last") or 0), now)
                got.add(str(q["symbol"]))
            except (KeyError, TypeError, ValueError):
                # A reply row Desk cannot read. Say so once, so it is not mistaken for no price.
                self._warn_once(f"qrow-{acct.id}", "",
                                f"Price row not read for {acct.name}: {str(q)[:160]}")
        missing = sorted(wanted - got)
        if missing:
            self._warn_once(f"qmiss-{acct.id}", "",
                            f"No price returned for {acct.name}: {', '.join(missing[:5])}"
                            + (f" +{len(missing) - 5} more" if len(missing) > 5 else ""))

    def _evaluate(self, p: Pair, now: float):
        """Apply the rules to one card. Returns an order coroutine, or None."""
        acct = self.accounts.get(p.account_id)
        oq = self.odin_quotes.get(p.odin_symbol)
        mq = self.mt_quotes.get((p.account_id, p.mt_symbol))
        if not acct or not acct.connected:
            p.state, p.sig_on = "MT5 account not connected", False
            return None
        problem = self.expiry_problem(p)
        if problem:
            p.state, p.sig_on = f"BLOCKED: {problem}", False
            return None
        if not oq or not mq:
            p.state, p.sig_on = "waiting for quotes", False
            return None
        if now - self.odin_moved.get(p.odin_symbol, now) > PRICE_FREEZE_SECONDS:
            # Only this card waits. Auto trading and the other cards are not affected.
            p.state, p.sig_on = (f"ODIN feed not coming for {p.odin_symbol}: "
                                 f"no new price for {PRICE_FREEZE_SECONDS:g} s"), False
            self._warn_once(f"frozen-{p.odin_symbol}", p.odin_symbol,
                            f"ODIN feed not coming for {p.odin_symbol}: no trade on this card",
                            every=300.0)
            return None
        if now - oq.ts > STALE_SECONDS or now - mq.ts > STALE_SECONDS:
            p.state, p.sig_on = "stale quote: no signal", False
            return None
        sell = rules.sell_decision(oq.bid, oq.ask, mq.bid, mq.ask, p.spread_pct)
        buy = rules.buy_decision(oq.bid, oq.ask, mq.bid, mq.ask, p.spread_pct)
        p.gap, p.threshold = sell.gap, sell.threshold
        decision = buy if buy.fire else sell
        if not decision.fire:
            p.state, p.sig_on = sell.reason or "watching", False
            return None
        side = decision.side
        blocked = 0.0 if side == "BUY" else self._sell_hold_left(
            p.odin_symbol, acct.id, p.mt_symbol, p.qty, p.id, "signal")
        if blocked > 0:
            p.state = f"SELL signal held: minutes lock, {int(blocked // 60) + 1} min left"
            return None
        wait = self.cooldowns.remaining(acct.id, p.odin_symbol, acct.cooldown_s, now)
        if wait > 0:
            p.state = f"{side} signal: cool-down {int(wait) + 1}s"
            return None
        if p.busy:
            p.state = f"{side} order in flight"
            return None
        detail = f"gap {decision.gap:.2f} >= threshold {decision.threshold:.2f}"
        first = not p.sig_on
        p.sig_on = True
        p.state = f"{side} signal"
        if not self.orders_effective() or not acct.auto:
            # Both the global switch and this account's Auto must be ON to send an order.
            why = "orders OFF" if not self.orders_effective() else f"Auto OFF on {acct.name}"
            if first or acct.cooldown_s > 0:
                self.cooldowns.mark(acct.id, p.odin_symbol, now)
                p.last_action = f"SIGNAL ({why}) {side}"
                self.add_log("SIG", p.odin_symbol,
                             f"SIGNAL ({why}) {side} {p.mt_symbol} on {acct.name}: {detail}")
            return None
        self.cooldowns.mark(acct.id, p.odin_symbol, now)
        if acct.investor:
            p.last_action = f"{side} not sent (investor account)"
            self._record(p, acct, side, mq.ask if side == "BUY" else mq.bid,
                         status="BLOCKED", error="investor (read-only) account")
            self.add_log("WARN", p.odin_symbol,
                         f"{side} signal on {acct.name}: investor (read-only) account, "
                         f"order not sent. {detail}")
            return None
        self.add_log("SIG", p.odin_symbol, f"SIGNAL {side} {p.mt_symbol} on {acct.name}: {detail}")
        p.busy = True
        return self._send(p, acct, side, mq)

    def _sell_hold_left(self, odin: str, acct_id: str, mt_symbol: str, qty: float,
                        card_id: str, source: str) -> float:
        """THE guard for every SELL (signal, manual close, and the send step).
        Returns the seconds left on the hold for this stock on this account (0 = allowed).
        The hold is keyed by stock and account: a SELL from any card on that stock and account
        is held. A different account is not affected. Blocks are logged with the card, stock,
        account, quantity and minutes left."""
        left = self.locks.sell_blocked(odin, acct_id, self.now())
        if left > 0:
            acct = self.accounts.get(acct_id)
            name = acct.name if acct else acct_id
            self._warn_once(f"hold-{card_id}-{source}", odin,
                            f"SELL blocked by hold ({source}): card {card_id}, {odin} / {mt_symbol}, "
                            f"account {name}, qty {qty:g}, {int(left // 60) + 1} min left")
        return left

    async def _send(self, p: Pair, acct: Account, side: str, mq: Quote) -> None:
        price = mq.ask if side == "BUY" else mq.bid
        try:
            # Last check before anything reaches the broker: no SELL during a hold.
            if side == "SELL" and self._sell_hold_left(p.odin_symbol, acct.id, p.mt_symbol,
                                                       p.qty, p.id, "send") > 0:
                return
            if self.mode == "demo":
                self._demo_ticket += 1
                order = {"ticket": self._demo_ticket, "openPrice": price, "state": 4}
                tag = "DEMO fill (simulated)"
            else:
                # Quantity goes as-is: lot-based account -> lots, quantity-based -> shares.
                order = await self.mt.order_send(acct.token, p.mt_symbol, side,
                                                 volume=p.qty, price=price)
                tag = "order accepted"
            filled = fill_confirmed(order)
            fill_price = order.get("openPrice") or price
            p.last_action = f"{side} {p.qty:g} @ {fill_price}"
            self.add_log("OK" if filled else "WARN", p.odin_symbol,
                         f"{side} {p.qty:g} {p.mt_symbol} on {acct.name}: {tag}, "
                         f"ticket {order.get('ticket')}, price {fill_price}, "
                         f"state {order.get('state')}")
            status = ("DEMO FILL" if self.mode == "demo" else
                      "FILLED" if filled else "NOT FILLED")
            self._record(p, acct, side, fill_price, order, status=status)
            if side == "BUY" and filled:
                # The lock starts only on a confirmed fill in this account.
                self.locks.start(p.odin_symbol, acct.id, p.minutes, self.now())
                self.save_state()
        except MTError as exc:
            self._record(p, acct, side, price, status="FAILED", error=str(exc))
            p.last_action = f"{side} failed"
            self.add_log("ERR", p.odin_symbol,
                         f"{side} {p.qty:g} {p.mt_symbol} on {acct.name} failed: {exc}")
        finally:
            p.busy = False

    # ---- snapshot for the UI -------------------------------------------
    def snapshot(self) -> dict:
        now = self.now()

        def q(quote: Quote | None) -> dict | None:
            if not quote:
                return None
            return {"bid": quote.bid, "ask": quote.ask, "ltp": quote.ltp,
                    "live": now - quote.ts <= STALE_SECONDS}

        cards = []
        for p in self.pairs.values():
            acct = self.accounts.get(p.account_id)
            oq = self.odin_quotes.get(p.odin_symbol)
            mq = self.mt_quotes.get((p.account_id, p.mt_symbol))
            cards.append({
                "id": p.id, "odin_symbol": p.odin_symbol, "mt_symbol": p.mt_symbol,
                "account_id": p.account_id, "account_name": acct.name if acct else "(disconnected)",
                "odin": q(oq), "mt": q(mq),
                # Both diffs in the same direction: MT minus ODIN.
                "bid_diff": round(mq.bid - oq.bid, 2) if oq and mq else None,
                "ask_diff": round(mq.ask - oq.ask, 2) if oq and mq else None,
                "spread_pct": p.spread_pct, "qty": p.qty, "minutes": p.minutes,
                "gap": None if p.gap is None else round(p.gap, 2),
                "threshold": None if p.threshold is None else round(p.threshold, 2),
                "state": p.state, "last_action": p.last_action,
            })
        return {
            "mode": self.mode, "time": now, "interval_ms": self.interval_ms,
            "orders_on": self.orders_effective(),
            "orders_allowed": True,
            "feed_state": self.feed_state,
            "alert": self.alert,
            "odin": {"connected": self.odin_connected, "note": self.odin_note,
                     "symbols": len(self.odin_symbols())},
            "accounts": [a.public() for a in self.accounts.values()],
            "pairs": cards, "log_id": self._log_id,
        }
