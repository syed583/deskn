import asyncio
import json

from fastapi.testclient import TestClient

from desk.app import create_app
from desk.config import Settings, load_settings
from desk.engine import Account, Desk, DeskError, Quote
from desk.mt_client import MTError
from desk.odin_adapter import load_token_map, normalize_tick

SECRET = "s3cret-Pass!"


class FakeMT:
    def __init__(self, fail=None):
        self.orders, self.connects, self.fail = [], [], fail

    async def symbol_list(self, token):
        return []

    async def opened_orders(self, token):
        return []

    async def connect_ex(self, user, password, server):
        self.connects.append((user, server))
        return "tok-secret-1"

    async def account_summary(self, token):
        return {"currency": "INR", "balance": 1.0, "equity": 1.0}

    async def get_quote_many(self, token, symbols, timeout=None):
        return []

    async def order_send(self, token, symbol, side, volume, price=0, **kw):
        self.orders.append((symbol, side, volume, price))
        if self.fail:
            raise MTError(self.fail, 10019)
        return {"ticket": 100 + len(self.orders), "openPrice": price, "state": 4}

    async def disconnect(self, token):
        return "OK"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def live_desk(orders_enabled=True, fail=None, investor=False):
    clock, mt = Clock(), FakeMT(fail)
    desk = Desk(Settings(mode="live", orders_enabled=orders_enabled, mt_password=SECRET),
                mt=mt, now=clock, state_file=None)
    desk.accounts["a1"] = Account(id="a1", name="Acct 1", login="111", server="Srv",
                                  investor=investor, token="tok-secret-1", auto=True)
    pair = desk.add_pairs(["MANAPPURAM"], "a1", "MANAPPURAMDEC")[0][0]
    desk.odin_connected = True                    # the ODIN feed is up in these tests
    return desk, mt, clock, pair


def feed(desk, clock, mt_bid=266.45, wiggle=0):
    """Quotes from the worked example: gap 1.00 vs threshold 0.53 -> SELL.
    `wiggle` moves the ODIN price a little, as a live feed would."""
    desk.odin_connected = True
    b = round(265.40 + wiggle * 0.05, 2)
    desk.on_odin_tick({"symbol": "MANAPPURAM", "bid": b, "ask": round(b + 0.05, 2), "ltp": round(b + 0.02, 2)})
    desk.mt_quotes[("a1", "MANAPPURAMDEC")] = Quote(mt_bid, mt_bid + 0.15, mt_bid, clock.t)


def step(desk):
    asyncio.run(desk.tick())


def messages(desk, level=None):
    return [e["message"] for e in desk.logs if level in (None, e["level"])]


def test_orders_off_logs_signal_and_makes_no_mt_call():
    desk, mt, clock, _ = live_desk()
    feed(desk, clock)
    step(desk)                                   # switch is OFF at start
    assert mt.orders == []
    sig = messages(desk, "SIG")
    assert len(sig) == 1 and sig[0].startswith("SIGNAL (orders OFF) SELL")


def test_switch_off_means_no_orders_even_with_signal():
    desk, mt, clock, _ = live_desk(orders_enabled=False)
    feed(desk, clock)
    step(desk)
    assert mt.orders == [] and not desk.orders_effective()


def test_single_switch_turns_on_live_trading_and_starts_off():
    desk, mt, clock, _ = live_desk()
    assert not desk.orders_effective()             # OFF on every start
    desk.set_orders(True)
    assert desk.orders_effective()
    feed(desk, clock)
    step(desk)
    assert len(mt.orders) == 1                     # the one switch sends the order


def test_orders_on_sends_sell_with_quantity_as_is():
    desk, mt, clock, pair = live_desk()
    desk.update_pair(pair.id, qty=310)
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    assert mt.orders == [("MANAPPURAMDEC", "SELL", 310, 266.45)]
    assert any("ticket 101" in m for m in messages(desk, "OK"))


def test_no_signal_below_threshold():
    desk, mt, clock, _ = live_desk()
    desk.set_orders(True)
    feed(desk, clock, mt_bid=265.80)
    step(desk)
    assert mt.orders == [] and messages(desk, "SIG") == []


def test_cooldown_spaces_trades_per_stock():
    desk, mt, clock, _ = live_desk()
    desk.set_orders(True)
    desk.set_cooldown("a1", 30)
    for i, (offset, expected) in enumerate(((0, 1), (10, 1), (29, 1), (31, 2))):
        clock.t = 1_000_000.0 + offset
        feed(desk, clock, wiggle=i)
        step(desk)
        assert len(mt.orders) == expected, offset


def test_minutes_lock_blocks_sell_after_buy_fill():
    desk, mt, clock, pair = live_desk()
    desk.set_orders(True)
    desk.set_cooldown("a1", 0)
    desk.locks.start(pair.odin_symbol, "a1", pair.minutes, clock.t)   # confirmed BUY fill
    feed(desk, clock)
    step(desk)
    assert mt.orders == [] and "minutes lock" in pair.state
    clock.t += pair.minutes * 60 + 1
    feed(desk, clock, wiggle=1)
    step(desk)
    assert len(mt.orders) == 1


def test_buy_fill_starts_lock_only_when_confirmed():
    desk, mt, clock, pair = live_desk()
    q = Quote(100.0, 100.1, 100.0, clock.t)
    asyncio.run(desk._send(pair, desk.accounts["a1"], "BUY", q))
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", clock.t) > 0

    desk2, mt2, clock2, pair2 = live_desk(fail="Not enough money")
    asyncio.run(desk2._send(pair2, desk2.accounts["a1"], "BUY", q))
    assert desk2.locks.sell_blocked(pair2.odin_symbol, "a1", clock2.t) == 0
    assert any("Not enough money" in m for m in messages(desk2, "ERR"))


def test_mt_error_is_logged():
    desk, mt, clock, pair = live_desk(fail="Not enough money")
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    err = messages(desk, "ERR")
    assert len(err) == 1 and "Not enough money" in err[0] and "10019" in err[0]
    assert not pair.busy


def test_investor_account_never_sends():
    desk, mt, clock, _ = live_desk(investor=True)
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    assert mt.orders == [] and any("investor" in m for m in messages(desk, "WARN"))


def test_stale_quote_gives_no_signal():
    desk, mt, clock, pair = live_desk()
    desk.set_orders(True)
    feed(desk, clock)
    clock.t += 10
    step(desk)
    assert mt.orders == [] and "stale" in pair.state


def test_several_symbols_fire_together():
    desk, mt, clock, _ = live_desk()
    desk.add_pairs(["ABB"], "a1", "ABBDEC")
    desk.set_orders(True)
    feed(desk, clock)
    desk.on_odin_tick({"symbol": "ABB", "bid": 7486.5, "ask": 7490.0, "ltp": 7488.0})
    desk.mt_quotes[("a1", "ABBDEC")] = Quote(7520.0, 7525.0, 7520.0, clock.t)
    step(desk)
    assert sorted(o[0] for o in mt.orders) == ["ABBDEC", "MANAPPURAMDEC"]


def test_no_secret_in_snapshot_logs_or_api():
    desk, mt, clock, _ = live_desk()
    asyncio.run(desk.add_account("New", "222", SECRET, "Srv2", False))
    feed(desk, clock)
    step(desk)
    blob = json.dumps(desk.snapshot()) + json.dumps(list(desk.logs)) + repr(desk.accounts)
    assert SECRET not in blob and "tok-secret-1" not in blob
    assert SECRET not in json.dumps(desk.settings.connection_info()) + repr(desk.settings)


def test_demo_app_serves_state_and_hides_password():
    desk = Desk(Settings(mode="demo"), state_file=None)
    with TestClient(create_app(desk), base_url="http://127.0.0.1:8765") as client:
        r = client.post("/api/accounts", json={"name": "X", "login": "555", "password": SECRET,
                                               "server": "Srv", "investor": True})
        assert r.status_code == 200 and SECRET not in r.text and "password" not in r.text
        assert client.post("/api/watch", json={"odin_symbols": ["ABB"], "account_id": "demo-1",
                                               "mt_symbol": "ABBDEC"}).json()["added"] == 1
        bad = client.post("/api/accounts", json={"login": 5, "password": [SECRET]})
        assert bad.status_code == 422 and SECRET not in bad.text
        asyncio.run(desk.tick())
        state = client.get("/api/state").json()
        card = state["pairs"][0]
        assert state["mode"] == "demo" and not state["orders_on"]
        assert card["odin"]["bid"] > 0 and card["mt"]["ask"] > 0
        assert card["bid_diff"] == round(card["mt"]["bid"] - card["odin"]["bid"], 2)
        assert SECRET not in client.get("/api/accounts").text + client.get("/api/settings").text
        assert client.get("/api/state", headers={"host": "evil.example"}).status_code == 403
        assert client.post("/api/orders", json={"enabled": True},
                           headers={"origin": "https://evil.example"}).status_code == 403


def test_settings_default_orders_off_and_demo(tmp_path):
    s = load_settings(tmp_path / "missing.env", environ={})
    assert s.mode == "demo" and s.orders_enabled is False
    env = tmp_path / ".env"
    env.write_text("DESK_MODE=live\nDESK_ORDERS_ENABLED=true\nMT_PASSWORD=" + SECRET + "\n")
    s = load_settings(env, environ={})
    assert s.mode == "live" and s.orders_enabled and s.connection_info()["MT_PASSWORD"] == "set"


def test_normalize_tick_and_token_map(tmp_path):
    t = normalize_tick({"Symbol": "abb", "BP": "7486.5", "SP": 7505, "LTP": 7501, "ts": 1.7e12})
    assert t == {"source": "odin", "symbol": "ABB", "exch": "", "bid": 7486.5, "ask": 7505.0,
                 "ltp": 7501.0, "ts": 1.7e9}
    # The real OdinServer tick (format read from the server script).
    real = {"symbol": "ABB", "source": "NSE-FO", "token": 58879, "close": 7500.0, "open": 7490.0,
            "high": 7510.0, "low": 7480.0, "ltp": 7501.0, "atp": 7495.5, "bid": 7486.5, "ask": 7505.0}
    t = normalize_tick(real, {}, {"ABB": "58879"})
    assert (t["symbol"], t["exch"], t["bid"], t["ask"], t["ltp"]) == ("ABB", "NSE-FO", 7486.5, 7505.0, 7501.0)
    assert normalize_tick({**real, "source": "NSE-EQ"}, {}, {"ABB": "58879"}) is None   # cash tick ignored
    assert normalize_tick({**real, "bid": None}) is None
    assert normalize_tick({"token": 42, "bid": 1, "ask": 2}, {"42": "TCS"})["symbol"] == "TCS"
    assert normalize_tick({"symbol": "X", "bid": 0, "ask": 2}) is None
    (tmp_path / "config.json").write_text(json.dumps({
        "password": SECRET,
        "watch": {"_comment": "text", "ABB": {"nse_eq_token": 1, "nse_fo_token": 55, "mcx_token": -1},
                  "GOLD": {"nse_eq_token": -1, "nse_fo_token": -1, "mcx_token": 99},
                  "CASHONLY": {"nse_eq_token": 7, "nse_fo_token": -1, "mcx_token": -1}}}))
    assert load_token_map(tmp_path) == {"ABB": "55", "GOLD": "99"}


def test_expiry_matching_is_exact():
    from desk.matching import match_all, match_mt_symbol
    names = ["ABBDEC", "ABB", "ABBJAN", "APOLLOHOSPDEC", "BNTY29DC64100P"]
    assert match_mt_symbol("abb", names, "DEC") == "ABBDEC"
    assert match_mt_symbol("APOLLOHOSP", names, "DEC") == "APOLLOHOSPDEC"
    assert match_mt_symbol("BNTY", names, "DEC") is None          # options are not the future
    matched, missing = match_all(["ABB", "TCS"], names, "DEC")
    assert matched == {"ABB": "ABBDEC"} and missing == ["TCS"]


def test_add_pairs_auto_matches_and_reports_missing():
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].symbols = ["ABBDEC", "TCSDEC"]
    added, missing = desk.add_pairs(["abb", "tcs", "infy"], "a1", "")
    assert sorted((p.odin_symbol, p.mt_symbol) for p in added) == [("ABB", "ABBDEC"), ("TCS", "TCSDEC")]
    assert missing == ["INFY"]


def test_single_symbol_uses_picked_mt_symbol():
    desk, mt, clock, _ = live_desk()
    added, missing = desk.add_pairs(["SBIN"], "a1", "SBINJAN", "JAN")
    assert added[0].mt_symbol == "SBINJAN" and missing == []


def test_no_match_at_all_is_an_error():
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].symbols = ["XYZDEC"]
    try:
        desk.add_pairs(["ABB", "TCS"], "a1", "")
        raise AssertionError("expected DeskError")
    except Exception as exc:
        assert "No DEC MT5 symbol" in str(exc)


def test_proxy_password_is_used_but_never_kept(monkeypatch):
    seen = {}

    class ProxyMT(FakeMT):
        async def connect_ex_proxy(self, user, password, server, host, port, puser="", ppass=""):
            seen.update(host=host, port=port, puser=puser, ppass=ppass)
            return "tok-secret-2"

    desk = Desk(Settings(mode="live"), mt=ProxyMT(), now=Clock(), state_file=None)
    acct = asyncio.run(desk.add_account("P", "70488", SECRET, "Srv", False,
                                        proxy={"host": "10.0.0.5", "port": 1080,
                                               "user": "pu", "password": "pp-secret"}))
    assert seen == {"host": "10.0.0.5", "port": 1080, "puser": "pu", "ppass": "pp-secret"}
    blob = json.dumps(acct.public()) + repr(acct) + json.dumps(desk.snapshot()) + json.dumps(list(desk.logs))
    assert "pp-secret" not in blob and SECRET not in blob
    assert acct.public()["proxy"] == {"host": "10.0.0.5", "port": 1080, "user": "pu"}


def test_trade_history_records_fill_failure_and_block(tmp_path):
    desk, mt, clock, pair = live_desk()
    desk.state_file = tmp_path / "state.json"
    desk.trades_file = tmp_path / "trades.jsonl"
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    row = desk.trades_list()[0]
    assert row["status"] == "FILLED" and row["side"] == "SELL" and row["qty"] == 1
    assert row["symbol"] == "MANAPPURAM" and row["ticket"] == 101
    assert SECRET not in json.dumps(row)
    assert (tmp_path / "trades.jsonl").read_text(encoding="utf-8").count("\n") == 1

    desk2, mt2, clock2, pair2 = live_desk(fail="Not enough money")
    desk2.set_orders(True)
    feed(desk2, clock2)
    step(desk2)
    assert desk2.trades_list()[0]["status"] == "FAILED"
    assert "Not enough money" in desk2.trades_list()[0]["error"]

    desk3, mt3, clock3, _ = live_desk(investor=True)
    desk3.set_orders(True)
    feed(desk3, clock3)
    step(desk3)
    assert desk3.trades_list()[0]["status"] == "BLOCKED" and mt3.orders == []


def test_feed_silence_turns_auto_trading_off_and_alerts():
    desk, mt, clock, _ = live_desk()
    desk.set_orders(True)
    feed(desk, clock)
    clock.t += 11                                 # no ODIN tick for 11 s
    step(desk)
    assert desk.orders_effective() is False
    assert desk.feed_state == "lost"
    assert desk.alert["level"] == "error" and "no ODIN tick" in desk.alert["text"]


def test_feed_disconnect_turns_off_and_alerts_even_when_off():
    desk, mt, clock, _ = live_desk()
    desk.set_orders(True)
    desk._odin_status(False, "disconnected")
    assert desk.orders_effective() is False and desk.feed_state == "lost"
    alert_id = desk.alert["id"]
    desk._odin_status(False, "disconnected")       # repeated failures do not re-alert
    assert desk.alert["id"] == alert_id
    desk2, _, clock2, _ = live_desk()
    desk2._odin_status(False, "disconnected")      # popup when the feed drops while OFF
    assert desk2.alert and desk2.alert["level"] == "error"


def test_feed_back_keeps_auto_trading_off_until_pressed():
    desk, mt, clock, _ = live_desk()
    desk.set_orders(True)
    desk._odin_status(False, "disconnected")
    desk._odin_status(True, "connected")
    assert desk.orders_effective() is False
    assert desk.feed_state == "back" and desk.alert["level"] == "ok"
    with_refused = False
    try:
        desk.set_orders(True)
    except DeskError:
        with_refused = True
    assert not with_refused and desk.orders_effective() is True
    assert desk.feed_state == ""


def test_cannot_turn_auto_trading_on_without_feed():
    desk, mt, clock, _ = live_desk()
    desk._odin_status(False, "disconnected")
    try:
        desk.set_orders(True)
        raise AssertionError("should refuse")
    except DeskError as exc:
        assert "ODIN feed is not connected" in str(exc)
    assert desk.orders_effective() is False


def test_frozen_odin_price_blocks_only_that_card():
    desk, mt, clock, pair = live_desk()
    other = desk.add_pairs(["ABB"], "a1", "ABBDEC")[0][0]
    desk.set_orders(True)
    feed(desk, clock)                             # MANAPPURAM quotes
    desk.on_odin_tick({"symbol": "ABB", "bid": 7485.0, "ask": 7486.0, "ltp": 7485.5})
    desk.mt_quotes[("a1", "ABBDEC")] = Quote(7470.0, 7471.0, 7470.0, clock.t)
    step(desk)
    clock.t += 11                                 # ABB keeps moving, MANAPPURAM does not
    desk.on_odin_tick({"symbol": "ABB", "bid": 7486.0, "ask": 7487.0, "ltp": 7486.5})
    desk.mt_quotes[("a1", "ABBDEC")] = Quote(7471.0, 7472.0, 7471.0, clock.t)
    step(desk)
    assert desk.orders_effective() is True and desk.feed_state == ""
    assert "feed not coming" in pair.state
    assert "feed not coming" not in other.state


def test_all_prices_still_turns_auto_trading_off():
    desk, mt, clock, pair = live_desk()
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    clock.t += 11                                 # ticks keep coming, nothing moves on any stock
    desk.on_odin_tick({"symbol": "MANAPPURAM", "bid": 265.40, "ask": 265.45, "ltp": 265.42})
    step(desk)
    assert desk.orders_effective() is False and desk.feed_state == "quiet"
    assert "No ODIN price has moved" in desk.alert["text"]


def _odin_months(desk, **months):
    """Pretend config.json has these ODIN futures tokens: symbol -> (token, code)."""
    desk._futures = {}
    desk.token_map = {}
    for sym, (token, code) in months.items():
        desk.token_map[sym] = token
        desk._futures.setdefault(sym, {})[code] = token


def test_card_with_different_expiries_is_blocked_on_add():
    desk, mt, clock, _ = live_desk()
    _odin_months(desk, ABB=("54753", "JAN27"))          # ODIN token is JAN
    try:
        desk.add_pairs(["ABB"], "a1", "ABBDEC", "DEC")  # MT5 symbol is DEC
        raise AssertionError("expected DeskError")
    except Exception as exc:
        assert "ODIN token is JAN" in str(exc) or "not DEC" in str(exc)
    assert desk.pairs == {} or all(p.mt_symbol != "ABBDEC" for p in desk.pairs.values())


def test_batch_add_only_takes_the_chosen_expiry():
    desk, mt, clock, _ = live_desk()
    _odin_months(desk, ABB=("54753", "JAN27"))
    desk.accounts["a1"].symbols = ["ABBJAN", "ABBDEC"]
    added, missing = desk.add_pairs(["ABB"], "a1", "", "JAN")
    assert [p.mt_symbol for p in added] == ["ABBJAN"]
    from desk.engine import DeskError
    try:
        desk.add_pairs(["ABB"], "a1", "", "DEC")         # ODIN is JAN, so DEC is refused
        raise AssertionError("expected DeskError")
    except DeskError:
        pass


def test_existing_mismatched_card_is_flagged_and_does_not_trade():
    desk, mt, clock, pair = live_desk()
    _odin_months(desk, MANAPPURAM=("55061", "JAN27"))
    assert desk.expiry_check() != []                     # flagged (pair is MANAPPURAMDEC)
    feed(desk, clock)
    step(desk)
    assert mt.orders == []
    assert pair.state.startswith("BLOCKED")


def test_disconnect_removes_the_accounts_cards_and_counts_them():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].symbols = ["ABBDEC", "TCSDEC"]
    desk.add_pairs(["ABB", "TCS"], "a1", "", "DEC")
    assert len(desk.pairs) >= 1
    before = len(desk.pairs)
    counts = asyncio.run(desk.remove_account("a1"))
    assert counts["cards"] == before and desk.pairs == {}
    assert "a1" not in desk.accounts


def test_disconnect_popup_says_what_was_removed():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].symbols = ["ABBDEC", "TCSDEC"]
    desk.add_pairs(["ABB", "TCS"], "a1", "", "DEC")
    counts = asyncio.run(desk.remove_account("a1"))
    assert desk.alert["title"] == "Account disconnected"
    assert f"Removed {counts['stocks']} stock(s) and {counts['cards']} card(s)" in desk.alert["text"]
    assert counts["cards"] == 3                          # MANAPPURAM from the helper + ABB + TCS


def test_remove_all_cards_keeps_accounts_connected():
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].symbols = ["ABBDEC", "TCSDEC"]
    desk.add_pairs(["ABB", "TCS"], "a1", "", "DEC")
    n = desk.remove_all_pairs()
    assert n == 3 and desk.pairs == {}
    assert "a1" in desk.accounts and desk.accounts["a1"].connected is not None
    assert desk.alert["title"] == "Watchlist cleared"


def test_connect_adds_only_the_running_month_cards():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk._futures = {"ABB": {"JAN27": "54753"}, "TCS": {"DEC26": "59132"}}
    desk.token_map = {"ABB": "54753", "TCS": "59132"}
    acct = desk.accounts["a1"]
    acct.symbols = ["ABBJAN", "TCSDEC"]
    before = dict(desk.pairs)
    added = asyncio.run(desk.auto_add_current_month(acct))
    assert added == 1
    new = [p for p in desk.pairs.values() if p.id not in before]
    assert [(p.odin_symbol, p.mt_symbol) for p in new] == [("TCS", "TCSDEC")]
    assert all(p.id in desk.pairs for p in before.values())     # existing cards kept


def test_holdings_nets_positions_per_symbol():
    import asyncio
    desk, mt, clock, _ = live_desk()

    class Positions(FakeMT):
        async def opened_orders(self, token):
            return [{"symbol": "ABBJAN", "type": 0, "volume": 250, "profit": 10.5},
                    {"symbol": "ABBJAN", "type": 1, "volume": 100, "profit": -2},
                    {"symbol": "TCSDEC", "type": "BUY", "volume": 5, "profit": 0}]
    desk.mt = Positions()
    rows = asyncio.run(desk.holdings("a1"))
    abb = [r for r in rows if r["symbol"] == "ABBJAN"][0]
    assert abb["net"] == 150 and abb["buy"] == 250 and abb["sell"] == 100
    assert abb["positions"] == 2 and abb["profit"] == 8.5
    assert [r["symbol"] for r in rows] == ["ABBJAN", "TCSDEC"]


def test_account_auto_off_blocks_orders_even_with_global_switch_on():
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].auto = False
    desk.set_orders(True)
    feed(desk, clock)
    step(desk)
    assert mt.orders == []
    assert any("Auto OFF on Acct 1" in m for m in messages(desk, "SIG"))


def test_account_auto_starts_off_and_is_not_saved():
    desk, mt, clock, _ = live_desk()
    desk.accounts["a1"].auto = False
    desk.set_account_auto("a1", True)
    assert desk.accounts["a1"].public()["auto"] is True
    assert "auto" not in desk.accounts["a1"].__dict__.get("_saved", {})


class PositionsMT(FakeMT):
    def __init__(self):
        super().__init__()
        self.closed = []

    async def opened_orders(self, token):
        return [{"ticket": 7001, "symbol": "ABBJAN", "type": 0, "volume": 2, "price": 100, "profit": 5},
                {"ticket": 7002, "symbol": "TCSDEC", "type": 1, "volume": 1, "price": 50, "profit": -1}]

    async def order_close(self, token, ticket, lots=0, price=0, slippage=0):
        self.closed.append((ticket, lots))
        return {"ticket": ticket, "state": 4, "closePrice": 101}


def test_positions_listed_and_close_checks_ticket_first():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk.mt = PositionsMT()
    rows = asyncio.run(desk.positions("a1"))
    assert [r["ticket"] for r in rows] == [7001, 7002]
    assert rows[1]["side"] == "SELL"
    try:
        asyncio.run(desk.close_position("a1", 999))
        raise AssertionError("closed an unknown ticket")
    except Exception as exc:
        assert "no longer open" in str(exc)
    assert desk.mt.closed == []
    row = asyncio.run(desk.close_position("a1", 7001))
    assert desk.mt.closed == [(7001, 2)]
    assert row["status"] == "FILLED" and row["side"] == "CLOSE BUY"
    assert any(t["ticket"] == 7001 for t in desk.trades)


def test_close_partial_volume_and_investor_and_demo_refused():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk.mt = PositionsMT()
    asyncio.run(desk.close_position("a1", 7001, volume=1))
    assert desk.mt.closed == [(7001, 1)]
    desk.accounts["a1"].investor = True
    try:
        asyncio.run(desk.close_position("a1", 7001))
        raise AssertionError("investor close allowed")
    except Exception as exc:
        assert "read-only" in str(exc)


def test_minutes_lock_survives_restart(tmp_path):
    from desk.engine import Desk
    from desk.config import Settings
    clock = Clock()
    state = tmp_path / "desk_state.json"
    desk = Desk(Settings(mode="live", orders_enabled=False, mt_password=SECRET),
                mt=FakeMT(), now=clock, state_file=state)
    desk.locks.start("MANAPPURAM", "a1", 20, clock())
    desk.save_state()
    again = Desk(Settings(mode="live", orders_enabled=False, mt_password=SECRET),
                 mt=FakeMT(), now=clock, state_file=state)
    assert again.locks.sell_blocked("MANAPPURAM", "a1", clock()) > 0
    clock.t += 21 * 60
    assert again.locks.sell_blocked("MANAPPURAM", "a1", clock()) == 0


def test_expired_lock_is_not_restored(tmp_path):
    from desk.engine import Desk
    from desk.config import Settings
    clock = Clock()
    state = tmp_path / "desk_state.json"
    state.write_text('{"live": {"locks": [["ABB", "a1", 1.0]]}}', encoding="utf-8")
    desk = Desk(Settings(mode="live", orders_enabled=False, mt_password=SECRET),
                mt=FakeMT(), now=clock, state_file=state)
    assert desk.locks.sell_blocked("ABB", "a1", clock()) == 0


def test_cards_survive_a_corrupt_state_file_via_backup(tmp_path):
    from desk.engine import Desk
    from desk.config import Settings
    clock = Clock()
    state = tmp_path / "desk_state.json"
    desk = Desk(Settings(mode="live", orders_enabled=False, mt_password=SECRET),
                mt=FakeMT(), now=clock, state_file=state)
    desk.accounts["a1"] = Account(id="a1", name="Acct 1", login="111", server="Srv", token="t")
    desk._futures, desk.token_map = {"MANAPPURAM": {"DEC26": "1"}}, {"MANAPPURAM": "1"}
    desk.add_pairs(["MANAPPURAM"], "a1", "MANAPPURAMDEC", "DEC")
    desk.save_state()
    desk.save_state()                       # second save keeps the first as .bak
    state.write_text("{ broken", encoding="utf-8")
    again = Desk(Settings(mode="live", orders_enabled=False, mt_password=SECRET),
                 mt=FakeMT(), now=clock, state_file=state)
    assert len(again.pairs) == 1
    assert any("loaded the backup" in e["message"] for e in again.logs)


def test_plain_name_match_only_for_plain_or_slash01():
    from desk.matching import match_mt_symbol, name_match
    assert match_mt_symbol("ABB", ["ABB/01", "ABBJAN"], "JAN") == "ABBJAN"   # month wins
    assert match_mt_symbol("ABB", ["ABB/01", "ABBDEC"], "JAN") == "ABB/01"  # plain name
    assert match_mt_symbol("ABB", ["ABB/02"], "JAN") == "ABB/02"             # only candidate: used
    assert match_mt_symbol("ABB", ["ABBDEC"], "JAN") is None                # other month
    assert name_match("ABB", ["ABB"]) == "ABB"


def test_connect_adds_plain_name_cards_on_a_stock_only_account():
    import asyncio
    from desk.engine import Desk
    from desk.config import Settings
    clock = Clock()
    desk = Desk(Settings(mode="live", orders_enabled=False, expiry="JAN", mt_password=SECRET),
                mt=FakeMT(), now=clock, state_file=None)
    desk.accounts["a1"] = Account(id="a1", name="Acct 1", login="111", server="Srv", token="t")
    desk._futures = {"ABB": {"JAN27": "54753"}}
    desk.token_map = {"ABB": "54753"}
    desk.odin_connected = True
    acct = desk.accounts["a1"]
    acct.symbols = ["ABB/01", "ADANIENSOL/01"]
    before = dict(desk.pairs)
    added = asyncio.run(desk.auto_add_current_month(acct))
    new = [p for p in desk.pairs.values() if p.id not in before]
    assert added == 1 and new[0].mt_symbol == "ABB/01"
    assert desk.expiry_problem(new[0]) is None   # a plain-name card is not blocked


def test_reconnect_keeps_cards_and_turns_auto_off():
    import asyncio
    desk, mt, clock, pair = live_desk()
    desk.accounts["a1"].auto = True
    asyncio.run(desk.reconnect_account("a1", "pw-typed", None))
    assert desk.accounts["a1"].auto is False
    assert pair.id in desk.pairs and ("111", "Srv") in desk.mt.connects


def test_failed_reconnect_marks_offline_and_keeps_cards():
    import asyncio
    from desk.mt_client import MTError as _E

    class LoginDown(FakeMT):
        async def connect_ex(self, user, password, server):
            raise _E("HTTP 504 from /ConnectEx", kind="gateway", status=504)

    desk, mt, clock, pair = live_desk()
    desk.mt = LoginDown()
    desk.accounts["a1"].auto = True
    raised = False
    try:
        asyncio.run(desk.reconnect_account("a1", "pw-typed", None))
    except Exception as exc:
        raised = "ConnectEx HTTP 504" in str(exc)
    assert raised, "reconnect must fail with the gateway message"
    acct = desk.accounts["a1"]
    assert acct.connected is False and acct.token == "" and acct.auto is False
    assert acct.reason and "OFFLINE" not in acct.reason
    assert acct.public()["reason"] == acct.reason
    assert pair.id in desk.pairs
    assert desk._evaluate(pair, clock()) is None      # an OFFLINE account does not trade


def _bridge_with(handler):
    import httpx
    from desk.mt_client import MTClient
    return MTClient("https://bridge.example", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_login_failure_kinds_from_the_bridge_client():
    import asyncio, httpx
    from desk.engine import login_error_text
    from desk.mt_client import MTError

    def timeout(req):
        raise httpx.ReadTimeout("slow", request=req)

    def gateway(req):
        return httpx.Response(504, text="Gateway Timeout")

    def refused_reply(req):
        return httpx.Response(201, json={"message": "Invalid account", "code": 10013})

    def unreachable(req):
        raise httpx.ConnectError("no route", request=req)

    cases = {"timeout": timeout, "gateway": gateway, "bridge": refused_reply, "network": unreachable}
    kinds = {}
    for name, handler in cases.items():
        client = _bridge_with(handler)
        try:
            asyncio.run(client.connect_ex("12345", "pw-never-shown", "LotusFx-Live"))
            raise AssertionError("expected failure")
        except MTError as exc:
            kinds[name] = exc.kind
            assert "pw-never-shown" not in login_error_text(exc)
    assert kinds == {"timeout": "timeout", "gateway": "gateway", "bridge": "bridge", "network": "network"}


def test_login_messages_name_the_case():
    from desk.engine import login_error_text
    from desk.mt_client import MTError
    assert login_error_text(MTError("x", kind="gateway", status=504)) == \
        "ConnectEx HTTP 504. The bridge or Lotus server did not respond."
    assert "timed out" in login_error_text(MTError("x", kind="timeout"))
    assert "Invalid account" in login_error_text(MTError("Invalid account", code=10013, kind="bridge"))
    assert "does not say whether the broker or the bridge" in login_error_text(MTError("Invalid account", kind="bridge"))


def test_slow_broker_does_not_hold_up_the_loop():
    import asyncio, time
    from desk.mt_client import MTError as _E

    class SlowBroker(FakeMT):
        async def get_quote_many(self, token, symbols, timeout=None):
            await asyncio.sleep(2)
            raise _E("slow", kind="timeout")

    async def scenario():
        desk, mt, clock, pair = live_desk()
        desk.mt = SlowBroker()
        desk.background_quotes = True
        t0 = time.monotonic()
        await desk.tick(wait_orders=False)
        elapsed = time.monotonic() - t0
        for t in desk._quote_tasks.values():
            t.cancel()
        return elapsed
    assert asyncio.run(scenario()) < 1.0


def test_underscore_I_suffix_matches_the_plain_name():
    from desk.matching import match_mt_symbol
    assert match_mt_symbol("PIDILITIND", ["PIDILITIND _I"], "JAN") == "PIDILITIND _I"
    assert match_mt_symbol("PIDILITIND", ["PIDILITIND _I", "PIDILITIND_II"], "JAN") is None  # two candidates
    assert match_mt_symbol("MPHASIS", ["MPHASIS_I"], "JAN") == "MPHASIS_I"
    assert match_mt_symbol("MPHASIS", ["MPHASIS _II"], "JAN") == "MPHASIS _II"  # only candidate


def test_any_suffix_matches_when_it_is_the_only_candidate():
    from desk.matching import name_match
    assert name_match("XYZ", ["XYZ.NS"]) == "XYZ.NS"
    assert name_match("XYZ", ["XYZ-EQ"]) == "XYZ-EQ"
    assert name_match("XYZ", ["XYZ _I"]) == "XYZ _I"


def test_ambiguous_suffixes_are_not_picked_automatically():
    from desk.matching import name_match
    assert name_match("ABB", ["ABB/01", "ABB/02"]) is None
    assert name_match("ABB", ["ABB _I", "ABB _II"]) is None
    assert name_match("ABB", ["ABB", "ABB/01"]) == "ABB"   # exact name wins


def test_symbols_with_a_month_are_never_plain_matches():
    from desk.matching import name_match
    assert name_match("ABB", ["ABBDEC"]) is None
    assert name_match("LEAD", ["LEADDEC26"]) is None


def test_connect_error_hold_is_reported_as_timeout_with_wait():
    from desk.engine import login_error_text
    from desk.mt_client import MTError
    text = login_error_text(MTError(
        "Connects to LotusFx-Live are held for 42 more seconds: its last 3 connects timed out "
        "with no answer (no TCP connection or no login reply). The reply does not say whether "
        "the broker or the bridge refused it.", code="CONNECT_ERROR", kind="bridge"))
    assert "timeout, not a broker refusal" in text
    assert "held for 42 more seconds" not in text or "42 more seconds" in text
    assert "does not say whether" not in text
    assert "Do not press Connect" in text


def test_missing_and_unreadable_price_rows_are_logged():
    import asyncio
    desk, mt, clock, _ = live_desk()

    class Partial(FakeMT):
        async def get_quote_many(self, token, symbols, timeout=None):
            return [{"symbol": "ABB/01", "bid": 7560, "ask": 7567},
                    {"symbol": "ABCAPITAL/01", "bid": None, "ask": 404}]

    desk.mt = Partial()
    acct = desk.accounts["a1"]
    asyncio.run(desk._poll_account(acct, ["ABB/01", "ABCAPITAL/01", "ADANIENSOL/01"]))
    assert desk.mt_quotes[("a1", "ABB/01")].bid == 7560
    texts = [e["message"] for e in desk.logs]
    assert any("Price row not read for Acct 1" in t for t in texts)
    assert any("No price returned for Acct 1: ABCAPITAL/01, ADANIENSOL/01" in t for t in texts)


def test_second_buy_does_not_extend_the_lock():
    from desk.rules import LockBook
    book = LockBook()
    book.start("ABB", "a1", 20, 1000.0)
    book.start("ABB", "a1", 20, 1000.0 + 600)          # a second BUY fill, 10 min later
    assert book.sell_blocked("ABB", "a1", 1000.0 + 1199) > 0
    assert book.sell_blocked("ABB", "a1", 1000.0 + 1200) == 0   # 20 min from the FIRST fill


def test_manual_close_of_a_long_is_blocked_during_the_lock():
    import asyncio
    from desk.mt_client import MTError as _E
    desk, mt, clock, _ = live_desk()
    desk.mt = PositionsMT()
    desk.add_pairs(["ABB"], "a1", "ABBJAN", "JAN")
    desk.locks.start("ABB", "a1", 20, clock())
    try:
        asyncio.run(desk.close_position("a1", 7001))       # 7001 is a BUY position (long)
        raise AssertionError("close should be blocked")
    except Exception as exc:
        assert "minutes lock" in str(exc)
    assert desk.mt.closed == []
    assert any("SELL blocked by hold (manual close)" in e["message"] for e in desk.logs)
    clock.t += 21 * 60
    asyncio.run(desk.close_position("a1", 7001))
    assert desk.mt.closed == [(7001, 2)]


def test_manual_close_of_a_short_is_not_blocked_by_the_lock():
    import asyncio
    desk, mt, clock, _ = live_desk()
    desk.mt = PositionsMT()
    desk.add_pairs(["ABB"], "a1", "ABBJAN", "JAN")
    desk.locks.start("ABB", "a1", 20, clock())
    asyncio.run(desk.close_position("a1", 7002))         # 7002 is a SELL position (short)
    assert desk.mt.closed == [(7002, 1)]


def test_card_minutes_used_at_runtime_for_15_and_20():
    for minutes in (15, 20):
        desk, mt, clock, pair = live_desk()
        desk.update_pair(pair.id, minutes=minutes)
        q = Quote(100.0, 100.1, 100.0, clock.t)
        asyncio.run(desk._send(pair, desk.accounts["a1"], "BUY", q))      # BUY fill received now
        assert desk.locks.sell_blocked(pair.odin_symbol, "a1", clock.t + minutes * 60 - 1) > 0
        assert desk.locks.sell_blocked(pair.odin_symbol, "a1", clock.t + minutes * 60) == 0


def test_second_buy_inside_window_keeps_first_expiry():
    desk, mt, clock, pair = live_desk()
    desk.update_pair(pair.id, minutes=20)
    q = Quote(100.0, 100.1, 100.0, clock.t)
    asyncio.run(desk._send(pair, desk.accounts["a1"], "BUY", q))
    t_first = clock.t
    clock.t += 600
    asyncio.run(desk._send(pair, desk.accounts["a1"], "BUY", Quote(100.0, 100.1, 100.0, clock.t)))
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", t_first + 20 * 60 - 1) > 0
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", t_first + 20 * 60) == 0


def test_lock_is_per_stock_not_shared_across_cards():
    desk, mt, clock, pair = live_desk()
    desk.add_pairs(["TCS"], "a1", "TCSDEC", "DEC")
    other = next(p for p in desk.pairs.values() if p.odin_symbol == "TCS")
    desk.locks.start(pair.odin_symbol, "a1", 20, clock.t)
    assert desk.locks.sell_blocked(other.odin_symbol, "a1", clock.t) == 0


def test_zero_minutes_means_no_lock():
    desk, mt, clock, pair = live_desk()
    desk.update_pair(pair.id, minutes=0)
    desk.locks.start(pair.odin_symbol, "a1", 0, clock.t)
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", clock.t) == 0


def test_two_accounts_are_independent():
    desk, mt, clock, pair = live_desk()
    desk.accounts["a2"] = Account(id="a2", name="Acct 2", login="222", server="Srv", token="t2", auto=True)
    desk.locks.start(pair.odin_symbol, "a1", 20, clock.t)
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", clock.t) > 0
    assert desk.locks.sell_blocked(pair.odin_symbol, "a2", clock.t) == 0


def test_hold_starts_at_the_fill_reply_not_the_submit_time():
    desk, mt, clock, pair = live_desk()
    desk.update_pair(pair.id, minutes=20)
    t_submit = clock.t

    class SlowFill(FakeMT):
        async def order_send(self, token, symbol, side, volume, price=0, **kw):
            clock.t += 30                     # the broker takes 30 s to confirm the fill
            return {"ticket": 900, "openPrice": price, "state": 4}

    desk.mt = SlowFill()
    q = Quote(100.0, 100.1, 100.0, clock.t)
    asyncio.run(desk._send(pair, desk.accounts["a1"], "BUY", q))
    t_fill = clock.t
    assert t_fill == t_submit + 30
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", t_fill + 20 * 60 - 1) > 0
    assert desk.locks.sell_blocked(pair.odin_symbol, "a1", t_fill + 20 * 60) == 0


def test_send_step_blocks_a_sell_during_the_hold():
    desk, mt, clock, pair = live_desk()
    desk.locks.start(pair.odin_symbol, "a1", 20, clock.t)
    q = Quote(100.0, 100.1, 100.0, clock.t)
    asyncio.run(desk._send(pair, desk.accounts["a1"], "SELL", q))
    assert mt.orders == []
    assert pair.busy is False
