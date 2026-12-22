# Desk

Desk compares live bid/ask quotes from **ODIN** (NSE/MCX futures feed) with
**MT5** account quotes served by the **MT API** (mt5rest bridge), shows the
spread per watched symbol, and can send MT5 orders by rule.

It starts in **DEMO** mode with simulated prices. **Order sending is OFF by
default.**

## Run on Windows

1. Install Python 3.12 or newer (tested here on 3.13).
2. Double-click `run_desk.bat`. The first run creates `.venv` and installs
   `requirements.txt`. The browser opens at `http://127.0.0.1:8765`.
3. The header shows **Demo data**. Use **+ Add Stock** to add cards.

Desk listens on `127.0.0.1` only. It has no login page: anyone who can use
this Windows session can use Desk.

Tests: `.venv\Scripts\python.exe -m pytest`

## .env keys

Copy `.env.example` to `.env` in this folder. To keep the file elsewhere, set
the Windows variable `DESK_ENV_FILE` to its full path.

| Key | Meaning |
| --- | --- |
| `DESK_MODE` | `demo` (default) or `live` |
| `DESK_PORT` | Web port, default 8765 |
| `DESK_ORDERS_ENABLED` | Not used for trading. The Auto trading button is the only switch |
| `MT_BASE_URL` | MT API address, default `https://mt5full3.mtapi.io` |
| `MT_API_KEY` | Sent in the `ApiKey` header when set |
| `MT_LOGIN`, `MT_PASSWORD`, `MT_SERVER` | MT5 account. `MT_SERVER` is the server name, or `host:port` |
| `MT_INVESTOR` | `true` when the password is the investor (read-only) one |
| `ODIN_HTTP_PORT`, `ODIN_TCP_PORT` | 3005 and 3006 |
| `ODIN_USER`, `ODIN_PASSWORD` | Kept for reference. Desk does not log in to ODIN |
| `ODIN_DATA_DIR` | ODIN folder. Read-only: only the watch map in `config.json` is read |

Secrets stay in `.env`. They are not logged, not sent to the browser, and the
Settings page shows only masked values or `set` / `(not set)`. `.env`,
`*.log`, `config.json` and `odin_credentials.json` are in `.gitignore`.

## Read-only connection check (do this first)

Put the **investor** password in `.env` (`MT_INVESTOR=true`), then:

```
.venv\Scripts\python.exe scripts\check_mt_readonly.py --symbol <MT5 symbol>
```

It connects, prints connected yes/no, server (masked), currency, balance,
equity and one quote, then disconnects. It cannot send orders.

## Switch to live mode

1. Start ODIN as usual (`RUN.bat`, then log in). Desk never logs in to ODIN.
2. In `.env` set `DESK_MODE=live`, the MT keys and `ODIN_DATA_DIR`.
3. Restart Desk. The header shows **Live**. The `.env` account connects by
   itself; add more under **Manage MT5 Accounts**. Passwords typed there are
   used for the connect call and then dropped, so those accounts must be
   added again after a restart.
4. Trading: the one control is the **Auto trading** button in the header. Click
   it and confirm; from then on every signal sends a real MT5 order automatically.
   It starts OFF on every Desk start. Investor accounts never receive orders.

## ODIN feed

`OdinServer.exe` in `C:\ODINFEED` hooks the running ODIN client and streams
ticks on TCP 3006 as one JSON object per line:
`{"symbol","source","token","close","open","high","low","ltp","atp","bid","ask"}`
(`source` = NSE-EQ, NSE-FO or MCX). No login or subscribe message is needed.
Desk connects read-only and retries by itself until the server is up, so the
order is: start ODIN and log in, run `RUN.bat` as administrator, then Desk.
Only symbols in the `watch` map of ODIN's `config.json` are streamed.

## Rules

For each card: ODIN bid/ask = ob/oa, MT bid/ask = mb/ma, mid = (ob + oa) / 2.

- gap = mb - oa. threshold = (Spread % / 100) × mid. **SELL** when gap ≥ threshold.
  Example: 266.45 - 265.45 = 1.00; threshold = 0.002 × 265.425 = 0.53; SELL.
- **BUY** (mirror of SELL): gap = ODIN bid − MT ask; threshold = (Spread % / 100) × mid; **BUY** when gap ≥ threshold.
- **Minutes lock**: after a confirmed BUY fill for (symbol, account), that
  symbol may BUY again but may not SELL for the card's minutes.
- **Cool-down** per account (off, 10, 20, 30, 40, 60 s; default 30 s): after a
  trade on a stock, the next trade for that stock on that account waits.
  With cool-down off, a signal that stays true sends an order on every poll.
- No automatic exit and no position cap. Quantity is sent as-is.
- Quotes older than 5 seconds give no signal.
- Auto trading OFF: the log shows `SIGNAL (orders OFF)` and no MT call is made.
- BID DIFF = MT bid - ODIN bid. ASK DIFF = MT ask - ODIN ask.

## MT API notes (Swagger v2026.12.20)

- `/ConnectEx` (or `/Connect` for host:port) returns a token, passed as `id`.
- Quotes are polled with `/GetQuoteMany` once per polling interval per account.
- Orders use **`/OrderSendSafe`**. The Swagger gives the Safe and Task
  variants the same parameters and no text that tells them apart, so Safe is
  the default, as the brief asked.
- `operation`: enum 0-8, 100, 101. The Swagger lists the names in order
  ("Buy, Sell, BuyLimit, ..."), so 0 = Buy and 1 = Sell. Only these two are used.
- An `ExceptionResult` (HTTP 201, or a body with `message` and `code`) is a
  failed call and is written to the log.

## Still PENDING

- BUY rule.
- Full path of the `.env` file (default: `.env` in this folder). The ODIN
  folder is `C:\ODINFEED`.
- The live read-only MT check has not been run (no credentials yet).
- Fill confirmation treats an order with a ticket and a state other than
  canceled / rejected / expired as filled. Confirm on the first real order.

## Layout

```
desk/config.py        .env loading, masked connection info
desk/mt_client.py     MT API client
desk/odin_adapter.py  ODIN TCP adapter, tick normaliser, token map reader
desk/simulator.py     demo prices
desk/rules.py         SELL rule, BUY stub, minutes lock, cool-down
desk/engine.py        watchlist, accounts, order flow, log
desk/app.py           FastAPI server
static/               index.html, app.js, style.css
scripts/check_mt_readonly.py
tests/
```
