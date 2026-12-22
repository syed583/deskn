"""Expiry-month token finder for ODIN futures.

Source: ODIN's instruments.json (read-only), NSE-FO section. Each futures
contract has a trading symbol such as ABB26DECFUT (underlying, 2-digit year,
3-letter month, FUT). Its key in the file is the ODIN token.

Options (e.g. ABB26DEC3800PE) and test contracts are ignored.
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
          "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
_FUT = re.compile(r"^(?P<sym>.+?)(?P<yy>\d{2})(?P<mon>[A-Z]{3})FUT$")


def load_futures(path: str | Path) -> dict[str, dict[str, str]]:
    """{SYMBOL: {"DEC26": "58879", ...}} from the NSE-FO futures in instruments.json."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        fo = data["instruments"]["NSE-FO"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    out: dict[str, dict[str, str]] = {}
    for token, row in fo.items():
        m = _FUT.match(str((row or {}).get("trading_symbol") or ""))
        if not m or m.group("mon") not in MONTHS:
            continue
        sym = str(row.get("symbol") or m.group("sym")).upper()
        out.setdefault(sym, {})[f"{m.group('mon')}{m.group('yy')}"] = str(token)
    return out


def _sort_key(code: str) -> tuple[int, int]:
    mon, yy = code[:3], int(code[3:])
    return 2000 + yy, MONTHS.index(mon)


def months(table: dict[str, dict[str, str]], symbol: str) -> list[dict]:
    """All expiry months for a symbol, earliest first: [{"code": "DEC26", "token": "58879"}]."""
    rows = table.get(symbol.strip().upper(), {})
    return [{"code": c, "token": rows[c]} for c in sorted(rows, key=_sort_key)]


def front_month(table: dict[str, dict[str, str]], symbol: str, expiry: str,
                today: date) -> dict | None:
    """The nearest contract in the expiry month (e.g. DEC) that has not expired yet.
    Example: expiry "DEC" on 2026-12-22 -> DEC26."""
    mon = expiry.strip().upper()
    today_key = (today.year, MONTHS.index(today.strftime("%b").upper()))
    candidates = [m for m in months(table, symbol)
                  if m["code"][:3] == mon and _sort_key(m["code"]) >= today_key]
    return candidates[0] if candidates else None
