"""Pure helpers for MT5 order preflight and conservative volume sizing."""
from __future__ import annotations
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class VolumeResult:
    volume: float | None
    risk_budget: float
    one_lot_loss: float | None
    reason: str


def floor_volume_to_step(volume: float, step: float) -> float:
    if not math.isfinite(volume) or not math.isfinite(step) or volume <= 0 or step <= 0:
        return 0.0
    # Avoid floating-point rounding upward beyond the calculated risk budget.
    units = math.floor((volume + 1e-12) / step)
    return round(units * step, 8)


def calculate_risk_volume(mt5, symbol: str, order_type: int, entry: float, stop_loss: float,
                          equity: float, risk_pct: float, volume_min: float,
                          volume_max: float, volume_step: float, configured_max: float) -> VolumeResult:
    if equity <= 0 or risk_pct <= 0 or entry <= 0 or stop_loss <= 0 or entry == stop_loss:
        return VolumeResult(None, 0.0, None, "Invalid equity, risk percentage, entry, or stop-loss")
    one_lot_pnl = mt5.order_calc_profit(order_type, symbol, 1.0, entry, stop_loss)
    if one_lot_pnl is None or not math.isfinite(float(one_lot_pnl)):
        return VolumeResult(None, equity * risk_pct / 100.0, None, "Broker could not calculate one-lot stop-loss value")
    one_lot_loss = abs(float(one_lot_pnl))
    if one_lot_loss <= 0:
        return VolumeResult(None, equity * risk_pct / 100.0, one_lot_loss, "Stop-loss risk calculation is zero")
    risk_budget = equity * risk_pct / 100.0
    raw = min(risk_budget / one_lot_loss, volume_max, configured_max)
    volume = floor_volume_to_step(raw, volume_step)
    if volume < volume_min:
        return VolumeResult(None, risk_budget, one_lot_loss, "Calculated volume is below broker minimum; trade rejected to preserve risk limit")
    return VolumeResult(volume, risk_budget, one_lot_loss, "Risk-based volume calculated")


def validate_stops(action: str, price: float, sl: float, tp: float, point: float, stops_level: int) -> str | None:
    if point <= 0:
        return "Broker returned an invalid symbol point size"
    minimum_distance = max(0, stops_level) * point
    if action == "BUY":
        if sl >= price or tp <= price:
            return "BUY SL/TP are not on the correct side of the current market price"
    else:
        if sl <= price or tp >= price:
            return "SELL SL/TP are not on the correct side of the current market price"
    if abs(price - sl) < minimum_distance or abs(price - tp) < minimum_distance:
        return "SL or TP is inside the broker's minimum stop distance"
    return None
