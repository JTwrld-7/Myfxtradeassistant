from datetime import datetime, timezone
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

TEST_PASSWORD = "Test-admin-password-123"
TEST_SALT = bytes.fromhex("00112233445566778899aabbccddeeff")
TEST_ADMIN_HASH = (
    f"pbkdf2_sha256$100000${TEST_SALT.hex()}$"
    f"{hashlib.pbkdf2_hmac('sha256', TEST_PASSWORD.encode(), TEST_SALT, 100000).hex()}"
)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    import main
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setattr(main, "AUTH_BOOTSTRAP_TOKEN", "test-bootstrap-token-value-that-is-long-enough")
    main.init_db()
    token = "test-admin-session-token-value-for-api-tests-123456"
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


def auth():
    return {"Authorization": "Bearer test-admin-session-token-value-for-api-tests-123456"}


def test_protected_dashboard_endpoint_requires_sign_in(api):
    _, client = api
    response = client.get("/api/v1/dashboard")
    assert response.status_code == 401



def test_legacy_dashboard_key_is_not_accepted(api):
    _, client = api
    response = client.get("/api/v1/dashboard", headers={"X-Dashboard-Key": "old-shared-key"})
    assert response.status_code == 401


def test_initial_admin_bootstrap_is_one_time_and_returns_a_session(api):
    main, client = api
    with main.db_conn() as db:
        db.execute("DELETE FROM auth_sessions")
        db.execute("DELETE FROM users")
    assert client.get("/api/v1/auth/status").json()["setup_available"] is True
    payload = {
        "setup_token": "test-bootstrap-token-value-that-is-long-enough",
        "username": "FirstAdmin",
        "password": "Strong-password-for-admin",
    }
    bad = {**payload, "setup_token": "invalid-setup-token-value-long-enough"}
    assert client.post("/api/v1/auth/bootstrap", json=bad).status_code == 401
    response = client.post("/api/v1/auth/bootstrap", json=payload)
    assert response.status_code == 200
    token = response.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/auth/me", headers=headers).json()["role"] == "admin"
    assert client.get("/api/v1/auth/status").json()["setup_available"] is False
    assert client.post("/api/v1/auth/bootstrap", json=payload).status_code == 409


def test_login_logout_and_expired_session(api):
    _, client = api
    rejected = client.post("/api/v1/auth/login", json={"username": "admin", "password": "incorrect-password"})
    assert rejected.status_code == 401
    logged_in = client.post("/api/v1/auth/login", json={"username": "ADMIN", "password": TEST_PASSWORD})
    assert logged_in.status_code == 200
    token = logged_in.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/auth/me", headers=headers).json()["username"] == "admin"
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_standard_user_is_view_only_and_admin_can_revoke_sessions(api):
    _, client = api
    created = client.post("/api/v1/auth/users", headers=auth(), json={
        "username": "co founder", "password": "Viewer-password-strong", "role": "user",
    })
    assert created.status_code == 201
    logged_in = client.post("/api/v1/auth/login", json={
        "username": "CO FOUNDER", "password": "Viewer-password-strong",
    })
    user_headers = {"Authorization": f"Bearer {logged_in.json()['token']}"}
    assert client.get("/api/v1/dashboard", headers=user_headers).status_code == 200
    assert logged_in.json()["user"]["username"] == "co founder"
    assert client.get("/api/v1/auth/users", headers=user_headers).status_code == 403
    assert client.patch("/api/v1/mode", headers=user_headers, json={"mode": "PAUSED"}).status_code == 403
    assert client.put("/api/v1/risk", headers=user_headers, json={}).status_code == 403
    assert client.patch(f"/api/v1/auth/users/{created.json()['id']}", headers=auth(), json={"active": False}).status_code == 200
    assert client.get("/api/v1/dashboard", headers=user_headers).status_code == 401


def test_password_change_keeps_current_session_and_revokes_other_sessions(api):
    _, client = api
    login_one = client.post("/api/v1/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).json()
    login_two = client.post("/api/v1/auth/login", json={"username": "admin", "password": TEST_PASSWORD}).json()
    current = {"Authorization": f"Bearer {login_one['token']}"}
    other = {"Authorization": f"Bearer {login_two['token']}"}
    response = client.put("/api/v1/auth/password", headers=current, json={
        "current_password": TEST_PASSWORD,
        "new_password": "New-strong-password-123",
    })
    assert response.status_code == 200
    assert client.get("/api/v1/auth/me", headers=current).status_code == 200
    assert client.get("/api/v1/auth/me", headers=other).status_code == 401
    assert client.post("/api/v1/auth/login", json={
        "username": "admin", "password": "New-strong-password-123",
    }).status_code == 200


def test_auto_mode_is_not_exposed_or_accepted(api):
    _, client = api
    response = client.patch("/api/v1/mode", headers=auth(), json={"mode": "AUTO"})
    assert response.status_code == 422


def test_emergency_stop_cannot_be_cleared_by_switching_to_manual(api):
    main, client = api
    stopped = client.patch("/api/v1/mode", headers=auth(), json={"mode": "STOPPED"})
    assert stopped.status_code == 200
    manual = client.patch("/api/v1/mode", headers=auth(), json={"mode": "MANUAL"})
    assert manual.status_code == 200
    dashboard = client.get("/api/v1/dashboard", headers=auth()).json()
    assert dashboard["emergency_stop"] is True


def test_reset_requires_reason_and_leaves_system_paused(api):
    _, client = api
    client.patch("/api/v1/mode", headers=auth(), json={"mode": "STOPPED"})
    bad = client.post("/api/v1/emergency-stop/reset", headers=auth(), json={"reason": "  "})
    assert bad.status_code == 422
    good = client.post("/api/v1/emergency-stop/reset", headers=auth(), json={"reason": "Operator verified the incident"})
    assert good.status_code == 200
    assert good.json()["mode"] == "PAUSED"
    assert good.json()["emergency_stop"] is False


def test_readiness_is_explicitly_not_ready(api):
    _, client = api
    response = client.get("/api/v1/readiness", headers=auth())
    assert response.status_code == 200
    data = response.json()
    assert data["ready"] is False
    assert data["execution_enabled"] is False
    assert len(data["blockers"]) >= 1


def test_risk_settings_reject_fractional_integer_and_extra_fields(api):
    _, client = api
    current = client.get("/api/v1/risk", headers=auth()).json()
    current["max_open_positions"] = 2.5
    response = client.put("/api/v1/risk", headers=auth(), json=current)
    assert response.status_code == 422

    current["max_open_positions"] = 2
    current["unexpected"] = "should fail"
    response = client.put("/api/v1/risk", headers=auth(), json=current)
    assert response.status_code == 422


def test_health_never_claims_broker_execution(api):
    _, client = api
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["broker_connected"] is False
    assert response.json()["execution_enabled"] is False


def sample_signal(signal_id="EURUSD-1H-20261031T010000Z-001"):
    return {
        "secret": "test-webhook-secret",
        "signal_id": signal_id,
        "symbol": "eurusd",
        "action": "BUY",
        "timeframe": "1H",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "entry": 1.1,
        "stop_loss": 1.09,
        "take_profit": 1.12,
        "strategy": "pytest"
    }


def test_webhook_accepts_signal_but_never_executes(api):
    _, client = api
    response = client.post("/api/v1/webhooks/tradingview", json=sample_signal())
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] is True
    assert body["execution"] == "NOT_SENT"
    assert body["status"] == "AWAITING_CONFIRMATION"


def test_webhook_duplicate_is_blocked(api):
    _, client = api
    payload = sample_signal()
    first = client.post("/api/v1/webhooks/tradingview", json=payload)
    second = client.post("/api/v1/webhooks/tradingview", json=payload)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["execution"] == "NOT_SENT"


def test_webhook_rejects_bad_secret(api):
    _, client = api
    payload = sample_signal()
    payload["secret"] = "wrong"
    response = client.post("/api/v1/webhooks/tradingview", json=payload)
    assert response.status_code == 401


def test_webhook_rejects_non_finite_prices(api):
    _, client = api
    payload = sample_signal()
    payload["entry"] = float("nan")
    response = client.post("/api/v1/webhooks/tradingview", content=json.dumps(payload), headers={"Content-Type": "application/json"})
    assert response.status_code == 422


def test_webhook_secret_is_not_persisted_in_signal_payload(api, tmp_path):
    main, client = api
    response = client.post("/api/v1/webhooks/tradingview", json=sample_signal())
    assert response.status_code == 200
    with main.db_conn() as db:
        row = db.execute("SELECT payload_json FROM signals WHERE signal_id=?", (sample_signal()["signal_id"],)).fetchone()
    assert "test-webhook-secret" not in row["payload_json"]
    assert '"secret"' not in row["payload_json"]


def test_old_database_gets_additive_schema_migration(tmp_path, monkeypatch):
    import sqlite3
    import main
    old_db = tmp_path / "old.db"
    with sqlite3.connect(old_db) as db:
        db.executescript("""
          CREATE TABLE signals (
            signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, action TEXT NOT NULL,
            timeframe TEXT NOT NULL, signal_timestamp TEXT NOT NULL, entry REAL,
            stop_loss REAL, take_profit REAL, strategy TEXT, received_at TEXT NOT NULL,
            status TEXT NOT NULL, reason TEXT NOT NULL, payload_json TEXT NOT NULL
          );
        """)
    monkeypatch.setattr(main, "DB_PATH", old_db)
    main.init_db()
    with sqlite3.connect(old_db) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(signals)")}
    assert {"approved_at", "completed_at"}.issubset(columns)


def test_bridge_heartbeat_updates_open_position_count(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    headers = {"X-Bridge-Token": "test-bridge-token"}
    heartbeat = {
        "bridge_id": "mt5-heartbeat-test",
        "connected": True,
        "account_trade_mode": "DEMO",
        "account_balance": 10000,
        "account_equity": 10000,
        "account_margin": 0,
        "account_free_margin": 10000,
        "account_leverage": 100,
        "open_positions": 2,
        "trade_allowed": True,
    }
    first = client.post("/api/v1/bridge/heartbeat", headers=headers, json=heartbeat)
    assert first.status_code == 200
    heartbeat["open_positions"] = 3
    second = client.post("/api/v1/bridge/heartbeat", headers=headers, json=heartbeat)
    assert second.status_code == 200
    dashboard = client.get("/api/v1/dashboard", headers=auth())
    assert dashboard.status_code == 200
    assert dashboard.json()["account"]["open_positions"] == 3


def test_market_data_requires_dashboard_auth_and_fresh_demo_bridge(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    bridge_headers = {"X-Bridge-Token": "test-bridge-token"}
    assert client.get("/api/v1/market?symbol=EURUSD").status_code == 401
    assert client.get("/api/v1/market?symbol=EURUSD", headers=auth()).status_code == 503

    heartbeat = {
        "bridge_id": "mt5-market-test", "connected": True,
        "account_trade_mode": "DEMO", "account_balance": 10000,
        "account_equity": 10000, "account_margin": 0,
        "account_free_margin": 10000, "account_leverage": 100,
        "trade_allowed": True,
    }
    assert client.post("/api/v1/bridge/heartbeat", headers=bridge_headers, json=heartbeat).status_code == 200
    assert client.get("/api/v1/dashboard", headers=auth()).json()["positions_available"] is False
    now = datetime.now(timezone.utc)
    feed = {
        "bridge_id": "mt5-market-test", "symbol": "EURUSD", "timeframe": "M5",
        "bid": 1.1, "ask": 1.1001, "observed_at": now.isoformat(),
        "quote_at": "2000-01-01T00:00:00+00:00",
        "candles": [
            {"time": now.isoformat(), "open": 1.09, "high": 1.11, "low": 1.08, "close": 1.1},
        ],
    }
    posted = client.post("/api/v1/bridge/market", headers=bridge_headers, json=feed)
    assert posted.status_code == 200
    market = client.get("/api/v1/market?symbol=EURUSD&timeframe=M5", headers=auth())
    assert market.status_code == 200
    assert market.json()["source"] == "MT5"
    assert market.json()["bid"] == 1.1
    assert datetime.fromisoformat(market.json()["quote_at"]) == datetime(2000, 1, 1, tzinfo=timezone.utc)
    assert market.json()["candles"][0]["close"] == 1.1

    stock = {"symbol": "A", "folder": "Nasdaq\\Stock", "description": "Agilent Technologies"}
    catalog = {"bridge_id": heartbeat["bridge_id"], "instruments": [stock]}
    assert client.post("/api/v1/bridge/market/symbols", headers=bridge_headers, json=catalog).status_code == 200
    assert client.get("/api/v1/market/symbols", headers=auth()).json() == [stock]
    stock_url = "/api/v1/market?symbol=A&timeframe=M5"
    assert client.get(stock_url, headers=auth()).status_code == 202
    watch = client.get(f"/api/v1/bridge/market/watch?bridge_id={heartbeat['bridge_id']}", headers=bridge_headers)
    assert watch.json() == [{"symbol": "A", "timeframe": "M5"}]
    stock_feed = {**feed, "symbol": "A", "bid": None, "ask": None, "quote_at": None}
    assert client.post("/api/v1/bridge/market", headers=bridge_headers, json=stock_feed).status_code == 200
    assert client.get(stock_url, headers=auth()).json()["bid"] is None
    assert "A" not in client.get("/api/v1/risk", headers=auth()).json()["allowed_symbols"]

    with main.db_conn() as db:
        db.execute(
            "UPDATE bridge_status SET seen_at=? WHERE bridge_id=?",
            ("2000-01-01T00:00:00+00:00", heartbeat["bridge_id"]),
        )
    assert client.get("/api/v1/market?symbol=EURUSD", headers=auth()).status_code == 503


def test_market_data_rejects_non_demo_bridge_and_invalid_candles(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    bridge_headers = {"X-Bridge-Token": "test-bridge-token"}
    heartbeat = {
        "bridge_id": "mt5-live-test", "connected": True,
        "account_trade_mode": "REAL", "account_balance": 10000,
        "account_equity": 10000, "account_margin": 0,
        "account_free_margin": 10000, "account_leverage": 100,
        "trade_allowed": False,
    }
    client.post("/api/v1/bridge/heartbeat", headers=bridge_headers, json=heartbeat)
    now = datetime.now(timezone.utc)
    feed = {
        "bridge_id": "mt5-live-test", "symbol": "EURUSD", "timeframe": "M5",
        "bid": 1.1, "ask": 1.1001, "observed_at": now.isoformat(),
        "candles": [{"time": now.isoformat(), "open": 1.1, "high": 1.0, "low": 1.05, "close": 1.08}],
    }
    response = client.post("/api/v1/bridge/market", headers=bridge_headers, json=feed)
    assert response.status_code == 422
    feed["candles"] = [{"time": now.isoformat(), "open": 1.08, "high": 1.1, "low": 1.05, "close": 1.08}]
    response = client.post("/api/v1/bridge/market", headers=bridge_headers, json=feed)
    assert response.status_code == 409


def test_percent_stop_mode_accepts_signal_without_explicit_levels(api):
    _, client = api
    risk = client.get("/api/v1/risk", headers=auth()).json()
    risk["stop_target_mode"] = "PERCENT"
    risk["stop_loss_pct"] = 0.5
    risk["take_profit_pct"] = 1.0
    assert client.put("/api/v1/risk", headers=auth(), json=risk).status_code == 200
    payload = sample_signal("EURUSD-1H-PERCENT-0001")
    payload["stop_loss"] = None
    payload["take_profit"] = None
    response = client.post("/api/v1/webhooks/tradingview", json=payload)
    assert response.status_code == 200
    assert response.json()["status"] == "AWAITING_CONFIRMATION"


def test_dashboard_signal_includes_risk_reward_and_confidence(api):
    _, client = api
    payload = sample_signal("EURUSD-1H-METRICS-0001")
    payload["confidence"] = 87.5
    assert client.post("/api/v1/webhooks/tradingview", json=payload).status_code == 200
    signal = client.get("/api/v1/signals", headers=auth()).json()[0]
    assert signal["confidence"] == 87.5
    assert signal["risk_reward"] == pytest.approx(2.0)


def test_daily_loss_circuit_breaker_locks_trading_until_next_utc_day(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    response = client.post("/api/v1/bridge/circuit-breaker", headers={"X-Bridge-Token": "test-bridge-token"})
    assert response.status_code == 200
    assert response.json()["daily_loss_lock"] is True
    mode = client.patch("/api/v1/mode", headers=auth(), json={"mode": "MANUAL"})
    assert mode.status_code == 409
    dashboard = client.get("/api/v1/dashboard", headers=auth())
    assert dashboard.json()["daily_loss_lock"] is True


def test_bridge_position_snapshot_tracks_updates_and_closures(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    bridge_headers = {"X-Bridge-Token": "test-bridge-token"}
    assert client.post("/api/v1/bridge/positions", json={}).status_code == 401
    heartbeat = {
        "bridge_id": "mt5-position-test", "connected": True,
        "account_trade_mode": "DEMO", "account_balance": 10000,
        "account_equity": 10000, "account_margin": 100,
        "account_free_margin": 9900, "account_leverage": 100,
        "trade_allowed": True,
    }
    assert client.post("/api/v1/bridge/heartbeat", headers=bridge_headers, json=heartbeat).status_code == 200
    now = datetime.now(timezone.utc).isoformat()
    position = {
        "ticket": "12345", "symbol": "EURUSD", "action": "BUY", "volume": 0.1,
        "entry_price": 1.1, "current_price": 1.101, "stop_loss": 1.09,
        "take_profit": 1.12, "floating_pnl": 10, "swap": 0, "opened_at": now,
    }
    snapshot = {"bridge_id": "mt5-position-test", "observed_at": now, "positions": [position]}
    stale_snapshot = {**snapshot, "observed_at": "2000-01-01T00:00:00+00:00"}
    assert client.post("/api/v1/bridge/positions", headers=bridge_headers, json=stale_snapshot).status_code == 422
    assert client.post("/api/v1/bridge/positions", headers=bridge_headers, json=snapshot).status_code == 200
    dashboard = client.get("/api/v1/dashboard", headers=auth()).json()
    assert dashboard["positions_available"] is True
    assert dashboard["positions"][0]["ticket"] == "12345"

    position["stop_loss"] = 1.095
    assert client.post("/api/v1/bridge/positions", headers=bridge_headers, json=snapshot).status_code == 200
    assert client.get("/api/v1/dashboard", headers=auth()).json()["positions"][0]["stop_loss"] == 1.095

    snapshot["positions"] = []
    assert client.post("/api/v1/bridge/positions", headers=bridge_headers, json=snapshot).status_code == 200
    dashboard = client.get("/api/v1/dashboard", headers=auth()).json()
    assert dashboard["positions_available"] is True
    assert dashboard["positions"] == []
    assert any(event["title"] == "Broker position closed or removed" for event in dashboard["events"])
    assert any(event["title"] == "Broker position modified" for event in dashboard["events"])


def simulation_payload(signal_timestamp="2026-01-01T00:00:00+00:00"):
    return {
        "symbol": "EURUSD",
        "timeframe": "M5",
        "candles": [
            {"time": "2026-01-01T00:00:00+00:00", "open": 1.1, "high": 1.105, "low": 1.095, "close": 1.101},
            {"time": "2026-01-01T00:05:00+00:00", "open": 1.101, "high": 1.11, "low": 1.1, "close": 1.105},
        ],
        "signals": [{
            "signal_id": "simulation-signal-0001", "action": "BUY",
            "timestamp": signal_timestamp, "stop_loss": 1.09, "take_profit": 1.12,
        }],
        "initial_balance": 10000,
        "contract_size": 100000,
        "volume_min": 0.01,
        "volume_max": 100,
        "volume_step": 0.01,
        "point_size": 0.00001,
        "spread_price": 0.00002,
        "commission_per_lot": 3,
    }


def test_backtest_saves_result_and_size_respects_risk_including_costs(api):
    _, client = api
    response = client.post("/api/v1/simulations/backtest", headers=auth(), json=simulation_payload())
    assert response.status_code == 200
    result = response.json()
    assert result["simulation_id"] > 0
    assert result["trade_count"] == 1
    assert result["trades"][0]["risk_amount"] <= 50
    assert result["trades"][0]["close_reason"] == "END_OF_DATA"
    assert result["assumptions"]


def test_simulation_uses_stop_first_when_both_levels_touched(api):
    _, client = api
    payload = simulation_payload()
    payload["candles"][1].update({"high": 1.13, "low": 1.08, "close": 1.1})
    result = client.post("/api/v1/simulations/backtest", headers=auth(), json=payload).json()
    assert result["trades"][0]["close_reason"] == "STOP_LOSS"
    assert result["trades"][0]["pnl"] < 0


def test_simulation_rejects_signal_without_next_candle_and_preserves_user_ownership(api):
    _, client = api
    payload = simulation_payload("2026-01-02T00:00:00+00:00")
    owner_result = client.post("/api/v1/simulations/paper-replay", headers=auth(), json=payload)
    assert owner_result.status_code == 200
    assert owner_result.json()["trade_count"] == 0
    assert owner_result.json()["rejected_signals"][0]["reason"] == "No candle exists at or after this signal timestamp"
    assert owner_result.json()["disclaimer"].startswith("Virtual replay only")

    created = client.post("/api/v1/auth/users", headers=auth(), json={
        "username": "simulation viewer", "password": "Viewer-password-strong", "role": "user",
    })
    login = client.post("/api/v1/auth/login", json={
        "username": "simulation viewer", "password": "Viewer-password-strong",
    }).json()
    viewer_headers = {"Authorization": f"Bearer {login['token']}"}
    assert client.get("/api/v1/simulations", headers=viewer_headers).json() == []
    assert created.status_code == 201


def test_notifications_have_per_user_read_state(api):
    _, client = api
    client.post("/api/v1/webhooks/tradingview", json=sample_signal("EURUSD-1H-NOTIFY-0001"))
    result = client.get("/api/v1/notifications", headers=auth()).json()
    notification = result["items"][0]
    assert result["unread_count"] >= 1
    assert notification["is_read"] is False
    assert client.post(f"/api/v1/notifications/{notification['id']}/read", headers=auth()).status_code == 200
    refreshed = client.get("/api/v1/notifications?unread_only=true", headers=auth()).json()
    assert all(item["id"] != notification["id"] for item in refreshed["items"])
    client.post("/api/v1/auth/users", headers=auth(), json={
        "username": "notification reader", "password": "Viewer-password-strong", "role": "user",
    })
    login = client.post("/api/v1/auth/login", json={
        "username": "notification reader", "password": "Viewer-password-strong",
    }).json()
    viewer_notifications = client.get(
        "/api/v1/notifications?unread_only=true",
        headers={"Authorization": f"Bearer {login['token']}"},
    ).json()
    assert any(item["id"] == notification["id"] for item in viewer_notifications["items"])


def test_notifications_are_protected_and_mark_all_read(api):
    _, client = api
    assert client.get("/api/v1/notifications").status_code == 401
    client.post("/api/v1/webhooks/tradingview", json=sample_signal("EURUSD-1H-NOTIFY-0002"))
    assert client.post("/api/v1/notifications/read-all", headers=auth()).status_code == 200
    assert client.get("/api/v1/notifications?unread_only=true", headers=auth()).json()["unread_count"] == 0


def test_frontend_is_served_by_the_api_origin(api):
    _, client = api
    assert client.get("/").status_code == 200
    assert "MyfxTradeassistant" in client.get("/signin.html").text
    assert client.get("/auth.js").status_code == 200
    assert client.get("/notifications.html").status_code == 200


def test_demo_heartbeat_triggers_daily_loss_lock_once_without_a_trade(api, monkeypatch):
    main, client = api
    monkeypatch.setattr(main, "BRIDGE_API_TOKEN", "test-bridge-token")
    headers = {"X-Bridge-Token": "test-bridge-token"}
    heartbeat = {
        "bridge_id": "mt5-loss-test", "connected": True,
        "account_trade_mode": "DEMO", "account_balance": 9900,
        "account_equity": 9801, "daily_realized_pnl": -100,
    }

    assert client.post("/api/v1/bridge/heartbeat", headers=headers, json=heartbeat).status_code == 200
    assert client.get("/api/v1/dashboard", headers=auth()).json()["daily_loss_lock"] is False

    heartbeat["account_equity"] = 9800
    for _ in range(2):
        assert client.post("/api/v1/bridge/heartbeat", headers=headers, json=heartbeat).status_code == 200

    dashboard = client.get("/api/v1/dashboard", headers=auth()).json()
    assert dashboard["daily_loss_lock"] is True
    assert dashboard["mode"] == "PAUSED"
    events = client.get("/api/v1/events", headers=auth()).json()
    assert sum(event["title"] == "Daily loss circuit breaker activated" for event in events) == 1
