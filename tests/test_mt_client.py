import asyncio

import httpx
import pytest

from desk.mt_client import MTClient, MTError, fill_confirmed

SECRET = "s3cret-Pass!"


def make(handler, api_key="key123"):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return MTClient("https://mt.test", api_key, http=http)


def run(coro):
    return asyncio.run(coro)


def test_connect_ex_returns_token_and_sends_api_key():
    seen = {}

    def handler(req: httpx.Request):
        seen["path"], seen["params"], seen["key"] = req.url.path, dict(req.url.params), req.headers.get("ApiKey")
        return httpx.Response(200, text="tok-abc")

    token = run(make(handler).connect_ex("12345", SECRET, "Broker-Live"))
    assert token == "tok-abc"
    assert seen["path"] == "/ConnectEx"
    assert {k: v for k, v in seen["params"].items() if k != "id"} == {
        "user": "12345", "password": SECRET, "server": "Broker-Live"}
    assert len(seen["params"]["id"]) == 32                  # session id sent explicitly
    assert seen["key"] == "key123"


def test_connect_with_host_and_port():
    def handler(req):
        assert req.url.path == "/Connect"
        assert req.url.params["host"] == "1.2.3.4" and req.url.params["port"] == "443"
        return httpx.Response(200, json="tok-json")

    assert run(make(handler).connect("1", SECRET, "1.2.3.4", 443)) == "tok-json"


def test_exception_result_201_raises():
    def handler(req):
        return httpx.Response(201, json={"message": "Invalid account", "code": 6})

    with pytest.raises(MTError) as err:
        run(make(handler).connect_ex("1", SECRET, "X"))
    assert "Invalid account" in str(err.value) and SECRET not in str(err.value)


def test_exception_result_with_200_also_raises():
    def handler(req):
        return httpx.Response(200, json={"message": "No money", "code": 10019, "stackTrace": ""})

    with pytest.raises(MTError, match="No money"):
        run(make(handler).order_send("tok", "ABBDEC", "SELL", 1, price=100))


def test_network_error_does_not_leak_password():
    def handler(req):
        raise httpx.ConnectError("boom", request=req)

    with pytest.raises(MTError) as err:
        run(make(handler).connect_ex("1", SECRET, "X"))
    assert SECRET not in str(err.value) and SECRET not in repr(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__


def test_account_summary_and_quote():
    def handler(req):
        assert req.url.params["id"] == "tok"
        if req.url.path == "/AccountSummary":
            return httpx.Response(200, json={"balance": 1000.5, "equity": 990.0, "currency": "INR"})
        return httpx.Response(200, json={"symbol": "ABBDEC", "bid": 7489.0, "ask": 7495.0})

    c = make(handler)
    assert run(c.account_summary("tok"))["currency"] == "INR"
    assert run(c.get_quote("tok", "ABBDEC"))["bid"] == 7489.0


def test_get_quote_many_repeats_symbols_param():
    def handler(req):
        assert req.url.params.get_list("symbols") == ["A", "B"]
        return httpx.Response(200, json=[{"symbol": "A", "bid": 1, "ask": 2},
                                         {"symbol": "B", "bid": 3, "ask": 4}])

    assert len(run(make(handler).get_quote_many("tok", ["A", "B"]))) == 2


def test_order_send_uses_safe_endpoint_and_operation_numbers():
    calls = []

    def handler(req):
        calls.append((req.url.path, dict(req.url.params)))
        return httpx.Response(200, json={"ticket": 77, "openPrice": 7489.0, "state": 4})

    c = make(handler)
    order = run(c.order_send("tok", "ABBDEC", "SELL", 310, price=7489.0))
    run(c.order_send("tok", "ABBDEC", "BUY", 1))
    assert order["ticket"] == 77
    assert calls[0][0] == "/OrderSendSafe"
    assert calls[0][1]["operation"] == "1" and calls[0][1]["volume"] == "310"
    assert calls[1][1]["operation"] == "0"


def test_order_send_rejects_unknown_side():
    with pytest.raises(MTError):
        run(make(lambda r: httpx.Response(200, json={})).order_send("tok", "X", "HOLD", 1))


def test_fill_confirmed():
    assert fill_confirmed({"ticket": 5, "state": 4})
    assert fill_confirmed({"ticket": 5})
    assert not fill_confirmed({"ticket": 0, "state": 4})
    assert not fill_confirmed({"ticket": 5, "state": 5})     # rejected
    assert not fill_confirmed("oops")


def test_connect_ex_proxy_sends_proxy_and_socks5_default():
    seen = {}

    def handler(req):
        seen["path"], seen["params"] = req.url.path, dict(req.url.params)
        return httpx.Response(200, text="tok-proxy")

    token = run(make(handler).connect_ex_proxy("70488", SECRET, "MoneyplantFX-Server",
                                               "10.0.0.5", 1080, "pu", "pp"))
    assert token == "tok-proxy" and seen["path"] == "/ConnectProxyEx"
    assert seen["params"]["proxyHost"] == "10.0.0.5" and seen["params"]["proxyPort"] == "1080"
    assert seen["params"]["proxyType"] == "3"                  # SOCKS5
    assert seen["params"]["proxyUser"] == "pu" and seen["params"]["proxyPassword"] == "pp"
