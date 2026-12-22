"""Read-only MT API connection check. Places NO orders.

Reads MT_BASE_URL, MT_API_KEY, MT_LOGIN, MT_PASSWORD, MT_SERVER from the .env
file, connects, prints the account summary and one quote, then disconnects.
Only non-secret fields are printed.

    .venv\\Scripts\\python.exe scripts\\check_mt_readonly.py --symbol EURUSD
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desk.config import load_settings, mask  # noqa: E402
from desk.mt_client import MTClient, MTError  # noqa: E402


async def run(symbol: str | None) -> int:
    s = load_settings()
    report = {"connected": "no", "server": mask(s.mt_server), "currency": "-",
              "balance": "-", "equity": "-", "quote": "-"}
    missing = [k for k, v in (("MT_LOGIN", s.mt_login), ("MT_PASSWORD", s.mt_password),
                              ("MT_SERVER", s.mt_server)) if not v]
    if missing:
        print("Missing in .env:", ", ".join(missing))
        print("(.env looked for at:", s.env_file or "not found", ")")
        return 2
    if not s.mt_investor:
        print("Note: MT_INVESTOR is not true. Use the investor (read-only) password "
              "for this first test. This script sends no orders either way.")
    client = MTClient(s.mt_base_url, s.mt_api_key)
    token = None
    code = 1
    try:
        if ":" in s.mt_server:
            host, port = s.mt_server.rsplit(":", 1)
            token = await client.connect(s.mt_login, s.mt_password, host, int(port))
        else:
            token = await client.connect_ex(s.mt_login, s.mt_password, s.mt_server)
        report["connected"] = "yes"
        summary = await client.account_summary(token)
        report["currency"] = summary.get("currency", "-")
        report["balance"] = summary.get("balance", "-")
        report["equity"] = summary.get("equity", "-")
        if not symbol:
            names = await client.symbol_list(token)
            symbol = names[0] if names else None
        if symbol:
            q = await client.get_quote(token, symbol)
            report["quote"] = f"{q.get('symbol', symbol)} bid {q.get('bid')} ask {q.get('ask')}"
        code = 0
    except MTError as exc:
        print("MT API error:", exc)
    finally:
        if token:
            try:
                await client.disconnect(token)
            except MTError:
                pass
        await client.aclose()
    print("---- Desk read-only MT check ----")
    for key, value in report.items():
        print(f"{key:10}: {value}")
    print("orders    : none sent (this script cannot send orders)")
    return code


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--symbol", help="MT5 symbol to quote (default: first in the account's list)")
    sys.exit(asyncio.run(run(ap.parse_args().symbol)))
