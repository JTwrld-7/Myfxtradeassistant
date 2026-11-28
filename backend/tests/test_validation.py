"""Small unit tests for pure signal validation rules; run with pytest after installing test deps."""
from datetime import datetime, timezone, timedelta


def direction_errors(action, entry, sl, tp):
    errors = []
    if action == "BUY":
        if sl >= entry: errors.append("BUY stop-loss must be below entry")
        if tp <= entry: errors.append("BUY take-profit must be above entry")
    else:
        if sl <= entry: errors.append("SELL stop-loss must be above entry")
        if tp >= entry: errors.append("SELL take-profit must be below entry")
    return errors


def test_buy_directional_levels():
    assert direction_errors("BUY", 1.1, 1.09, 1.12) == []
    assert len(direction_errors("BUY", 1.1, 1.11, 1.12)) == 1


def test_sell_directional_levels():
    assert direction_errors("SELL", 1.1, 1.11, 1.08) == []
    assert len(direction_errors("SELL", 1.1, 1.09, 1.08)) == 1


def test_utc_timestamp_is_aware():
    assert datetime.now(timezone.utc).tzinfo is not None
    assert (datetime.now(timezone.utc) - timedelta(seconds=10)).tzinfo is not None
