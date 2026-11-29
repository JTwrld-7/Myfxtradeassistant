from datetime import datetime, timezone
import hashlib
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

TEST_PASSWORD = "Test-admin-password-123"
TEST_SALT = bytes.fromhex("00112233445566778899aabbccddeeff")
TEST_ADMIN_HASH = (
    f"pbkdf2_sha256$100000${TEST_SALT.hex()}$"
    f"{hashlib.pbkdf2_hmac('sha256', TEST_PASSWORD.encode(), TEST_SALT, 100000).hex()}"
)


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    import main
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "bridge-test.db")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setattr(main, "AUTH_BOOTSTRAP_TOKEN", "test-bootstrap-token-value-that-is-long-enough")
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "bridge-test-token")
    monkeypatch.setattr(main, "DEMO_EXECUTION_ENABLED", True)
    main.init_db()
    token = "test-admin-session-token-value-for-workflow-tests-123456"
    with main.db_conn() as db:
        user_id = db.execute(
            "INSERT INTO users(username,password_hash,role,active,created_at) VALUES(?,?,?,?,?)",
            ("admin", TEST_ADMIN_HASH, "admin", 1, main.now_iso()),
        ).lastrowid
        db.execute(
            "INSERT INTO auth_sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), user_id, main.now_iso(), "2099-01-01T00:00:00+00:00"),
        )
    return main, TestClient(main.app)


def dashboard_headers():
    return {"Authorization": "Bearer test-admin-session-token-value-for-workflow-tests-123456"}


def bridge_headers():
    return {"X-Bridge-Token": "bridge-test-token"}


def valid_signal():
    return {
        "secret": "webhook-test-secret",
        "signal_id": "EURUSD-1H-BRIDGE-0001",
        "symbol": "EURUSD",
        "action": "BUY",
        "timeframe": "1H",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "entry": 1.1,
        "stop_loss": 1.09,
        "take_profit": 1.12,
        "strategy": "workflow test",
    }


def register_demo_bridge(client):
    return client.post("/api/v1/bridge/heartbeat", headers=bridge_headers(), json={
        "bridge_id": "mt5-test-host",
        "connected": True,
        "terminal_name": "MetaTrader 5 Demo",
        "terminal_build": 5000,
        "account_server": "Broker-Demo",
        "account_company": "Demo Broker Ltd",
        "account_currency": "USD",
        "account_trade_mode": "DEMO",
        "account_balance": 10000,
        "account_equity": 10000,
        "account_margin": 0,
        "account_free_margin": 10000,
        "account_leverage": 100,
        "trade_allowed": True,
        "message": "Verified demo account",
    })


def test_mt4_connection_is_selectable_and_limited_to_market_data(ctx):
    _, client = ctx
    headers = dashboard_headers()
    assert register_demo_bridge(client).status_code == 200
    assert client.get("/api/v1/connections", headers=headers).json()["platform"] == "MT5"
    key = client.post("/api/v1/connections/mt4/key", headers=headers).json()["key"]
    mt4 = {"X-Bridge-Token": key}
    heartbeat = {
        "bridge_id": "managed-mt4", "connected": True, "account_trade_mode": "DEMO",
        "trade_allowed": True,
    }
    assert client.post("/api/v1/bridge/heartbeat", headers=bridge_headers(), json=heartbeat).status_code == 403
    assert client.post("/api/v1/mt4/heartbeat", headers=mt4, json=heartbeat).status_code == 200
    assert client.get("/api/v1/bridge/jobs?bridge_id=managed-mt4", headers=mt4).status_code == 401
    assert client.get("/api/v1/connections", headers=headers).json()["terminals"]["MT4"]["online"]
    assert client.put("/api/v1/connections", headers=headers, json={"platform": "MT4"}).status_code == 200
    catalog = {"bridge_id": "managed-mt4", "instruments": [
        {"symbol": "EURUSD", "folder": "Forex", "description": "Euro"},
    ]}
    assert client.post("/api/v1/mt4/symbols", headers=mt4, json=catalog).status_code == 200
    chart = "/api/v1/market?symbol=EURUSD&timeframe=M1"
    assert client.get(chart, headers=headers).status_code == 202
    assert client.get("/api/v1/mt4/watch", headers=mt4).text == "EURUSD|M1"
    now = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "bridge_id": "managed-mt4", "symbol": "EURUSD", "timeframe": "M1",
        "observed_at": now, "quote_at": now, "bid": 1.1, "ask": 1.11,
        "candles": [{"time": now, "open": 1.1, "high": 1.12, "low": 1.09, "close": 1.1}],
    }
    assert client.post("/api/v1/mt4/market", headers=mt4, json=payload).status_code == 200
    assert client.get(chart, headers=headers).json()["source"] == "MT4"
    dashboard = client.get("/api/v1/dashboard", headers=headers).json()
    assert dashboard["bridge_platform"] == "MT4" and not dashboard["bridge"]["trade_allowed"]
    assert client.patch("/api/v1/mode", headers=headers, json={"mode": "AUTO_DEMO"}).status_code == 409
    assert client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers()).json()["jobs"] == []
    replacement = client.post("/api/v1/connections/mt4/key", headers=headers).json()["key"]
    assert replacement != key and client.get("/api/v1/mt4/watch", headers=mt4).status_code == 401
    assert client.put("/api/v1/connections", headers=headers, json={"platform": "MT5"}).status_code == 200
    assert client.get("/api/v1/dashboard", headers=headers).json()["bridge"]["platform"] == "MT5"


def test_manual_demo_approval_queue_and_result_cycle(ctx):
    main, client = ctx
    received = client.post("/api/v1/webhooks/tradingview", json=valid_signal())
    assert received.status_code == 200
    assert received.json()["status"] == "AWAITING_CONFIRMATION"
    assert register_demo_bridge(client).status_code == 200

    approved = client.post(
        "/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve",
        headers=dashboard_headers(),
        json={"acknowledge_demo_only": True},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "QUEUED_FOR_DEMO"

    config = client.get("/api/v1/bridge/config", headers=bridge_headers())
    assert config.status_code == 200
    assert config.json()["demo_execution_enabled"] is True

    batch = client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    assert batch.status_code == 200
    assert len(batch.json()["jobs"]) == 1
    job_id = batch.json()["jobs"][0]["id"]

    # A second poll cannot hand the same claimed job to the bridge a second time.
    second_batch = client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    assert second_batch.json()["jobs"] == []

    result = client.post(f"/api/v1/bridge/jobs/{job_id}/result", headers=bridge_headers(), json={
        "bridge_id": "mt5-test-host",
        "outcome": "EXECUTED",
        "broker_order_id": "987654",
        "broker_deal_id": "987655",
        "volume": 0.03,
        "executed_price": 1.1001,
        "reason": "Demo order filled",
        "broker_retcode": 10009,
    })
    assert result.status_code == 200
    signal = client.get("/api/v1/signals", headers=dashboard_headers()).json()[0]
    assert signal["status"] == "EXECUTED_DEMO"


def test_approval_rejected_if_account_is_real(ctx):
    _, client = ctx
    assert client.post("/api/v1/webhooks/tradingview", json=valid_signal()).status_code == 200
    heartbeat = register_demo_bridge(client)
    payload = heartbeat.json()
    # Explicitly update the bridge status to a real account; no job can be queued.
    real = {
        "bridge_id": "mt5-test-host", "connected": True, "terminal_name": "MT5",
        "account_server": "Broker-Live", "account_trade_mode": "REAL",
        "account_balance": 10000, "account_equity": 10000, "account_margin": 0,
        "account_free_margin": 10000, "account_leverage": 100,
        "trade_allowed": False, "message": "Live account - blocked",
    }
    assert client.post("/api/v1/bridge/heartbeat", headers=bridge_headers(), json=real).status_code == 200
    response = client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    assert response.status_code == 409


def test_bridge_endpoints_require_bridge_token(ctx):
    _, client = ctx
    assert client.get("/api/v1/bridge/config").status_code == 401
    assert client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host").status_code == 401


def test_expired_signal_cannot_be_approved(ctx, monkeypatch):
    main, client = ctx
    old = valid_signal()
    old["timestamp"] = "2020-01-01T00:00:00Z"
    assert client.post("/api/v1/webhooks/tradingview", json=old).status_code == 200
    register_demo_bridge(client)
    # Force it back to pending to cover approval-time expiry independently.
    with main.db_conn() as db:
        db.execute("UPDATE signals SET status='AWAITING_CONFIRMATION' WHERE signal_id=?", (old["signal_id"],))
    response = client.post(f"/api/v1/signals/{old['signal_id']}/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    assert response.status_code == 409
    assert client.get("/api/v1/signals", headers=dashboard_headers()).json()[0]["status"] == "REJECTED"


def test_emergency_stop_blocks_bridge_job_claim(ctx):
    _, client = ctx
    client.post("/api/v1/webhooks/tradingview", json=valid_signal())
    register_demo_bridge(client)
    client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "STOPPED"})
    response = client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    assert response.status_code == 200
    assert response.json()["blocked"] is True
    assert response.json()["jobs"] == []


def test_unknown_order_can_only_be_resolved_by_broker_history_evidence(ctx):
    main, client = ctx
    client.post("/api/v1/webhooks/tradingview", json=valid_signal())
    register_demo_bridge(client)
    approved = client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    job_id = approved.json()["job_id"]
    client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    unknown = client.post(f"/api/v1/bridge/jobs/{job_id}/result", headers=bridge_headers(), json={
        "bridge_id": "mt5-test-host", "outcome": "UNKNOWN",
        "reason": "Terminal response lost; inspect broker history.",
    })
    assert unknown.status_code == 200
    blocked = client.post(f"/api/v1/bridge/jobs/{job_id}/result", headers=bridge_headers(), json={
        "bridge_id": "mt5-test-host", "outcome": "REJECTED", "reason": "No matching history row",
    })
    assert blocked.status_code == 200
    assert blocked.json()["status"] == "UNKNOWN"
    reconciled = client.post(f"/api/v1/bridge/jobs/{job_id}/result", headers=bridge_headers(), json={
        "bridge_id": "mt5-test-host", "outcome": "EXECUTED", "reconciled": True,
        "broker_order_id": "54321", "reason": "Matching MT5 MyfxTA comment found.",
    })
    assert reconciled.status_code == 200
    assert reconciled.json()["status"] == "EXECUTED"


def test_auto_demo_mode_queues_valid_webhooks_without_manual_approval(ctx):
    _, client = ctx
    assert register_demo_bridge(client).status_code == 200
    enabled = client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "AUTO_DEMO"})
    assert enabled.status_code == 200
    assert enabled.json()["demo_auto_mode"] is True
    entry = {**valid_signal(), "action": "buy", "strategy_position": "long"}
    signal = client.post("/api/v1/webhooks/tradingview", json=entry)
    assert signal.status_code == 200
    assert signal.json()["status"] == "QUEUED_FOR_DEMO_AUTO"
    for position in ("flat", "short"):
        exit_alert = {**entry, "signal_id": f"EURUSD-EXIT-{position}", "strategy_position": position}
        rejected = client.post("/api/v1/webhooks/tradingview", json=exit_alert)
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "REJECTED"
        assert "Only entry alerts" in rejected.json()["reason"]
    batch = client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    assert len(batch.json()["jobs"]) == 1
    assert batch.json()["jobs"][0]["action"] == "BUY"


def test_auto_demo_mode_cannot_be_enabled_without_verified_demo_bridge(ctx):
    _, client = ctx
    response = client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "AUTO_DEMO"})
    assert response.status_code == 409
    dashboard = client.get("/api/v1/dashboard", headers=dashboard_headers()).json()
    assert dashboard["mode"] == "MANUAL"


def test_auto_demo_queue_is_cancelled_on_return_to_manual_and_can_be_reviewed(ctx):
    _, client = ctx
    register_demo_bridge(client)
    assert client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "AUTO_DEMO"}).status_code == 200
    client.post("/api/v1/webhooks/tradingview", json=valid_signal())
    first_job = client.get("/api/v1/dashboard", headers=dashboard_headers()).json()["jobs"][0]
    switched = client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "MANUAL"})
    assert switched.status_code == 200
    signal = client.get("/api/v1/signals", headers=dashboard_headers()).json()[0]
    assert signal["status"] == "AWAITING_CONFIRMATION"
    approved = client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    assert approved.status_code == 200
    assert approved.json()["job_id"] == first_job["id"]
    batch = client.get("/api/v1/bridge/jobs?bridge_id=mt5-test-host", headers=bridge_headers())
    assert batch.json()["jobs"][0]["source"] == "MANUAL"


def test_emergency_stop_cancels_unclaimed_manual_jobs_for_reapproval(ctx):
    _, client = ctx
    client.post("/api/v1/webhooks/tradingview", json=valid_signal())
    register_demo_bridge(client)
    client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "STOPPED"})
    signal = client.get("/api/v1/signals", headers=dashboard_headers()).json()[0]
    assert signal["status"] == "AWAITING_CONFIRMATION"
    client.post("/api/v1/emergency-stop/reset", headers=dashboard_headers(), json={"reason": "Operator inspected account state"})
    client.patch("/api/v1/mode", headers=dashboard_headers(), json={"mode": "MANUAL"})
    again = client.post("/api/v1/signals/EURUSD-1H-BRIDGE-0001/approve", headers=dashboard_headers(), json={"acknowledge_demo_only": True})
    assert again.status_code == 200


def test_personal_connections_keep_accounts_and_order_queue_separate(ctx):
    main, client = ctx
    owner = dashboard_headers()
    token = "second-user-session-token-for-personal-bridge-test"
    with main.db_conn() as db:
        user_id = db.execute(
            "INSERT INTO users(username,password_hash,role,active,created_at) VALUES(?,?,?,?,?)",
            ("second", TEST_ADMIN_HASH, "user", 1, main.now_iso()),
        ).lastrowid
        db.execute(
            "INSERT INTO auth_sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), user_id, main.now_iso(), "2099-01-01T00:00:00+00:00"),
        )
    second = {"Authorization": f"Bearer {token}"}
    setup = "/api/v1/me/connections"
    chart = "/api/v1/market?symbol=EURUSD&timeframe=M5"
    assert client.post(f"{setup}/MT4/key").status_code == 401

    owner_key = client.post(f"{setup}/MT4/key", headers=owner).json()["key"]
    second_key = client.post(f"{setup}/MT4/key", headers=second).json()["key"]
    assert owner_key != second_key
    mt4 = {"X-Bridge-Token": owner_key}
    other_mt4 = {"X-Bridge-Token": second_key}
    heartbeat = {"bridge_id": "same-pc-name", "connected": True, "account_trade_mode": "DEMO"}
    assert client.post("/api/v1/mt4/heartbeat", headers=mt4, json=heartbeat).status_code == 200
    assert client.get(setup, headers=owner).json()["terminals"]["MT4"]["online"]
    assert not client.get(setup, headers=second).json()["terminals"]["MT4"]["online"]
    catalog = {"bridge_id": "same-pc-name", "instruments": [{"symbol": "EURUSD", "folder": "Forex", "description": "Euro"}]}
    assert client.post("/api/v1/mt4/symbols", headers=mt4, json=catalog).status_code == 200
    assert client.get("/api/v1/market/symbols", headers=owner).json()[0]["symbol"] == "EURUSD"
    assert client.get("/api/v1/market/symbols", headers=second).json() == []
    assert client.get(chart, headers=owner).status_code == 202
    assert client.get("/api/v1/mt4/watch", headers=mt4).text == "EURUSD|M5"
    assert client.get("/api/v1/mt4/watch", headers=other_mt4).text == ""
    now = datetime.now(timezone.utc).isoformat()
    candles = [{"time": now, "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.1}]
    payload = {"bridge_id": "same-pc-name", "symbol": "EURUSD", "timeframe": "M5", "observed_at": now, "bid": None, "ask": None, "candles": candles}
    assert client.post("/api/v1/mt4/market", headers=mt4, json=payload).status_code == 200
    assert client.get(chart, headers=owner).json()["candles"][0]["close"] == 1.1
    assert client.get(chart, headers=second).status_code == 503

    download = client.post(f"{setup}/MT5/download", headers=second)
    assert download.status_code == 200 and download.headers["cache-control"] == "no-store"
    with ZipFile(BytesIO(download.content)) as kit:
        assert "Start Myfx MT5.cmd" in kit.namelist()
        settings = dict(line.split("=", 1) for line in kit.read(".env.bridge").decode().splitlines())
    assert settings["MYFX_PERSONAL_CONNECTION"] == "1"
    mt5 = {"X-Bridge-Token": settings["BRIDGE_API_TOKEN"]}
    assert client.post("/api/v1/mt4/heartbeat", headers=mt5, json=heartbeat).status_code == 401
    assert client.post("/api/v1/personal-mt5/heartbeat", headers=mt5, json=heartbeat).status_code == 200
    assert client.post("/api/v1/personal-mt5/market/symbols", headers=mt5, json=catalog).status_code == 200
    assert client.get(chart, headers=second).status_code == 202
    assert client.post("/api/v1/personal-mt5/market", headers=mt5, json=payload).status_code == 200
    assert client.get(chart, headers=second).json()["source"] == "MT5"
    assert client.get(setup, headers=owner).json()["platform"] == "MT4"
    assert client.get("/api/v1/bridge/config", headers=mt5).status_code == 401
    assert client.get("/api/v1/dashboard", headers=owner).json()["bridge"] is None

    assert client.delete(f"{setup}/MT4", headers=owner).status_code == 204
    assert client.post("/api/v1/mt4/heartbeat", headers=mt4, json=heartbeat).status_code == 401
    assert client.get(chart, headers=owner).status_code == 503
    assert client.get(chart, headers=second).status_code == 200
