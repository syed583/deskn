"""Expiry-month matching: which MT5 symbol is the same contract as an ODIN symbol.

ODIN watches front-month futures (for example DEC-2026, expiry 29-DEC-2026).
The MT5 broker lists the same contract with the expiry month as a suffix,
for example ABBDEC, APOLLOHOSPDEC. The expiry token (DEC) is the setting
DESK_EXPIRY in .env. Change it when the front month rolls over.
"""
from __future__ import annotations
import re


_MONTH_END = re.compile(r"(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})?$", re.IGNORECASE)


def mt_month(mt_symbol: str) -> str | None:
    """Expiry month at the end of an MT5 symbol: ABBJAN -> JAN, LEADDEC26 -> DEC, ABB -> None."""
    m = _MONTH_END.search((mt_symbol or "").strip().upper())
    return m.group(1) if m else None


def expiry_symbol(odin_symbol: str, expiry: str) -> str:
    return odin_symbol.strip().upper() + expiry.strip().upper()


_BASE = re.compile(r"[A-Z0-9&]+")


def base_name(mt_symbol: str) -> str:
    """The stock name at the front of a broker symbol: 'PIDILITIND _I' -> PIDILITIND,
    'ABB/01' -> ABB, 'XYZ.NS' -> XYZ, 'ABB-EQ' -> ABB. Any suffix is ignored."""
    m = _BASE.match((mt_symbol or "").strip().upper())
    return m.group(0) if m else ""


def name_match(odin_symbol: str, mt_symbols: list[str]) -> str | None:
    """Plain-name match for brokers without months, whatever their suffix style.
    The exact name wins. Otherwise a symbol is used only when it is the ONLY candidate
    for that stock name. If the broker lists two or more (ABB/01 and ABB/02, or ABB _I
    and ABB _II), nothing is matched automatically: pick the contract by hand.
    Symbols with a month (ABBJAN, ABBDEC) are never used here."""
    want = odin_symbol.strip().upper()
    if not want:
        return None
    exact = None
    candidates = []
    for s in mt_symbols:
        u = s.strip().upper()
        if mt_month(u) or base_name(u) != want:
            continue
        if u == want:
            exact = exact or s
        else:
            candidates.append(s)
    if exact:
        return exact
    if len(candidates) == 1:
        return candidates[0]
    return None


def match_mt_symbol(odin_symbol: str, mt_symbols: list[str], expiry: str) -> str | None:
    """The MT5 symbol for this ODIN symbol: the expiry-month contract first, else a
    plain-name match (ABB or ABB/01). Exact names only, so ABB never matches ABBDEC."""
    want = expiry_symbol(odin_symbol, expiry)
    by_upper = {s.upper(): s for s in mt_symbols}
    return by_upper.get(want) or name_match(odin_symbol, mt_symbols)


def match_all(odin_symbols: list[str], mt_symbols: list[str], expiry: str) -> tuple[dict[str, str], list[str]]:
    """Returns ({odin: mt}, [odin symbols with no expiry-month match])."""
    matched: dict[str, str] = {}
    missing: list[str] = []
    for sym in odin_symbols:
        mt = match_mt_symbol(sym, mt_symbols, expiry)
        if mt:
            matched[sym.upper()] = mt
        else:
            missing.append(sym.upper())
    return matched, missing


def expiry_only(mt_symbols: list[str], expiry: str) -> list[str]:
    """MT5 symbols for the expiry month (for the picker)."""
    suffix = expiry.strip().upper()
    return [s for s in mt_symbols if s.upper().endswith(suffix)]
