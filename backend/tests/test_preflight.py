from types import SimpleNamespace

from execution_guard import demo_account_guard
from order_preflight import calculate_risk_volume, floor_volume_to_step, validate_stops


class FakeMT5:
    def order_calc_profit(self, order_type, symbol, volume, entry, stop):
        return -100.0 * volume


def test_volume_is_floored_not_rounded_up():
    assert floor_volume_to_step(0.0399, 0.01) == 0.03


def test_risk_volume_uses_equity_and_broker_loss_calculation():
    result = calculate_risk_volume(FakeMT5(), "EURUSD", 0, 1.1, 1.09, 10000, 0.5, 0.01, 100, 0.01, 1.0)
    assert result.volume == 0.5
    assert result.risk_budget == 50
    assert result.one_lot_loss == 100


def test_volume_below_minimum_is_rejected_not_rounded_up():
    result = calculate_risk_volume(FakeMT5(), "EURUSD", 0, 1.1, 1.09, 100, 0.5, 0.01, 100, 0.01, 1.0)
    assert result.volume is None
    assert "below broker minimum" in result.reason


def test_stops_must_be_on_correct_side_and_beyond_minimum_distance():
    assert validate_stops("BUY", 1.1, 1.09, 1.12, 0.0001, 10) is None
    assert "correct side" in validate_stops("BUY", 1.1, 1.11, 1.12, 0.0001, 10)
    assert "minimum stop distance" in validate_stops("BUY", 1.1, 1.0995, 1.12, 0.0001, 10)


def test_only_trade_enabled_demo_account_passes_guard():
    account = SimpleNamespace(trade_mode=0, trade_allowed=True, trade_expert=True)
    terminal = SimpleNamespace(connected=True, trade_allowed=True)
    assert demo_account_guard(account, terminal)[0] is True
    live = SimpleNamespace(trade_mode=2, trade_allowed=True, trade_expert=True)
    assert demo_account_guard(live, terminal)[0] is False
    assert demo_account_guard(account, SimpleNamespace(connected=True, trade_allowed=False))[0] is False
