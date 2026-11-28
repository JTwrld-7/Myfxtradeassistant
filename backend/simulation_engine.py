from __future__ import annotations

from datetime import datetime, timezone
from math import floor
from typing import Any, Callable


def _atr(candles: list[dict], index: int, period: int) -> float | None:
    if index < period:
        return None
    ranges = []
    for offset in range(index - period, index):
        candle = candles[offset]
        previous_close = candles[offset - 1]["close"] if offset else candle["open"]
        ranges.append(max(
            candle["high"] - candle["low"],
            abs(candle["high"] - previous_close),
            abs(candle["low"] - previous_close),
        ))
    return sum(ranges) / period


def _levels(
    action: str,
    entry: float,
    signal: dict,
    risk: dict,
    atr: float | None,
) -> tuple[float | None, float | None]:
    mode = risk["stop_target_mode"]
    if mode == "SIGNAL":
        return signal.get("stop_loss"), signal.get("take_profit")
    if mode == "PERCENT":
        stop_distance = entry * risk["stop_loss_pct"] / 100
        target_distance = entry * risk["take_profit_pct"] / 100
    else:
        if atr is None:
            return None, None
        stop_distance = atr * risk["atr_stop_multiplier"]
        target_distance = atr * risk["atr_target_multiplier"]
    if action == "BUY":
        return entry - stop_distance, entry + target_distance
    return entry + stop_distance, entry - target_distance


def run_simulation(
    request: dict[str, Any],
    risk: dict[str, Any],
    validate_signal: Callable[[Any, Any, float], list[str]],
    signal_model: Callable[..., Any],
    risk_model_factory: Callable[[dict[str, Any]], Any],
) -> dict[str, Any]:
    candles = [bar if isinstance(bar, dict) else bar.model_dump(mode="json") for bar in request["candles"]]
    signals = [signal if isinstance(signal, dict) else signal.model_dump(mode="json") for signal in request["signals"]]
    candles.sort(key=lambda item: item["time"])
    signals.sort(key=lambda item: item["timestamp"])
    by_time = [(datetime.fromisoformat(bar["time"].replace("Z", "+00:00")), bar) for bar in candles]
    signal_times = [(datetime.fromisoformat(item["timestamp"].replace("Z", "+00:00")), item) for item in signals]
    signal_index = 0
    trades: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    open_trades: list[dict[str, Any]] = []
    balance = float(request["initial_balance"])
    peak_equity = balance
    max_drawdown = 0.0
    day_trades: dict[str, int] = {}
    day_pnl: dict[str, float] = {}
    day_start_balance: dict[str, float] = {}
    day_open_unrealized: dict[str, float] = {}
    contract_size = float(request["contract_size"])
    lot_step = float(request["volume_step"])
    min_lot = float(request["volume_min"])
    max_lot = min(float(request["volume_max"]), risk["max_volume_lots"])
    max_lot = min(max_lot, risk["max_symbol_volume_lots"], risk["max_portfolio_volume_lots"])
    spread = float(request["spread_price"])
    point_size = float(request["point_size"])
    commission_per_lot = float(request["commission_per_lot"])
    max_age = risk["max_signal_age_seconds"]
    risk_settings = risk_model_factory(risk)

    def finish(position: dict, bar_time: datetime, price: float, reason: str) -> None:
        nonlocal balance
        direction = 1 if position["action"] == "BUY" else -1
        pnl = direction * (price - position["entry"]) * position["lots"] * contract_size
        pnl -= position["lots"] * commission_per_lot * 2
        position.update({
            "exit_time": bar_time.isoformat(),
            "exit_price": price,
            "close_reason": reason,
            "pnl": pnl,
            "balance_after": balance + pnl,
        })
        balance += pnl
        date_key = bar_time.astimezone(timezone.utc).date().isoformat()
        day_pnl[date_key] = day_pnl.get(date_key, 0.0) + pnl
        trades.append(position)

    for index, (bar_time, bar) in enumerate(by_time):
        day_key = bar_time.astimezone(timezone.utc).date().isoformat()
        day_start_balance.setdefault(day_key, balance)
        day_open_unrealized.setdefault(day_key, sum(
            ((float(bar["open"]) - (spread / 2 if position["action"] == "BUY" else -spread / 2)) - position["entry"])
            * position["lots"] * contract_size
            * (1 if position["action"] == "BUY" else -1)
            for position in open_trades
        ))
        still_open = []
        for position in open_trades:
            action = position["action"]
            stop_hit = bar["low"] <= position["stop_loss"] if action == "BUY" else bar["high"] >= position["stop_loss"]
            target_hit = bar["high"] >= position["take_profit"] if action == "BUY" else bar["low"] <= position["take_profit"]
            if stop_hit:
                exit_price = min(bar["open"], position["stop_loss"]) if action == "BUY" else max(bar["open"], position["stop_loss"])
                finish(position, bar_time, exit_price - spread / 2 if action == "BUY" else exit_price + spread / 2, "STOP_LOSS")
            elif target_hit:
                exit_price = max(bar["open"], position["take_profit"]) if action == "BUY" else min(bar["open"], position["take_profit"])
                finish(position, bar_time, exit_price - spread / 2 if action == "BUY" else exit_price + spread / 2, "TAKE_PROFIT")
            else:
                still_open.append(position)
        open_trades = still_open

        while signal_index < len(signal_times) and signal_times[signal_index][0] <= bar_time:
            signal_time, signal = signal_times[signal_index]
            signal_index += 1
            signal_id = str(signal["signal_id"])
            if signal_time > bar_time or (bar_time - signal_time).total_seconds() > max_age:
                rejected.append({"signal_id": signal_id, "reason": "Signal is stale at its next available candle"})
                continue
            timestamp_age = (bar_time - signal_time).total_seconds()
            if request["symbol"] not in risk["allowed_symbols"]:
                rejected.append({"signal_id": signal_id, "reason": "Symbol is not on the configured allowlist"})
                continue
            if spread / point_size > risk["max_spread_points"]:
                rejected.append({"signal_id": signal_id, "reason": "Configured spread exceeds the maximum allowed spread"})
                continue
            current_utc = bar_time.astimezone(timezone.utc).time()
            if risk["allowed_trading_sessions_utc"]:
                allowed = False
                for session in risk["allowed_trading_sessions_utc"]:
                    start_text, end_text = session.split("-")
                    start = datetime.strptime(start_text, "%H:%M").time()
                    end = datetime.strptime(end_text, "%H:%M").time()
                    allowed = allowed or (start <= current_utc < end if start < end else current_utc >= start or current_utc < end)
                if not allowed:
                    rejected.append({"signal_id": signal_id, "reason": "Signal is outside the configured UTC trading sessions"})
                    continue
            check = signal_model(
                signal_id=signal_id,
                symbol=request["symbol"],
                action=signal["action"],
                timeframe=request["timeframe"],
                timestamp=signal_time,
                entry=float(bar["open"]),
                stop_loss=signal.get("stop_loss"),
                take_profit=signal.get("take_profit"),
                confidence=signal.get("confidence"),
                strategy=signal.get("strategy"),
            )
            signal_atr = _atr(candles, index, risk["atr_period"])
            stop, target = _levels(signal["action"], float(bar["open"]), signal, risk, signal_atr)
            if stop is None or target is None or stop <= 0 or target <= 0:
                reason = "Not enough prior candles to calculate ATR levels" if risk["stop_target_mode"] == "ATR" else "Signal stop-loss and take-profit are required"
                rejected.append({"signal_id": signal_id, "reason": reason})
                continue
            entry = float(bar["open"]) + spread / 2 if signal["action"] == "BUY" else float(bar["open"]) - spread / 2
            check = check.model_copy(update={"entry": entry, "stop_loss": stop, "take_profit": target})
            reasons = validate_signal(check, risk_settings, timestamp_age)
            if reasons:
                rejected.append({"signal_id": signal_id, "reason": "; ".join(reasons)})
                continue
            opposite_trades = [position for position in open_trades if position["action"] != signal["action"]]
            remaining_count = len(open_trades) - len(opposite_trades)
            if remaining_count and not risk["allow_pyramiding"]:
                rejected.append({"signal_id": signal_id, "reason": "A position is already open for this symbol"})
                continue
            if remaining_count >= risk["max_open_positions"]:
                rejected.append({"signal_id": signal_id, "reason": "Maximum open-position limit reached"})
                continue
            if day_trades.get(day_key, 0) >= risk["max_trades_per_day"]:
                rejected.append({"signal_id": signal_id, "reason": "Maximum trades per UTC day reached"})
                continue
            daily_limit = day_start_balance[day_key] * risk["max_daily_loss_pct"] / 100
            unrealized = sum(
                ((float(bar["open"]) - (spread / 2 if position["action"] == "BUY" else -spread / 2)) - position["entry"])
                * position["lots"] * contract_size
                * (1 if position["action"] == "BUY" else -1)
                for position in open_trades
            )
            daily_equity_change = day_pnl.get(day_key, 0.0) + unrealized - day_open_unrealized[day_key]
            if daily_equity_change <= -daily_limit:
                rejected.append({"signal_id": signal_id, "reason": "Daily loss limit reached; no further paper trades"})
                continue
            current_symbol_volume = sum(position["lots"] for position in open_trades if position not in opposite_trades)
            remaining_symbol_volume = risk["max_symbol_volume_lots"] - current_symbol_volume
            remaining_portfolio_volume = risk["max_portfolio_volume_lots"] - current_symbol_volume
            available_volume = min(max_lot, remaining_symbol_volume, remaining_portfolio_volume)
            if available_volume < min_lot:
                rejected.append({"signal_id": signal_id, "reason": "Maximum symbol or portfolio volume reached"})
                continue
            stop_distance = abs(entry - stop)
            risk_cash = max(0.0, balance + unrealized) * risk["risk_per_trade_pct"] / 100
            loss_per_lot = (stop_distance + spread / 2) * contract_size + 2 * commission_per_lot
            lots_raw = min(risk_cash / loss_per_lot, available_volume)
            lots = floor(lots_raw / lot_step + 1e-10) * lot_step
            if lots < min_lot:
                rejected.append({"signal_id": signal_id, "reason": "Risk-based size is below the configured minimum lot"})
                continue
            lots = round(lots, 8)
            for position in opposite_trades:
                close_price = float(bar["open"]) - spread / 2 if position["action"] == "BUY" else float(bar["open"]) + spread / 2
                finish(position, bar_time, close_price, "REVERSED")
                open_trades.remove(position)
            day_trades[day_key] = day_trades.get(day_key, 0) + 1
            open_trades.append({
                "signal_id": signal_id,
                "symbol": request["symbol"],
                "action": signal["action"],
                "entry_time": bar_time.isoformat(),
                "entry": entry,
                "stop_loss": stop,
                "take_profit": target,
                "lots": lots,
                "risk_amount": loss_per_lot * lots,
            })

        unrealized = sum(
            (bar["close"] - position["entry"]) * position["lots"] * contract_size
            * (1 if position["action"] == "BUY" else -1)
            for position in open_trades
        )
        equity = balance + unrealized
        peak_equity = max(peak_equity, equity)
        max_drawdown = max(max_drawdown, peak_equity - equity)

    for signal_time, signal in signal_times[signal_index:]:
        rejected.append({
            "signal_id": str(signal["signal_id"]),
            "reason": "No candle exists at or after this signal timestamp",
        })

    if by_time:
        last_time, last_bar = by_time[-1]
        for position in open_trades:
            exit_price = float(last_bar["close"]) - spread / 2 if position["action"] == "BUY" else float(last_bar["close"]) + spread / 2
            finish(position, last_time, exit_price, "END_OF_DATA")
        equity = balance
        peak_equity = max(peak_equity, equity)
        max_drawdown = max(max_drawdown, peak_equity - equity)

    wins = [trade for trade in trades if trade["pnl"] > 0]
    losses = [trade for trade in trades if trade["pnl"] < 0]
    gross_profit = sum(trade["pnl"] for trade in wins)
    gross_loss = abs(sum(trade["pnl"] for trade in losses))
    return {
        "symbol": request["symbol"],
        "timeframe": request["timeframe"],
        "initial_balance": float(request["initial_balance"]),
        "final_balance": balance,
        "net_pnl": balance - float(request["initial_balance"]),
        "trade_count": len(trades),
        "win_rate_pct": len(wins) / len(trades) * 100 if trades else 0,
        "profit_factor": gross_profit / gross_loss if gross_loss else None,
        "max_drawdown": max_drawdown,
        "rejected_signal_count": len(rejected),
        "trades": trades,
        "rejected_signals": rejected,
        "assumptions": [
            "Signals execute at the first candle open at or after their signal timestamp.",
            "When stop-loss and take-profit are both touched in one candle, stop-loss is assumed first.",
            "Position size includes the configured stop distance, half-spread adverse stop fill and round-trip commission; user-supplied spread and commission are fixed.",
            "Gaps through stops can make realized loss exceed the planned per-trade risk amount.",
            "Slippage, swaps, financing, market impact, broker margin and currency conversion are not modeled.",
            "Broker symbol availability, liquidity filters and higher-timeframe confirmation are not modeled by this replay.",
            "The historical replay checks the shared signal rules, UTC sessions, spread, daily trade/loss caps, position count, pyramiding and configured size caps. Broker-specific margin, liquidity, higher-timeframe and exchange contract rules are not simulated.",
            "P/L is expressed in the symbol quote currency and is an estimate, not broker-verified performance.",
        ],
    }
