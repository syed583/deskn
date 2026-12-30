"""Client for the MT API (mt5rest bridge, Swagger v2026.12.20).

Facts taken from the Swagger document:
- GET /ConnectEx (user, password, server) or GET /Connect (user, password,
  host, port) returns a plain-string token. Every later call passes it as `id`.
- The API key, when the service needs one, goes in the `ApiKey` request header.
- Errors come back as an ExceptionResult object ({message, code, ...}) with
  HTTP status 201 by default.
- `operation` enum: 0-8, 100, 101. The Swagger lists the names in order as
  "Buy, Sell, BuyLimit, SellLimit, BuyStop, SellStop", so 0 = Buy, 1 = Sell.
- OrderSendSafe and OrderSendTask have identical parameters and no description
  that tells them apart. Desk uses the Safe variant (see README).

The account password travels only in the connect request. It is never logged,
and network errors are re-raised without the request URL.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import httpx

OP_BUY = 0
OP_SELL = 1
OPERATIONS = {"BUY": OP_BUY, "SELL": OP_SELL}

# Standard MT5 order states. Canceled, Rejected and Expired are not fills.
_NOT_FILLED_STATES = {2, 5, 6}


class MTError(Exception):
    """kind: "timeout" (no answer in time), "gateway" (HTTP 502/503/504),
    "network" (could not reach the bridge), "bridge" (the bridge answered with an error,
    or any other HTTP status). status is the HTTP status when there was one."""
    def __init__(self, message: str, code: Any = None, kind: str = "bridge",
                 status: int | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.kind = kind
        self.status = status

    def __str__(self) -> str:
        return f"{self.message} (code {self.code})" if self.code not in (None, "") else self.message


def _session_id() -> str:
    """Random session token for one connect call (the MT API returns it as the
    `id` to use on later calls)."""
    return uuid.uuid4().hex


def _is_exception_result(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and "message" in data
        and "code" in data
        and not ({"ticket", "bid", "balance"} & set(data))
    )


def fill_confirmed(order: Any) -> bool:
    """True when the MT response is an order the server accepted and did not
    cancel, reject or expire."""
    if not isinstance(order, dict):
        return False
    try:
        ticket = int(order.get("ticket") or 0)
    except (TypeError, ValueError):
        return False
    return ticket > 0 and order.get("state") not in _NOT_FILLED_STATES


class MTClient:
    def __init__(self, base_url: str, api_key: str = "",
                 http: httpx.AsyncClient | None = None, timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._http = http or httpx.AsyncClient(timeout=timeout)
        self._owns_http = http is None

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _get(self, path: str, params: dict, timeout: float | None = None) -> Any:
        headers = {"ApiKey": self._api_key} if self._api_key else {}
        params = {k: v for k, v in params.items() if v is not None}
        try:
            kwargs = {"params": params, "headers": headers}
            if timeout is not None:
                kwargs["timeout"] = timeout
            resp = await self._http.get(self.base_url + path, **kwargs)
        except httpx.TimeoutException as exc:
            raise MTError(f"network error calling {path}: {type(exc).__name__}",
                          kind="timeout") from None
        except httpx.HTTPError as exc:
            # `from None`: the original exception carries the URL (with the
            # password on connect calls). Keep only the error type.
            raise MTError(f"network error calling {path}: {type(exc).__name__}",
                          kind="network") from None
        text = resp.text
        try:
            data = json.loads(text)
        except ValueError:
            data = text.strip()
        if resp.status_code == 201 or _is_exception_result(data):
            if isinstance(data, dict):
                raise MTError(str(data.get("message") or "MT API error"), data.get("code"))
            raise MTError(str(data) or "MT API error")
        if resp.status_code != 200:
            if resp.status_code in (502, 503, 504):
                raise MTError(f"HTTP {resp.status_code} from {path}", kind="gateway",
                              status=resp.status_code)
            hint = " (MT API key missing or wrong: check MT_API_KEY in .env, then restart Desk)" \
                if resp.status_code == 401 else ""
            raise MTError(f"HTTP {resp.status_code} from {path}{hint}", status=resp.status_code)
        return data

    # ---- session -------------------------------------------------------
    async def connect_ex(self, user: str | int, password: str, server: str) -> str:
        # The live server rejects a connect without an `id` (NULL_ARGUMENT),
        # although the Swagger lists it as optional. Send one explicitly.
        token = await self._get("/ConnectEx", {"user": user, "password": password,
                                               "server": server, "id": _session_id()},
                                timeout=90)
        return self._token(token)

    async def connect_ex_proxy(self, user: str | int, password: str, server: str,
                               proxy_host: str, proxy_port: int,
                               proxy_user: str = "", proxy_password: str = "",
                               proxy_type: int = 3) -> str:
        """GET /ConnectProxyEx. proxy_type 3 = SOCKS5 (the Swagger default)."""
        params = {"user": user, "password": password, "server": server,
                  "proxyHost": proxy_host, "proxyPort": proxy_port,
                  "proxyType": proxy_type, "id": _session_id()}
        if proxy_user:
            params["proxyUser"] = proxy_user
        if proxy_password:
            params["proxyPassword"] = proxy_password
        token = await self._get("/ConnectProxyEx", params, timeout=90)
        return self._token(token)

    async def connect(self, user: str | int, password: str, host: str, port: int) -> str:
        token = await self._get("/Connect", {"user": user, "password": password,
                                             "host": host, "port": port,
                                             "id": _session_id()}, timeout=60)
        return self._token(token)

    @staticmethod
    def _token(token: Any) -> str:
        if not isinstance(token, str) or not token.strip():
            raise MTError("connect returned no token")
        return token.strip().strip('"')

    async def disconnect(self, token: str) -> Any:
        return await self._get("/Disconnect", {"id": token})

    # ---- read-only -----------------------------------------------------
    async def account_summary(self, token: str) -> dict:
        return await self._get("/AccountSummary", {"id": token})

    async def opened_orders(self, token: str) -> list[dict]:
        """Read-only: the account's open positions (one dict per position)."""
        data = await self._get("/OpenedOrders", {"id": token})
        if isinstance(data, dict):
            data = data.get("orders") or data.get("positions") or []
        return [r for r in (data or []) if isinstance(r, dict)]

    async def get_quote(self, token: str, symbol: str) -> dict:
        return await self._get("/GetQuote", {"id": token, "symbol": symbol})

    async def get_quote_many(self, token: str, symbols: list[str],
                             timeout: float | None = None) -> list[dict]:
        data = await self._get("/GetQuoteMany", {"id": token, "symbols": list(symbols)},
                               timeout=timeout)
        return data if isinstance(data, list) else []

    async def symbol_list(self, token: str) -> list[str]:
        data = await self._get("/SymbolList", {"id": token}, timeout=60)
        return [str(s) for s in data] if isinstance(data, list) else []

    # ---- trading -------------------------------------------------------
    async def order_send(self, token: str, symbol: str, side: str, volume: float,
                         price: float = 0, slippage: int = 0, stoploss: float = 0,
                         takeprofit: float = 0, comment: str = "Desk") -> dict:
        """GET /OrderSendSafe. Raises MTError on any non-empty error."""
        if side not in OPERATIONS:
            raise MTError(f"unsupported side {side!r}")
        data = await self._get("/OrderSendSafe", {
            "id": token, "symbol": symbol, "operation": OPERATIONS[side],
            "volume": volume, "price": price, "slippage": slippage,
            "stoploss": stoploss, "takeprofit": takeprofit, "comment": comment,
        })
        if not isinstance(data, dict):
            raise MTError("unexpected order response")
        return data

    async def order_close(self, token: str, ticket: int, lots: float = 0,
                          price: float = 0, slippage: int = 0) -> dict:
        return await self._get("/OrderCloseSafe", {"id": token, "ticket": ticket,
                                                   "lots": lots, "price": price,
                                                   "slippage": slippage})

    async def order_modify(self, token: str, ticket: int, stoploss: float = 0,
                           takeprofit: float = 0) -> dict:
        return await self._get("/OrderModifySafe", {"id": token, "ticket": ticket,
                                                    "stoploss": stoploss,
                                                    "takeprofit": takeprofit})
