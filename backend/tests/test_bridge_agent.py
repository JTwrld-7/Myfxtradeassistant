from types import SimpleNamespace
import time

from bridge_agent import _heartbeat_payload, derive_stop_target, execute_job, is_within_trading_session, publish_positions


class FakeApi:
    def __init__(self, configs=None):
        self.configs = configs or [{
            "demo_execution_enabled": True,
            "mode": "MANUAL",
            "emergency_stop": False,
            "max_signal_age_seconds": 300,
            "risk_settings": {
                "allowed_symbols": ["EURUSD"],
                "max_signal_age_seconds": 300,
                "max_spread_points": 40,
                "max_entry_deviation_points": 100,
                "max_slippage_points": 20,
                "max_open_positions": 2,
                "max_trades_per_day": 5,
                "max_daily_loss_pct": 2.0,
                "min_free_margin_pct": 20.0,
                "risk_per_trade_pct": 0.5,
                "max_volume_lots": 1.0,
            },
        }]
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == "/api/v1/bridge/config":
            if len([x for x in self.calls if x[1] == path]) <= len(self.configs):
                return self.configs[len([x for x in self.calls if x[1] == path]) - 1]
            return self.configs[-1]
        return {"ok": True}


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    SYMBOL_TRADE_MODE_FULL = 4
    SYMBOL_TRADE_MODE_LONGONLY = 1
    SYMBOL_TRADE_MODE_SHORTONLY = 2
    SYMBOL_FILLING_FOK = 1
    SYMBOL_FILLING_IOC = 2
    SYMBOL_TRADE_EXECUTION_MARKET = 2
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    TRADE_ACTION_DEAL = 1
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008
    TRADE_RETCODE_DONE_PARTIAL = 10010
    DEAL_ENTRY_IN = 0

    def __init__(self, send_result="DEFAULT"):
        self.send_result = SimpleNamespace(
            retcode=10009, order=1234, deal=5678, volume=0.5, price=1.1001, comment="filled"
        ) if send_result == "DEFAULT" else send_result
        self.order_sent = False
        self.request = None
        self.positions = []
        self.sent_requests = []

    def account_info(self):
        return SimpleNamespace(
            trade_mode=0, trade_allowed=True, trade_expert=True,
            balance=10000.0, equity=10000.0, margin=0.0, margin_free=10000.0,
            currency="USD",
        )

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def symbol_select(self, symbol, enabled):
        return True

    def symbol_info(self, symbol):
        return SimpleNamespace(
            point=0.0001, digits=5, trade_mode=4, volume_min=0.01,
            volume_max=100.0, volume_step=0.01, trade_stops_level=0,
            filling_mode=1, trade_exemode=2,
        )

    def symbol_info_tick(self, symbol):
        return SimpleNamespace(bid=1.1000, ask=1.1001, time=time.time())

    def positions_get(self):
        return self.positions

    def history_deals_get(self, start, end):
        return []

    def order_calc_profit(self, order_type, symbol, volume, entry, stop):
        return -100.0 * volume

    def order_calc_margin(self, order_type, symbol, volume, price):
        return 100.0 * volume

    def order_check(self, request):
        self.request = request
        return SimpleNamespace(retcode=0, comment="check passed")

    def order_send(self, request):
        self.order_sent = True
        self.request = request
        self.sent_requests.append(request)
        return self.send_result

    def last_error(self):
        return (0, "no error")


def _job():
    from datetime import datetime, timezone
    return {
        "id": 44,
        "signal_id": "EURUSD-1H-BRIDGE-TEST",
        "symbol": "EURUSD",
        "action": "BUY",
        "timeframe": "1H",
        "signal_timestamp": datetime.now(timezone.utc).isoformat(),
        "entry": 1.1001,
        "stop_loss": 1.09,
        "take_profit": 1.12,
    }


def test_publish_positions_sends_mt5_snapshot_only_when_positions_are_readable():
    mt5 = FakeMT5()
    mt5.POSITION_TYPE_BUY = FakeMT5.POSITION_TYPE_BUY
    mt5.positions = [SimpleNamespace(
        ticket=12345, symbol="EURUSD", type=FakeMT5.POSITION_TYPE_BUY, volume=0.1,
        price_open=1.1, price_current=1.101, sl=1.09, tp=1.12, profit=10.0,
        swap=-0.2, time=int(time.time()),
    )]
    api = FakeApi()
    publish_positions(mt5, api)

    method, path, payload = api.calls[-1]
    assert (method, path) == ("POST", "/api/v1/bridge/positions")
    assert payload["positions"][0]["ticket"] == "12345"
    assert payload["positions"][0]["action"] == "BUY"
    assert payload["positions"][0]["stop_loss"] == 1.09

    mt5.positions_get = lambda: None
    try:
        publish_positions(mt5, api)
    except RuntimeError as exc:
        assert "Cannot read open positions" in str(exc)
    else:
        raise AssertionError("Unreadable positions must not be sent as an empty snapshot")
    try:
        _heartbeat_payload(mt5, True)
    except RuntimeError as exc:
        assert "Cannot read open positions for heartbeat" in str(exc)
    else:
        raise AssertionError("An unreadable position list must not be reported as zero open positions")


def test_demo_preflight_sends_one_order_and_reports_success():
    mt5, api = FakeMT5(), FakeApi()
    execute_job(mt5, api, _job(), api.configs[0])
    assert mt5.order_sent is True
    assert mt5.request["volume"] == 0.5
    reports = [call for call in api.calls if call[1].endswith("/result")]
    assert reports[0][2]["outcome"] == "EXECUTED"
    assert reports[0][2]["volume"] == 0.5


def test_server_emergency_stop_between_claim_and_final_preflight_blocks_order():
    mt5 = FakeMT5()
    config = FakeApi().configs[0]
    stopped = {**config, "emergency_stop": True}
    api = FakeApi([config, stopped])
    execute_job(mt5, api, _job(), config)
    assert mt5.order_sent is False
    reports = [call for call in api.calls if call[1].endswith("/result")]
    assert reports[0][2]["outcome"] == "REJECTED"


def test_missing_order_send_response_is_reported_unknown_without_retry():
    mt5, api = FakeMT5(send_result=None), FakeApi()
    execute_job(mt5, api, _job(), api.configs[0])
    assert mt5.order_sent is True
    reports = [call for call in api.calls if call[1].endswith("/result")]
    assert reports[0][2]["outcome"] == "UNKNOWN"
    assert len([call for call in api.calls if call[1] == "/api/v1/bridge/config"]) == 2


def test_auto_demo_job_only_runs_while_auto_demo_mode_is_still_active():
    config = FakeApi().configs[0]
    auto_config = {**config, "mode": "AUTO_DEMO"}
    stopped_mode = {**config, "mode": "MANUAL"}
    api = FakeApi([auto_config, stopped_mode])
    mt5 = FakeMT5()
    auto_job = {**_job(), "source": "AUTO_DEMO"}
    execute_job(mt5, api, auto_job, auto_config)
    assert mt5.order_sent is False
    report = [call for call in api.calls if call[1].endswith("/result")][0]
    assert report[2]["outcome"] == "REJECTED"


def test_percentage_stop_target_uses_entry_price_and_direction():
    settings = {"stop_target_mode": "PERCENT", "stop_loss_pct": 1.0, "take_profit_pct": 2.0}
    info = SimpleNamespace(digits=5)
    assert derive_stop_target(FakeMT5(), "BUY", 1.1, settings, info) == (1.089, 1.122)
    assert derive_stop_target(FakeMT5(), "SELL", 1.1, settings, info) == (1.111, 1.078)


def test_utc_session_gate_supports_regular_and_overnight_windows():
    from datetime import datetime, timezone
    regular = ["07:00-17:00"]
    overnight = ["22:00-02:00"]
    assert is_within_trading_session(datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc), regular)
    assert not is_within_trading_session(datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc), regular)
    assert is_within_trading_session(datetime(2026, 11, 1, 23, 0, tzinfo=timezone.utc), overnight)
    assert is_within_trading_session(datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc), overnight)


def test_same_direction_duplicate_position_is_blocked_by_default():
    mt5, api = FakeMT5(), FakeApi()
    mt5.positions = [SimpleNamespace(symbol="EURUSD", type=FakeMT5.POSITION_TYPE_BUY, volume=0.1)]
    execute_job(mt5, api, _job(), api.configs[0])
    assert mt5.order_sent is False
    report = [call for call in api.calls if call[1].endswith("/result")][0]
    assert "Duplicate BUY position" in report[2]["reason"]


def test_reversal_closes_opposite_position_before_opening_new_demo_position():
    mt5, api = FakeMT5(), FakeApi()
    mt5.positions = [SimpleNamespace(symbol="EURUSD", type=FakeMT5.POSITION_TYPE_SELL, volume=0.1, ticket=321)]
    execute_job(mt5, api, _job(), api.configs[0])
    assert len(mt5.sent_requests) == 2
    assert mt5.sent_requests[0]["position"] == 321
    assert mt5.sent_requests[0]["comment"].endswith(":reverse:321")
    assert "position" not in mt5.sent_requests[1]
    report = [call for call in api.calls if call[1].endswith("/result")][0]
    assert "Reversal closed position(s) 321" in report[2]["reason"]
