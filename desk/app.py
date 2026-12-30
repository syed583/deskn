"""Desk web server. Binds to 127.0.0.1 only; serves the static page and the API."""

import asyncio
import logging
from datetime import date
from pathlib import Path
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse

import hmac

from fastapi.exceptions import RequestValidationError
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import SESSION_SECONDS, LoginGuard, Sessions, verify_password
from .config import ROOT, Settings, load_settings
from .engine import Desk, DeskError
from .expiry_tokens import front_month, load_futures, months
from .mt_client import MTClient
from .odin_adapter import normalize_tick

LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
STATIC = ROOT / "static"


def _setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handler = RotatingFileHandler(ROOT / "logs" / "desk.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    desk_log = logging.getLogger("desk")
    desk_log.setLevel(logging.INFO)
    if not desk_log.handlers:
        desk_log.addHandler(handler)
    # httpx logs full request URLs at INFO. Connect URLs carry the password.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _local(host_header: str | None) -> bool:
    if not host_header:
        return False
    host = urlparse("//" + host_header).hostname or ""
    return host in LOCAL_HOSTS or f"[{host}]" in LOCAL_HOSTS


COOKIE = "desk_session"
PUBLIC_PATHS = {"/login", "/api/login", "/api/logout", "/api/health"}


def _hostname(header: str | None) -> str:
    if not header:
        return ""
    return (urlparse("//" + header.strip()).hostname or "").lower()


class LoginIn(BaseModel):
    user: str = Field(max_length=100)
    password: str = Field(max_length=500)


def create_app(desk: Desk | None = None, settings: Settings | None = None) -> FastAPI:
    settings = settings or (desk.settings if desk is not None else load_settings())
    own_desk = desk is None
    allowed = LOCAL_HOSTS | set(settings.allowed_hosts)
    auth_on = bool(settings.login_user and settings.login_hash)
    sessions = Sessions()
    guard = LoginGuard()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        d = app.state.desk
        loop_task = None
        if own_desk:
            _setup_logging()
            d.add_log("OK", "", f"Desk started in {d.mode.upper()} mode. Orders OFF.")
            if d.mode == "live":
                asyncio.create_task(_connect_env_account(d))
                await d.odin_connect()
            loop_task = asyncio.create_task(d.run())
        yield
        if loop_task:
            loop_task.cancel()
        if d.adapter:
            await d.adapter.stop()
        if d.mt and own_desk:
            await d.mt.aclose()

    app = FastAPI(title="Desk", lifespan=lifespan, docs_url=None, redoc_url=None)
    if desk is None:
        mt = MTClient(settings.mt_base_url, settings.mt_api_key) if settings.mode == "live" else None
        desk = Desk(settings, mt=mt)
    app.state.desk = desk
    d = desk

    @app.middleware("http")
    async def gate(request: Request, call_next):
        # Refuse other sites' pages (and DNS rebinding): only known web addresses get in.
        host = _hostname(request.headers.get("host"))
        origin = request.headers.get("origin")
        if host not in allowed or (origin and (urlparse(origin).hostname or "") not in allowed):
            return JSONResponse({"detail": "local access only"}, status_code=403)
        path = request.url.path
        if auth_on and not _is_public(path, host) and not sessions.valid(request.cookies.get(COOKIE)):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "log in first"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def _is_public(path: str, host: str) -> bool:
        if path in PUBLIC_PATHS or path.startswith("/static/"):
            return True
        # ODIN posts ticks from this PC only.
        return path == "/api/odin/tick" and host in LOCAL_HOSTS

    def _client_ip(request: Request) -> str:
        # Behind the local HTTPS proxy every request comes from 127.0.0.1; the proxy adds the real address.
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded and request.client and request.client.host in LOCAL_HOSTS:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    @app.get("/api/health")
    async def health():
        return {"ok": True, "mode": d.mode, "odin_connected": d.odin_connected}

    @app.get("/login")
    async def login_page():
        return FileResponse(STATIC / "login.html")

    @app.post("/api/login")
    async def login(request: Request, body: LoginIn):
        if not auth_on:
            return JSONResponse({"ok": True})
        address = _client_ip(request)
        wait = guard.wait_seconds(address)
        if wait:
            return JSONResponse({"detail": f"Too many wrong tries. Wait {wait} seconds."}, status_code=429)
        ok = verify_password(body.password, settings.login_hash) and hmac.compare_digest(
            body.user.encode("utf-8"), settings.login_user.encode("utf-8"))
        if not ok:
            guard.failed(address)
            return JSONResponse({"detail": "Wrong user name or password"}, status_code=401)
        guard.succeeded(address)
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE, sessions.create(), max_age=SESSION_SECONDS, httponly=True,
                            samesite="strict", secure=settings.secure_cookies, path="/")
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        sessions.revoke(request.cookies.get(COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response

    @app.exception_handler(RequestValidationError)
    async def bad_input(_: Request, exc: RequestValidationError):
        # The default 422 body echoes the input (it could hold a password).
        fields = sorted({str(e["loc"][-1]) for e in exc.errors() if e.get("loc")})
        return JSONResponse({"detail": "Invalid value: " + ", ".join(fields)}, status_code=422)

    @app.exception_handler(DeskError)
    async def desk_error(_: Request, exc: DeskError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/state")
    async def state():
        return d.snapshot()

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        origin = sock.headers.get("origin")
        if _hostname(sock.headers.get("host")) not in allowed or (
                origin and (urlparse(origin).hostname or "") not in allowed):
            await sock.close(code=1008)
            return
        if auth_on and not sessions.valid(sock.cookies.get(COOKIE)):
            await sock.close(code=1008)
            return
        await sock.accept()
        try:
            while True:
                await sock.send_json(d.snapshot())
                await asyncio.sleep(d.interval_ms / 1000)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.get("/api/trades")
    async def trades(limit: int = 500):
        return d.trades_list(max(1, min(limit, 5000)))

    @app.get("/api/trades.csv")
    async def trades_csv():
        import csv, io, datetime as _dt
        from fastapi.responses import Response
        buf = io.StringIO()
        cols = ["time", "account", "symbol", "mt_symbol", "side", "qty", "price",
                "ticket", "state", "status", "error", "mode"]
        w = csv.writer(buf)
        w.writerow(cols)
        for r in reversed(d.trades_list(5000)):
            t = _dt.datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow([t] + [r.get(c, "") for c in cols[1:]])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=desk-trades.csv"})

    @app.get("/api/logs")
    async def logs(after: int = 0):
        return d.logs_after(after)

    @app.get("/api/settings")
    async def get_settings():
        return {"interval_ms": d.interval_ms, "mode": d.mode,
                "orders_on": d.orders_effective(),
                "connection": d.settings.connection_info()}

    class IntervalIn(BaseModel):
        interval_ms: int = Field(ge=250, le=5000)

    @app.post("/api/settings")
    async def post_settings(body: IntervalIn):
        d.set_interval(body.interval_ms)
        return {"interval_ms": d.interval_ms}

    class OrdersIn(BaseModel):
        enabled: bool

    @app.post("/api/orders")
    async def orders(body: OrdersIn):
        d.set_orders(body.enabled)
        return {"orders_on": d.orders_effective()}

    # ---- ODIN ----------------------------------------------------------
    @app.post("/api/odin/connect")
    async def odin_connect():
        await d.odin_connect()
        return {"ok": True}

    @app.post("/api/odin/disconnect")
    async def odin_disconnect():
        await d.odin_disconnect()
        return {"ok": True}

    @app.get("/api/odin/symbols")
    async def odin_symbols():
        return d.odin_symbols()

    @app.get("/api/odin/symbol-months")
    async def odin_symbol_months():
        """Which expiry each watched ODIN symbol's token in config.json belongs to,
        e.g. {"ABB": "DEC26"}. Symbols whose token is not a futures token are left out."""
        table = futures()
        out: dict[str, str] = {}
        for sym, tok in (getattr(d, "token_map", {}) or {}).items():
            for code, t in table.get(sym, {}).items():
                if t == str(tok):
                    out[sym] = code
                    break
        return out

    @app.post("/api/odin/tick")
    async def odin_tick(request: Request):
        """Webhook target for OdinServer (ticks pushed as JSON)."""
        if not request.client or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403, "local access only")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "JSON expected")
        by_token = {v: k for k, v in d.token_map.items()}
        count = 0
        for raw in data if isinstance(data, list) else [data]:
            tick = normalize_tick(raw, by_token, d.token_map)
            if tick:
                d.on_odin_tick(tick)
                count += 1
        if count and not d.odin_connected:
            d._odin_status(True, "receiving webhook ticks")
        return {"accepted": count}

    # ---- MT5 accounts --------------------------------------------------
    class AccountIn(BaseModel):
        name: str = Field(default="", max_length=60)
        login: str = Field(max_length=20)
        password: str = Field(max_length=200)
        server: str = Field(max_length=120)
        investor: bool = False
        proxy_host: str = Field(default="", max_length=255)
        proxy_port: int = Field(default=0, ge=0, le=65535)
        proxy_user: str = Field(default="", max_length=120)
        proxy_password: str = Field(default="", max_length=200)

    @app.get("/api/accounts")
    async def accounts():
        return [a.public() for a in d.accounts.values()]

    @app.post("/api/accounts")
    async def add_account(body: AccountIn):
        # The password is used for the connect call and then dropped. It is
        # not stored, not logged and not returned.
        proxy = None
        if body.proxy_host.strip():
            proxy = {"host": body.proxy_host, "port": body.proxy_port,
                     "user": body.proxy_user, "password": body.proxy_password}
        acct = await d.add_account(body.name, body.login, body.password,
                                   body.server, body.investor, proxy=proxy)
        return acct.public()

    @app.delete("/api/accounts/{account_id}")
    async def remove_account(account_id: str):
        counts = await d.remove_account(account_id)
        return {"ok": True, **counts}

    class CooldownIn(BaseModel):
        cooldown_s: int

    @app.patch("/api/accounts/{account_id}")
    async def patch_account(account_id: str, body: CooldownIn):
        d.set_cooldown(account_id, body.cooldown_s)
        return d.accounts[account_id].public()

    @app.get("/api/accounts/{account_id}/symbols")
    async def account_symbols(account_id: str):
        return await d.account_symbols(account_id)

    # ---- watchlist -----------------------------------------------------
    class WatchIn(BaseModel):
        odin_symbols: list[str] = Field(max_length=500)
        account_id: str
        mt_symbol: str = Field(default="", max_length=64)
        expiry: str = Field(default="", max_length=3)

    @app.post("/api/watch")
    async def add_watch(body: WatchIn):
        added, missing = d.add_pairs(body.odin_symbols, body.account_id, body.mt_symbol, body.expiry)
        return {"added": len(added), "missing": missing, "expiry": d.settings.expiry}

    @app.get("/api/expiry")
    async def expiry():
        return {"expiry": d.settings.expiry}

    futures_cache: dict = {}

    def futures() -> dict:
        if "table" not in futures_cache:
            folder = d.settings.odin_data_dir
            futures_cache["table"] = load_futures(Path(folder) / "instruments.json") if folder else {}
        return futures_cache["table"]

    @app.get("/api/expiry-tokens")
    async def expiry_tokens(symbol: str = ""):
        """ODIN futures tokens for every expiry month of a symbol, plus the front month
        (DESK_EXPIRY) that Desk should use today. Read from ODIN's instruments.json."""
        sym = symbol.strip().upper()
        if not sym or len(sym) > 40:
            raise HTTPException(400, "symbol required")
        table = futures()
        return {"symbol": sym, "expiry": d.settings.expiry,
                "front": front_month(table, sym, d.settings.expiry, date.today()),
                "months": months(table, sym)}

    class WatchPatch(BaseModel):
        spread_pct: float | None = None
        qty: float | None = None
        minutes: float | None = None

    @app.patch("/api/watch/{pair_id}")
    async def patch_watch(pair_id: str, body: WatchPatch):
        d.update_pair(pair_id, body.spread_pct, body.qty, body.minutes)
        return {"ok": True}

    class AutoIn(BaseModel):
        auto: bool

    class CloseIn(BaseModel):
        volume: float = Field(default=0, ge=0, le=1e6)

    @app.patch("/api/accounts/{account_id}/auto")
    async def account_auto(account_id: str, body: AutoIn):
        d.set_account_auto(account_id, body.auto)
        return d.accounts[account_id].public()

    @app.get("/api/accounts/{account_id}/positions")
    async def account_positions(account_id: str):
        return {"positions": await d.positions(account_id)}

    @app.post("/api/accounts/{account_id}/positions/{ticket}/close")
    async def account_close(account_id: str, ticket: int, body: CloseIn):
        return await d.close_position(account_id, ticket, body.volume)

    class ReconnectIn(BaseModel):
        password: str = Field(min_length=1, max_length=256)
        proxy_host: str = Field(default="", max_length=255)
        proxy_port: int = Field(default=0, ge=0, le=65535)
        proxy_user: str = Field(default="", max_length=128)
        proxy_password: str = Field(default="", max_length=256)

    @app.post("/api/accounts/{account_id}/reconnect")
    async def account_reconnect(account_id: str, body: ReconnectIn):
        proxy = None
        if body.proxy_host:
            proxy = {"host": body.proxy_host, "port": body.proxy_port,
                     "user": body.proxy_user, "password": body.proxy_password}
        acct = await d.reconnect_account(account_id, body.password, proxy)
        return acct.public()

    @app.get("/api/accounts/{account_id}/holdings")
    async def account_holdings(account_id: str):
        return {"holdings": await d.holdings(account_id)}

    @app.delete("/api/watch")
    async def delete_all_watch():
        return {"ok": True, "removed": d.remove_all_pairs()}

    @app.delete("/api/watch/{pair_id}")
    async def delete_watch(pair_id: str):
        d.remove_pair(pair_id)
        return {"ok": True}

    return app


async def _connect_env_account(d: Desk) -> None:
    s = d.settings
    if not (s.mt_login and s.mt_password and s.mt_server):
        d.add_log("WARN", "", "No MT account in .env (MT_LOGIN / MT_PASSWORD / MT_SERVER). "
                              "Add one under Manage MT5 Accounts.")
        return
    try:
        await d.add_account("MT5 (.env)", s.mt_login, s.mt_password, s.mt_server,
                            s.mt_investor, account_id="env")
    except DeskError:
        pass                                   # already logged, without secrets


app = create_app()
