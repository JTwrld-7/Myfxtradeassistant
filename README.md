# MyfxTradeassistant

**TradingView signal intake + private dashboard + demo-only trading tools.**

This repository contains a FastAPI backend, a dashboard served from the same Render service, historical backtesting and virtual paper replay, in-app notifications, a Windows MT5 bridge, and automated tests. Broker execution is deliberately demo-only; the current verified execution adapter is MT5 DEMO and refuses REAL and CONTEST accounts. There is no live-trading switch.

> **Important deployment boundary:** Render hosts the dashboard, API, and persistent database together. MetaTrader desktop terminals cannot run on this Render web service. MT4/MT5 terminal integrations must run on a separate Windows PC/VPS with the relevant terminal and a demo account.

## Project layout

```text
MyfxTradeassistant/
├── frontend/
│   ├── index.html                 # Short home page and navigation
│   ├── dashboard.html             # Private operational dashboard
│   ├── market.html                # MT5 broker candle chart
│   ├── signals.html               # Signal history and manual review
│   ├── testing.html               # Backtest and virtual paper replay
│   ├── notifications.html         # In-app notifications and browser alerts
│   ├── signin.html                # Sign-in and first administrator setup
│   ├── auth.js                    # Session handling and route protection
│   ├── settings.html              # Managed users and risk controls
│   └── styles.css                 # Shared dashboard styles
├── backend/
│   ├── main.py                    # FastAPI, SQLite, signal/risk gates, dashboard + bridge API
│   ├── bridge_agent.py            # Windows MetaTrader 5 demo execution agent
│   ├── simulation_engine.py       # Historical backtest and virtual paper replay
│   ├── order_preflight.py         # Broker-calculated volume sizing and stop checks
│   ├── execution_guard.py         # Blocks real/contest accounts
│   ├── requirements.txt           # API dependencies
│   ├── requirements-bridge.txt    # Additional Windows MT5 dependency
│   ├── .env.example               # API server configuration template
│   ├── .env.bridge.example        # Windows bridge configuration template
│   └── tests/                     # API, safety, queue and risk-sizing tests
├── Dockerfile                     # Persistent API container
├── render.yaml                    # Render dashboard/API service blueprint
└── Dockerfile                     # Dashboard and API container
```

## What is implemented

- TradingView webhook authentication, signal validation, stale-signal rejection and duplicate-ID protection.
- Exact broker-symbol allowlist, directional stop-loss/take-profit validation and minimum reward/risk check.
- Authenticated dashboard API and a real dashboard that loads signal, account, bridge, readiness, risk and event data from the backend.
- Multi-user sign-in with one-time administrator setup, managed user accounts, salted password hashes, expiring server-side sessions, sign-out and password change. Standard users are view-only; administrator privileges are enforced by the API for trade approvals, risk changes, and controls.
- Consistent footer across public and signed-in pages, with current account and sign-out controls on private pages.
- Operator controls for MANUAL, AUTO_DEMO, PAUSED and STOPPED; emergency-stop reset always leaves the system paused.
- MANUAL mode requires individual signal approval. AUTO_DEMO mode can automatically queue valid TradingView signals after the operator explicitly enables it and the server verifies a live MT5 demo bridge. New jobs still require broker-side preflight.
- Private bridge token, bridge heartbeat and one-time job claim flow.
- Authenticated broker market-data feed: the Windows bridge publishes actual MT5 quotes and M1/M5/M15/H1 candles. The chart reports stale/offline states and does not fabricate prices.
- Authenticated open-position snapshots from MT5, including ticket, side, size, entry/current prices, stops/targets and floating P/L. The dashboard hides stale snapshots when the bridge is offline; MT5 read failures are not reported as empty positions. Changes and removals are recorded as system events.
- MT5 DEMO-only account guard; REAL and CONTEST accounts are blocked.
- Opposite positions on the same symbol are closed before a reversal entry; duplicate same-direction positions are blocked unless pyramiding is explicitly enabled. Reversal close uncertainty stops the new entry.
- Live quote, spread, signal-entry deviation, broker symbol availability/trade-mode, stop-distance, open-position, daily-trade, daily-equity-loss and free-margin checks.
- Optional H1 direction confirmation, UTC trading sessions, recent M1 tick-volume threshold, and per-symbol/portfolio lot caps.
- Configurable signal-provided, percentage-based, or ATR-based stop-loss/take-profit calculation.
- Lot sizing based on the broker's own `order_calc_profit()` estimate for one lot at the stop. Volume is floored to the broker's volume step; trades below minimum lot are rejected instead of rounded up.
- MT5 `order_check()` before `order_send()` and broker execution result reporting.
- No blind resend after an ambiguous order send. A unique `MyfxTA:<job_id>` broker comment supports broker-history reconciliation; unresolved requests stay blocked for operator inspection.
- Health and readiness endpoints; API and bridge tests.
- Broker heartbeat analytics include daily realized P/L, floating P/L, closed deal count, win rate, realized profit factor and trailing realized drawdown; these depend on the MT5 terminal's available deal history.
- Historical backtest and virtual paper replay from user-uploaded candles/signals, with saved per-user run history. This does not connect to live market data or send orders.
- In-app event notifications with per-user read state and best-effort browser alerts while the Notifications page is open.

## 1. Run the API locally (Windows PowerShell)

Install Python 3.11 on the Windows machine. From the project folder:

```powershell
cd backend
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Open `backend/.env` and replace the three placeholder secrets with separate long random strings. Generate them in PowerShell with:

```powershell
py -c "import secrets; [print(secrets.token_urlsafe(32)) for _ in range(3)]"
```

Use one value each for `TRADINGVIEW_WEBHOOK_SECRET`, `AUTH_BOOTSTRAP_TOKEN`, and `BRIDGE_API_TOKEN`. Copy the bridge token into `backend/.env.bridge` later. The bootstrap token is only for creating the first administrator; it cannot be used to sign in and setup closes after that initial account is created. Keep `DEMO_EXECUTION_ENABLED=false` for the first launch. Do not upload either environment file to GitHub.

Start the API:

```powershell
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

Check `http://127.0.0.1:8000/health` and API docs at `http://127.0.0.1:8000/docs`. Open `http://127.0.0.1:8000` for the dashboard; the API serves the frontend on the same origin.

On first launch, the sign-in page asks for the private `AUTH_BOOTSTRAP_TOKEN` from `backend/.env` and lets you create the administrator username and password. Sign in afterward; the API issues a time-limited session held in that browser tab. There is no public registration. Administrators can create or disable user accounts in Settings. Standard users can view data but cannot change risk settings, approve/reject signals, or operate trading controls.

## 2. Configure TradingView

Webhook URL:

```text
https://YOUR-RENDER-SERVICE.onrender.com/api/v1/webhooks/tradingview
```

TradingView alert JSON example:

```json
{
  "secret": "YOUR_TRADINGVIEW_WEBHOOK_SECRET",
  "signal_id": "EURUSD-1H-{{timenow}}-strategyA",
  "symbol": "EURUSD",
  "action": "BUY",
  "timeframe": "1H",
  "timestamp": "{{timenow}}",
  "entry": 1.0842,
  "stop_loss": 1.0822,
  "take_profit": 1.0882,
  "strategy": "Example strategy"
}
```

Use a unique `signal_id` for every logical alert. TradingView placeholder values should be checked against your alert and Pine Script design; the example prices are illustrative. The API validates the payload but does not supply market prices.

In MANUAL mode, the webhook response will be `AWAITING_CONFIRMATION` for valid signals. The operator reviews each signal and chooses **Approve demo**. An approval only creates a queued demo job; the Windows bridge performs final broker checks. In AUTO_DEMO mode, a valid signal is automatically queued only while the API confirms a fresh, connected, trade-enabled DEMO bridge. The MT5 bridge still has final veto power over every request.

## 3. Set up the MT5 bridge (Windows only)

Use a Windows machine/VPS with MetaTrader 5 installed. Sign in to a **broker demo account**, verify the account is labelled demo, and enable algorithmic trading in the terminal. Do not use a real or contest account. When running locally, the API and bridge can run on the same PC. If they run on different machines, the bridge needs the API's reachable HTTPS address (not `127.0.0.1`).

In a second PowerShell window:

```powershell
cd backend
py -3.11 -m venv .venv-bridge
.\.venv-bridge\Scripts\Activate.ps1
pip install -r requirements-bridge.txt
Copy-Item .env.bridge.example .env.bridge
```

Edit `.env.bridge`:

- `MYFX_API_URL`: public HTTPS URL of your backend (or `http://127.0.0.1:8000` if API and bridge run on the same PC).
- `BRIDGE_API_TOKEN`: exactly the same value as API server `BRIDGE_API_TOKEN`.
- `BRIDGE_ID`: a unique name for this MT5 bridge.
- Leave MT5 credentials blank to use the already-opened terminal session. Optionally set all of `MT5_LOGIN`, `MT5_PASSWORD`, and `MT5_SERVER` to let the agent initialize the terminal session. Protect the `.env.bridge` file and Windows account.

Start the agent:

```powershell
python bridge_agent.py
```

The dashboard should show the MT5 bridge as online and account type as `DEMO`. The Market page reads broker prices and candles from that bridge and requires the exact broker symbol in the Settings allowlist. It shows an explicit offline/stale message until the bridge publishes data.

The server also needs `DEMO_EXECUTION_ENABLED=true` before any demo job can be approved or queued. Keep this false until the bridge has reported DEMO, the account and symbol settings are verified, and the risk limits have been reviewed. Restart the API after changing its environment. Start in MANUAL mode, verify a signal and broker quote on demo, and only then consider AUTO_DEMO. Switching to AUTO_DEMO queues valid incoming alerts without individual review; use it only if you intend unattended demo processing. You can switch back to MANUAL or PAUSED at any time.

If the agent reports `REAL`, `CONTEST`, disconnected, or trading-disabled status, it will not place orders. A stale heartbeat also blocks approval and job polling.

## 4. Risk controls

The dashboard can edit these controls:

- Risk per trade: default 0.5%, maximum 2%.
- Maximum daily equity loss: default 2%.
- Maximum trades per UTC day: default 5.
- Maximum open positions: default 2 (counts all positions on the account).
- Minimum reward/risk: default 1.5:1.
- Maximum spread, maximum distance from signal entry, and maximum execution slippage, in broker points.
- Maximum lot size and minimum free-margin percentage.
- Exact broker symbol allowlist (for example `EURUSD.a`, `XAUUSD`, `BTCUSD`, `US100` only if those exact symbols are offered by your broker).

The bridge uses MT5 broker contract values and quote data, not guessed pip values. Daily realized PnL and equity are evaluated using the current UTC day and broker deal history. Deposits, withdrawals, broker timezone conventions, commissions, and account-specific contract settings can affect the interpretation of daily figures; verify these on your broker demo account before relying on them.

**Emergency-stop boundary:** the emergency stop blocks new approvals and bridge job claims and cancels jobs that have not yet been claimed. It does not automatically close existing market positions, and it cannot undo an order that the broker has already accepted or that is already in flight. Check and manage open positions directly in MT5 after activating the stop.

## 5. Deploy the complete web app to Render

1. Push this repository to a private GitHub repository and connect it to Render.
2. Create a Blueprint deployment from `render.yaml` (or create a Docker web service using the repository's `Dockerfile`).
3. Keep the generated `TRADINGVIEW_WEBHOOK_SECRET`, `AUTH_BOOTSTRAP_TOKEN`, and `BRIDGE_API_TOKEN` private. Render generates separate values for these.
4. Leave `DEMO_EXECUTION_ENABLED=false`. The first administrator uses the Render `AUTH_BOOTSTRAP_TOKEN` once on the `/signin.html` page to create the owner account; there is no public registration.
5. After deploy, open the Render HTTPS URL, sign in, and create the co-founder account in Settings.
6. Configure TradingView's webhook URL as `https://YOUR-RENDER-SERVICE.onrender.com/api/v1/webhooks/tradingview`; keep the webhook secret only in the alert payload.
7. Leave demo execution disabled until a separate Windows MT5 bridge is connected to a dedicated DEMO account and verified. Do not configure this app for a real account.

The Render blueprint mounts a persistent disk at `/var/data` and stores SQLite there. Keep the service to one instance; SQLite on a Render disk is not a multi-instance database. Back up the disk and plan a PostgreSQL migration before scaling horizontally. Same-origin dashboard/API traffic does not require public CORS origins.

**Protect account access.** Passwords are stored as salted PBKDF2 hashes; API session tokens are random, time-limited, and stored hashed on the server. Login attempts are rate-limited. Use HTTPS, strong unique passwords, and the admin-only bootstrap token. Review Render access and secret permissions carefully.

## 7. Tests

From `backend/` with the development dependencies installed:

```powershell
python -m pytest -q
```

The test suite covers signal intake and validation, duplicate blocking, API authentication, emergency-stop behavior, manual approval, demo-only bridge checks, job claiming/reporting, risk sizing and execution guards. Tests use a simulated bridge and do **not** connect to a real broker.

## Current operational boundary

Administrators choose the active terminal under **Settings → MetaTrader connection**. The MT4 connector publishes demo account status and candles for symbols in its Market Watch. Give it the MT4 key generated in Settings and follow the in-app installation steps. A local Windows setup uses `OPEN-MT4-CONNECTION.bat` to listen on loopback port 80. A hosted setup uses the dashboard's HTTPS address. Keep the connector attached to one chart and adjust its UTC offset if the broker changes server time.

MT5 remains the execution adapter for demo orders. MT4 supplies market data, and Bybit demo derivatives require a separate adapter. MT5 can trade a broker's forex, crypto, index, stock, or CFD symbol only if that exact MT5 contract exists and passes the broker contract checks.

The historical backtest and paper replay are virtual candle replays and are not a continuously running paper account. Browser alerts only work while the Notifications page remains open with permission granted; there is no push, email, or SMS delivery. Dashboard statistics are derived from broker-reported MT5 data and are not an audited statement; closed deals, partial closes, commissions, balance operations, and broker history limits can affect the calculations.

This development environment does not contain a Windows MT5 terminal or your broker demo login, so an actual broker demo order, reversal, and broker-history reconciliation cannot be truthfully marked as tested here. Verify those on a dedicated demo account before relying on automation. AUTO_DEMO is unattended demo execution. The code blocks live/contest accounts by design; do not modify that guard to trade real funds.
