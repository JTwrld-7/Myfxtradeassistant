# Backend and MT5 bridge

Read the project-level `../README.md` for the complete setup and deployment instructions.

- `main.py`: FastAPI API, SQLite persistence, webhook, dashboard, settings and bridge queue.
- `bridge_agent.py`: Windows-only MetaTrader 5 bridge agent. Demo account only.
- `order_preflight.py`: risk-based sizing and stop-distance helpers.
- `execution_guard.py`: account-mode and terminal permission checks.

API server setup:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
Copy-Item .env.example .env
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

MT5 bridge setup on a separate Windows terminal host:

```powershell
py -3.11 -m venv .venv-bridge
.\.venv-bridge\Scripts\Activate.ps1
pip install -r requirements-bridge.txt
Copy-Item .env.bridge.example .env.bridge
python bridge_agent.py
```

The backend has no live-account execution support. Keep `DEMO_EXECUTION_ENABLED=false` until the bridge is connected to a dedicated broker demo account and operational checks are complete.
