"""DEMO price simulator: ODIN and MT quotes around a base price per symbol."""
from __future__ import annotations

import random
import zlib

DEMO_SYMBOLS = {
    "360ONE": 1180.0, "ABB": 7495.0, "ABCAPITAL": 232.0, "ADANIENSOL": 905.0,
    "ADANIENT": 2510.0, "ADANIGREEN": 1120.0, "ADANIPORTS": 1385.0,
    "ADANIPOWER": 560.0, "ALKEM": 5480.0, "AMBER": 6900.0, "BAJAJ-AUTO": 8850.0,
    "BHARTIARTL": 1905.0, "BIOCON": 433.0, "COALINDIA": 392.0, "HDFCBANK": 1720.0,
    "INFY": 1610.0, "INOXWIND": 149.4, "MANAPPURAM": 265.4, "PAYTM": 980.0,
    "PRESTIGE": 1640.0, "RECLTD": 402.0, "RELIANCE": 1290.0, "SBIN": 815.0,
    "TATAELXSI": 5720.0, "TCS": 3480.0,
}
TICK = 0.05


def _round(price: float) -> float:
    return round(round(price / TICK) * TICK, 2)


def demo_mt_symbols() -> list[str]:
    out = []
    for s in DEMO_SYMBOLS:
        out += [f"{s}DEC", f"{s}/12"]
    return out


def base_symbol(mt_symbol: str) -> str:
    s = mt_symbol.upper().rstrip(".")
    for suffix in ("/12", "-DEC", "DEC"):
        if s.endswith(suffix):
            return s[: -len(suffix)]
    return s


class Simulator:
    def __init__(self, seed: int | None = None):
        self.r = random.Random(seed)
        self.mid: dict[str, float] = {}
        self.off: dict[tuple[str, str], float] = {}   # MT premium, % of mid

    def _base(self, symbol: str) -> float:
        if symbol in DEMO_SYMBOLS:
            return DEMO_SYMBOLS[symbol]
        return 100.0 + (zlib.crc32(symbol.encode()) % 400000) / 100.0

    def step(self, symbol: str) -> float:
        mid = self.mid.get(symbol) or self._base(symbol)
        mid *= 1 + self.r.gauss(0, 0.0003)
        self.mid[symbol] = mid
        return mid

    def odin_quote(self, symbol: str) -> tuple[float, float, float]:
        mid = self.step(symbol)
        half = max(TICK, mid * 0.0002)
        bid, ask = _round(mid - half), _round(mid + half)
        if ask <= bid:
            ask = round(bid + TICK, 2)
        return bid, ask, _round(mid)

    def mt_quote(self, account: str, mt_symbol: str) -> tuple[float, float, float]:
        sym = base_symbol(mt_symbol)
        mid = self.mid.get(sym) or self.step(sym)
        key = (account, mt_symbol)
        off = 0.95 * self.off.get(key, 0.0) + self.r.gauss(0, 0.07)
        self.off[key] = off
        m = mid * (1 + off / 100)
        half = max(TICK, mid * 0.0003)
        bid, ask = _round(m - half), _round(m + half)
        if ask <= bid:
            ask = round(bid + TICK, 2)
        return bid, ask, _round(m)
