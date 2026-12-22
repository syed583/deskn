import pytest

from desk import rules


def test_worked_example_sell_fires():
    # ODIN 265.40 / 265.45, MT bid 266.45, spread 0.2 %
    d = rules.sell_decision(265.40, 265.45, 266.45, 266.60, 0.2)
    assert d.gap == pytest.approx(1.00)
    assert d.mid == pytest.approx((266.45 + 265.45) / 2)       # (MT bid + ODIN ask) / 2
    assert d.threshold == pytest.approx(265.95 * 0.002)
    assert d.fire and d.side == "SELL"


def test_sell_does_not_fire_below_threshold():
    d = rules.sell_decision(265.40, 265.45, 265.90, 266.00, 0.2)
    assert d.gap == pytest.approx(0.45)
    assert not d.fire and d.side is None


def test_sell_threshold_boundary():
    # oa 100, mb 101.1: gap 1.1, reference 100.55, threshold 1.0055 -> fires
    assert rules.sell_decision(99.0, 100.0, 101.1, 101.2, 1.0).fire
    # mb 101.0: gap 1.0, reference 100.5, threshold 1.005 -> does not fire
    assert not rules.sell_decision(99.0, 100.0, 101.0, 101.1, 1.0).fire


@pytest.mark.parametrize("quote", [(0, 265.45, 266.45, 266.6), (265.4, None, 266.45, 266.6),
                                   (265.4, 265.45, -1, 266.6)])
def test_invalid_quote_never_fires(quote):
    assert not rules.sell_decision(*quote, 0.2).fire


def test_zero_spread_never_fires():
    assert not rules.sell_decision(265.40, 265.45, 266.45, 266.60, 0).fire


def test_buy_mirror_fires_when_mt_is_low():
    # ODIN bid 265.40, MT ask 264.00 -> gap 1.40 >= threshold 0.53
    d = rules.buy_decision(265.40, 265.45, 263.90, 264.00, 0.2)
    assert d.gap == pytest.approx(1.40)
    assert d.mid == pytest.approx((265.40 + 264.00) / 2)       # (ODIN bid + MT ask) / 2
    assert d.fire and d.side == "BUY"


def test_buy_does_not_fire_when_mt_is_close():
    d = rules.buy_decision(265.40, 265.45, 265.00, 265.10, 0.2)
    assert not d.fire and d.side is None


def test_buy_and_sell_never_fire_together():
    for mb, ma in ((266.45, 266.60), (263.90, 264.00), (265.40, 265.45)):
        b = rules.buy_decision(265.40, 265.45, mb, ma, 0.2).fire
        s = rules.sell_decision(265.40, 265.45, mb, ma, 0.2).fire
        assert not (b and s)


def test_lock_blocks_sell_but_not_buy():
    locks = rules.LockBook()
    locks.start("ABB", "acct1", minutes=20, now=1000)
    assert locks.sell_blocked("ABB", "acct1", 1000 + 60) == pytest.approx(19 * 60)
    assert not locks.allows("SELL", "ABB", "acct1", 1000 + 60)
    assert locks.allows("BUY", "ABB", "acct1", 1000 + 60)


def test_lock_is_per_symbol_and_account():
    locks = rules.LockBook()
    locks.start("ABB", "acct1", 20, now=0)
    assert locks.allows("SELL", "ABB", "acct2", 10)
    assert locks.allows("SELL", "TCS", "acct1", 10)


def test_lock_expires():
    locks = rules.LockBook()
    locks.start("ABB", "acct1", 20, now=0)
    assert locks.sell_blocked("ABB", "acct1", 20 * 60) == 0
    assert locks.allows("SELL", "ABB", "acct1", 20 * 60 + 1)


def test_zero_minutes_sets_no_lock():
    locks = rules.LockBook()
    locks.start("ABB", "acct1", 0, now=0)
    assert locks.allows("SELL", "ABB", "acct1", 1)


def test_cooldown():
    cd = rules.CooldownBook()
    assert cd.remaining("a", "ABB", 30, 100) == 0
    cd.mark("a", "ABB", 100)
    assert cd.remaining("a", "ABB", 30, 110) == pytest.approx(20)
    assert cd.remaining("a", "ABB", 30, 130) == 0
    assert cd.remaining("a", "TCS", 30, 110) == 0      # other stock
    assert cd.remaining("b", "ABB", 30, 110) == 0      # other account
    assert cd.remaining("a", "ABB", 0, 101) == 0       # cool-down off


def test_expiry_token_finder(tmp_path):
    import json
    from datetime import date
    from desk.expiry_tokens import front_month, load_futures, months
    f = tmp_path / "instruments.json"
    f.write_text(json.dumps({"ts": 1, "instruments": {"NSE-FO": {
        "58879": {"symbol": "ABB", "trading_symbol": "ABB26DECFUT"},
        "54753": {"symbol": "ABB", "trading_symbol": "ABB27JANFUT"},
        "67129": {"symbol": "ABB", "trading_symbol": "ABB27FEBFUT"},
        "51678": {"symbol": "ABB", "trading_symbol": "ABB26DEC3800PE"},   # option: ignored
        "1": {"symbol": "XYZ", "trading_symbol": "XYZ26DECFUT"},
    }}}))
    table = load_futures(f)
    assert table["ABB"] == {"DEC26": "58879", "JAN27": "54753", "FEB27": "67129"}
    assert [m["code"] for m in months(table, "abb")] == ["DEC26", "JAN27", "FEB27"]
    # Still inside December 2026: the DEC26 contract is the front month
    assert front_month(table, "ABB", "DEC", date(2026, 12, 22)) == {"code": "DEC26", "token": "58879"}
    # After December has rolled over, the next December contract is used (none here)
    assert front_month(table, "ABB", "DEC", date(2027, 1, 5)) is None
    assert load_futures(tmp_path / "missing.json") == {}
