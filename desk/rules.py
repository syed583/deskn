"""Rule engine. Pure functions and small state books; no I/O.

ODIN bid/ask = ob/oa, MT bid/ask = mb/ma, mid = (ob + oa) / 2.
  gap       = mb - oa                    (MT bid minus ODIN ask)
  threshold = (spread_pct / 100) * mid
  SELL when gap >= threshold.
"""
from __future__ import annotations

from dataclasses import dataclass

COOLDOWN_CHOICES = (0, 10, 20, 30, 40, 60)   # seconds; 0 = off


@dataclass(frozen=True)
class Decision:
    fire: bool
    side: str | None
    gap: float
    threshold: float
    mid: float
    reason: str = ""


def _valid(*prices) -> bool:
    try:
        return all(p is not None and float(p) > 0 for p in prices)
    except (TypeError, ValueError):
        return False


def sell_decision(ob: float, oa: float, mb: float, ma: float, spread_pct: float) -> Decision:
    """SELL on the MT5 side, BUY on ODIN:
      spread    = MT bid - ODIN ask
      reference = (MT bid + ODIN ask) / 2
      threshold = reference * spread_pct / 100   (0.2 % by default)
      SELL when spread >= threshold."""
    if not _valid(ob, oa, mb, ma):
        return Decision(False, None, 0.0, 0.0, 0.0, "invalid quote")
    mid = (mb + oa) / 2
    gap = mb - oa
    if spread_pct is None or spread_pct <= 0:
        return Decision(False, None, gap, 0.0, mid, "spread % not set")
    threshold = (spread_pct / 100) * mid
    fire = gap >= threshold
    return Decision(fire, "SELL" if fire else None, gap, threshold, mid)


def buy_decision(ob: float, oa: float, mb: float, ma: float, spread_pct: float) -> Decision:
    """BUY on the ODIN side, SELL on MT5:
      spread    = ODIN bid - MT ask
      reference = (ODIN bid + MT ask) / 2
      threshold = reference * spread_pct / 100   (0.2 % by default)
      BUY when spread >= threshold.
    A BUY and a SELL cannot fire together, because MT bid <= MT ask."""
    if not _valid(ob, oa, mb, ma):
        return Decision(False, None, 0.0, 0.0, 0.0, "invalid quote")
    mid = (ob + ma) / 2
    gap = ob - ma
    if spread_pct is None or spread_pct <= 0:
        return Decision(False, None, gap, 0.0, mid, "spread % not set")
    threshold = (spread_pct / 100) * mid
    fire = gap >= threshold
    return Decision(fire, "BUY" if fire else None, gap, threshold, mid)


class LockBook:
    """Minutes lock. After a BUY fill is confirmed for (symbol, account), that
    symbol may BUY again but may not SELL until the lock expires."""

    def __init__(self) -> None:
        self._until: dict[tuple[str, str], float] = {}

    def start(self, symbol: str, account: str, minutes: float, now: float) -> None:
        """Start the lock at a confirmed BUY fill. The window is anchored to the FIRST fill
        of the lock period: a further BUY while the lock runs does NOT extend it. The start
        time is when Desk receives the fill, not when the order was sent."""
        if not minutes or minutes <= 0:
            return
        current = self._until.get((symbol, account))
        if current is not None and current > now:
            return                                  # already locked: keep the original window
        self._until[(symbol, account)] = now + minutes * 60

    def sell_blocked(self, symbol: str, account: str, now: float) -> float:
        """Seconds of lock left (0 = SELL allowed)."""
        until = self._until.get((symbol, account))
        if until is None:
            return 0.0
        if now >= until:
            del self._until[(symbol, account)]
            return 0.0
        return until - now

    def allows(self, side: str, symbol: str, account: str, now: float) -> bool:
        return side == "BUY" or self.sell_blocked(symbol, account, now) <= 0

    def export(self, now: float) -> list[list]:
        """[symbol, account, expires_at_epoch] for timers still running."""
        return [[s, a, until] for (s, a), until in self._until.items() if until > now]

    def load(self, rows: list, now: float) -> None:
        """Restore saved timers. Expired ones are dropped."""
        for row in rows or []:
            try:
                sym, acct, until = str(row[0]), str(row[1]), float(row[2])
            except (IndexError, TypeError, ValueError):
                continue
            if until > now:
                self._until[(sym, acct)] = until


class CooldownBook:
    """Per-account cool-down: after a trade on a stock, the next trade for
    that stock on that account waits `seconds`."""

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], float] = {}

    def mark(self, account: str, symbol: str, now: float) -> None:
        self._last[(account, symbol)] = now

    def remaining(self, account: str, symbol: str, seconds: float, now: float) -> float:
        last = self._last.get((account, symbol))
        if last is None or not seconds or seconds <= 0:
            return 0.0
        return max(0.0, last + seconds - now)
