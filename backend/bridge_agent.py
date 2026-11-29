"""Windows MT5 demo bridge agent for MyfxTradeassistant.

The agent never trades a REAL or CONTEST account. Orders require a manually
approved API job, fresh quotes, contract checks, risk-based sizing, margin
checks, daily/open-position limits, and MT5 order_check approval.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dt_time, timezone, timedelta
from typing import Any
from pathlib import Path
from dotenv import load_dotenv

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env.bridge")

from execution_guard import demo_account_guard, demo_connection_guard
from order_preflight import calculate_risk_volume, validate_stops

API_BASE_URL = os.getenv("MYFX_API_URL", "http://127.0.0.1:8000").rstrip("/")
BRIDGE_API_TOKEN = os.getenv("BRIDGE_API_TOKEN", "")
PERSONAL_CONNECTION = os.getenv("MYFX_PERSONAL_CONNECTION") == "1"
BRIDGE_ID = os.getenv("BRIDGE_ID", f"mt5-{socket.gethostname()}")
MT5_PATH = os.getenv("MT5_PATH", "")
MT5_LOGIN = os.getenv("MT5_LOGIN", "")
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "")
MT5_SERVER = os.getenv("MT5_SERVER", "")
POLL_SECONDS = max(1, int(os.getenv("BRIDGE_POLL_SECONDS", "3")))
HEARTBEAT_SECONDS = max(5, int(os.getenv("BRIDGE_HEARTBEAT_SECONDS", "10")))
MAGIC_NUMBER = int(os.getenv("MT5_MAGIC_NUMBER", "82610031"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("myfx-bridge")


class ApiClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url
        self.token = token

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        if PERSONAL_CONNECTION:
            path = path.replace("/api/v1/bridge/", "/api/v1/personal-mt5/", 1)
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "X-Bridge-Token": self.token},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"API returned HTTP {exc.code}: {body}") from None
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RuntimeError(f"API connection failed: {exc}") from None


def _account_trade_mode(account, mt5) -> str:
    value = getattr(account, "trade_mode", None)
    if value == getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", 0):
        return "DEMO"
    if value == getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", 1):
        return "CONTEST"
    if value == getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2):
        return "REAL"
    return "UNKNOWN"


def _heartbeat_payload(mt5, connected: bool, message: str = "") -> dict:
    terminal = mt5.terminal_info() if connected else None
    account = mt5.account_info() if connected else None
    valid, guard_message = demo_account_guard(account, terminal) if connected else (False, message or "MT5 terminal disconnected")
    if account is None:
        return {
            "bridge_id": BRIDGE_ID, "connected": False, "trade_allowed": False,
            "open_positions": 0,
            "message": message or "MT5 account information unavailable",
            "account_trade_mode": "UNKNOWN",
        }
    current_positions = mt5.positions_get()
    if current_positions is None:
        raise RuntimeError(f"Cannot read open positions for heartbeat: {mt5.last_error()}")
    stats: dict[str, Any] = {
        "daily_trade_count": None,
        "daily_realized_pnl": None,
        "floating_pnl": sum(float(getattr(p, "profit", 0.0)) + float(getattr(p, "swap", 0.0)) for p in current_positions),
        "closed_trade_count": None,
        "winning_trade_count": None,
        "profit_factor": None,
        "max_drawdown_pct": None,
    }
    try:
        daily_count, daily_pnl, _ = _get_daily_stats(mt5, account)
        stats["daily_trade_count"] = daily_count
        stats["daily_realized_pnl"] = daily_pnl
        stats.update(_get_performance_stats(mt5))
    except RuntimeError as exc:
        log.warning("Account performance statistics unavailable: %s", exc)
    return {
        "bridge_id": BRIDGE_ID,
        "connected": bool(terminal and getattr(terminal, "connected", False)),
        "open_positions": len(current_positions),
        "terminal_name": getattr(terminal, "name", None),
        "terminal_build": getattr(terminal, "build", None),
        "account_server": getattr(account, "server", None),
        "account_company": getattr(account, "company", None),
        "account_currency": getattr(account, "currency", None),
        "account_trade_mode": _account_trade_mode(account, mt5),
        "account_balance": float(account.balance),
        "account_equity": float(account.equity),
        "account_margin": float(account.margin),
        "account_free_margin": float(account.margin_free),
        "account_leverage": int(account.leverage),
        **stats,
        "trade_allowed": bool(valid and getattr(terminal, "trade_allowed", False)),
        "message": guard_message if not valid else (message or "Demo terminal connected"),
    }


def _get_daily_stats(mt5, account_info) -> tuple[int, float, float]:
    """Return entry-deal count, net closed PnL, and estimated day-start balance."""
    now = datetime.now(timezone.utc)
    start = datetime.combine(now.date(), dt_time.min, tzinfo=timezone.utc)
    deals = mt5.history_deals_get(start, now)
    if deals is None:
        raise RuntimeError(f"Cannot read today's MT5 deal history: {mt5.last_error()}")
    net = 0.0
    entries = 0
    for deal in deals:
        net += float(getattr(deal, "profit", 0.0))
        net += float(getattr(deal, "commission", 0.0))
        net += float(getattr(deal, "swap", 0.0))
        net += float(getattr(deal, "fee", 0.0))
        if getattr(deal, "entry", None) == getattr(mt5, "DEAL_ENTRY_IN", 0):
            entries += 1
    estimated_opening_balance = max(0.0, float(account_info.balance) - net)
    return entries, net, estimated_opening_balance


def _get_performance_stats(mt5) -> dict[str, int | float | None]:
    """Summarize closed MT5 deal history for dashboard reporting."""
    now = datetime.now(timezone.utc)
    deals = mt5.history_deals_get(now - timedelta(days=365), now)
    if deals is None:
        raise RuntimeError(f"Cannot read MT5 deal history: {mt5.last_error()}")
    close_entry_codes = {
        getattr(mt5, "DEAL_ENTRY_OUT", 1),
        getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
    }
    closed = []
    for deal in deals:
        if getattr(deal, "entry", None) not in close_entry_codes:
            continue
        pnl = (
            float(getattr(deal, "profit", 0.0))
            + float(getattr(deal, "commission", 0.0))
            + float(getattr(deal, "swap", 0.0))
            + float(getattr(deal, "fee", 0.0))
        )
        closed.append((int(getattr(deal, "time", 0)), pnl))
    closed.sort(key=lambda item: item[0])
    gross_profit = sum(pnl for _, pnl in closed if pnl > 0)
    gross_loss = abs(sum(pnl for _, pnl in closed if pnl < 0))
    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for _, pnl in closed:
        cumulative += pnl
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
    account = mt5.account_info()
    balance = float(getattr(account, "balance", 0.0) or 0.0)
    return {
        "closed_trade_count": len(closed),
        "winning_trade_count": sum(1 for _, pnl in closed if pnl > 0),
        "profit_factor": gross_profit / gross_loss if gross_loss > 0 else None,
        "max_drawdown_pct": (max_drawdown / balance * 100.0) if balance > 0 else None,
    }


def publish_market_catalog(mt5, api: ApiClient) -> bool:
    connected, _ = demo_connection_guard(mt5.account_info(), mt5.terminal_info())
    if not connected:
        return False
    symbols = mt5.symbols_get()
    if not symbols:
        return False
    api.request("POST", "/api/v1/bridge/market/symbols", {
        "bridge_id": BRIDGE_ID,
        "instruments": [
            {"symbol": item.name, "folder": item.path.rpartition("\\")[0][:160],
             "description": item.description[:200]}
            for item in symbols if re.fullmatch(r"[A-Za-z0-9._/!+\-#$&=]{1,32}", item.name)
        ],
    })
    return True


def publish_market_data(mt5, api: ApiClient, config: dict) -> None:
    """Send current broker quotes and actual MT5 candles to the API."""
    account = mt5.account_info()
    terminal = mt5.terminal_info()
    safe, reason = demo_connection_guard(account, terminal)
    if not safe:
        log.info("Market feed skipped: %s", reason)
        return

    timeframes = {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "H1": mt5.TIMEFRAME_H1,
    }
    allowed_symbols = config.get("risk_settings", {}).get("allowed_symbols", [])
    requests = api.request("GET", f"/api/v1/bridge/market/watch?{urllib.parse.urlencode({'bridge_id': BRIDGE_ID})}")
    selected = {symbol: set(timeframes) for symbol in allowed_symbols}
    for row in requests:
        selected.setdefault(row["symbol"], set()).add(row["timeframe"])
    for symbol, requested in selected.items():
        if not mt5.symbol_select(symbol, True):
            continue
        info = mt5.symbol_info(symbol)
        if info is None:
            continue
        tick = mt5.symbol_info_tick(symbol)
        has_quote = tick is not None and 0 < tick.bid <= tick.ask
        quote_at = datetime.fromtimestamp(tick.time, timezone.utc).isoformat() if has_quote and tick.time > 0 else None
        for timeframe_name, timeframe_value in timeframes.items():
            if timeframe_name not in requested:
                continue
            rates = mt5.copy_rates_from_pos(symbol, timeframe_value, 0, 100)
            if rates is None or len(rates) == 0:
                continue
            candles = []
            for rate in rates:
                candles.append({
                    "time": datetime.fromtimestamp(int(rate["time"]), timezone.utc).isoformat(),
                    "open": float(rate["open"]),
                    "high": float(rate["high"]),
                    "low": float(rate["low"]),
                    "close": float(rate["close"]),
                })
            api.request("POST", "/api/v1/bridge/market", {
                "bridge_id": BRIDGE_ID,
                "symbol": symbol,
                "timeframe": timeframe_name,
                "price_digits": int(info.digits),
                "bid": float(tick.bid) if has_quote else None,
                "ask": float(tick.ask) if has_quote else None,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "quote_at": quote_at,
                "candles": candles,
            })


def publish_positions(mt5, api: ApiClient) -> None:
    account = mt5.account_info()
    terminal = mt5.terminal_info()
    safe, reason = demo_connection_guard(account, terminal)
    if not safe:
        log.info("Position synchronization skipped: %s", reason)
        return
    positions = mt5.positions_get()
    if positions is None:
        raise RuntimeError(f"Cannot read open positions: {mt5.last_error()}")
    items = []
    for position in positions:
        items.append({
            "ticket": str(position.ticket),
            "symbol": str(position.symbol),
            "action": "BUY" if int(position.type) == int(mt5.POSITION_TYPE_BUY) else "SELL",
            "volume": float(position.volume),
            "entry_price": float(position.price_open),
            "current_price": float(position.price_current),
            "stop_loss": float(position.sl) if float(position.sl) > 0 else None,
            "take_profit": float(position.tp) if float(position.tp) > 0 else None,
            "floating_pnl": float(position.profit),
            "swap": float(position.swap),
            "opened_at": datetime.fromtimestamp(int(position.time), timezone.utc).isoformat(),
        })
    api.request("POST", "/api/v1/bridge/positions", {
        "bridge_id": BRIDGE_ID,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "positions": items,
    })


def _reject(api: ApiClient, job: dict, reason: str, retcode: int | None = None) -> None:
    api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
        "bridge_id": BRIDGE_ID,
        "outcome": "REJECTED",
        "reason": reason[:500],
        "broker_retcode": retcode,
    })
    log.warning("Job %s rejected: %s", job["id"], reason)


def close_reversal_positions(mt5, api: ApiClient, job: dict, positions: list, symbol_info, filling: int, deviation: int) -> list[str] | None:
    """Close opposite symbol positions before a reversal; never open after uncertainty."""
    closed: list[str] = []
    for position in positions:
        tick = mt5.symbol_info_tick(position.symbol)
        if tick is None:
            _reject(api, job, f"Cannot quote {position.symbol} to close the opposite position")
            return None
        is_buy_position = int(position.type) == int(getattr(mt5, "POSITION_TYPE_BUY", 0))
        close_type = mt5.ORDER_TYPE_SELL if is_buy_position else mt5.ORDER_TYPE_BUY
        close_price = float(tick.bid if is_buy_position else tick.ask)
        ticket = str(getattr(position, "ticket", "unknown"))
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": position.symbol,
            "position": int(position.ticket),
            "volume": float(position.volume),
            "type": close_type,
            "price": round(close_price, int(symbol_info.digits)),
            "deviation": deviation,
            "magic": MAGIC_NUMBER,
            "comment": f"MyfxTA:{job['id']}:reverse:{ticket}",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        result = mt5.order_send(request)
        if result is None:
            api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
                "bridge_id": BRIDGE_ID,
                "outcome": "UNKNOWN",
                "reason": f"Reversal close for position {ticket} has uncertain status; no new entry sent. Reconcile manually.",
            })
            log.error("Job %s reversal close is UNKNOWN; no new position will be opened", job["id"])
            return None
        accepted = {
            int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)),
            int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010)),
        }
        if int(getattr(result, "retcode", -1)) not in accepted:
            _reject(api, job, f"Reversal close for position {ticket} failed: {getattr(result, 'comment', 'unknown reason')}", int(getattr(result, "retcode", -1)))
            return None
        closed.append(ticket)
    return closed


def derive_stop_target(mt5, action: str, entry: float, settings: dict, info) -> tuple[float, float]:
    mode = settings.get("stop_target_mode", "SIGNAL")
    if mode == "SIGNAL":
        raise ValueError("Signal stop-loss and take-profit are required in SIGNAL mode")
    if mode == "PERCENT":
        stop_distance = entry * float(settings["stop_loss_pct"]) / 100.0
        target_distance = entry * float(settings["take_profit_pct"]) / 100.0
    elif mode == "ATR":
        timeframe_names = {"M1": "TIMEFRAME_M1", "M5": "TIMEFRAME_M5", "M15": "TIMEFRAME_M15", "H1": "TIMEFRAME_H1"}
        timeframe = getattr(mt5, timeframe_names[settings["atr_timeframe"]])
        period = int(settings["atr_period"])
        rates = mt5.copy_rates_from_pos(info.name, timeframe, 1, period + 1)
        if rates is None or len(rates) < period + 1:
            raise ValueError("Not enough closed bars to calculate ATR stops")
        true_ranges = []
        for index in range(1, len(rates)):
            high = float(rates[index]["high"])
            low = float(rates[index]["low"])
            previous_close = float(rates[index - 1]["close"])
            true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        atr = sum(true_ranges[-period:]) / period
        if atr <= 0:
            raise ValueError("ATR calculation returned an invalid range")
        stop_distance = atr * float(settings["atr_stop_multiplier"])
        target_distance = atr * float(settings["atr_target_multiplier"])
    else:
        raise ValueError(f"Unsupported stop/target mode: {mode}")

    if action == "BUY":
        stop, target = entry - stop_distance, entry + target_distance
    else:
        stop, target = entry + stop_distance, entry - target_distance
    return round(stop, int(info.digits)), round(target, int(info.digits))


def is_within_trading_session(now: datetime, sessions: list[str]) -> bool:
    if not sessions:
        return True
    current = now.hour * 60 + now.minute
    for session in sessions:
        start_text, end_text = session.split("-", 1)
        start_hour, start_minute = (int(value) for value in start_text.split(":"))
        end_hour, end_minute = (int(value) for value in end_text.split(":"))
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        in_session = start <= current < end if start < end else (current >= start or current < end)
        if in_session:
            return True
    return False


def execute_job(mt5, api: ApiClient, job: dict, config: dict) -> None:
    """Perform one non-retrying demo order attempt; report uncertain sends as UNKNOWN."""
    # Re-read server-side control state at the start of each job. A pause/stop
    # may have been activated after the batch was claimed.
    config = api.request("GET", "/api/v1/bridge/config")
    expected_mode = job.get("source", "MANUAL")
    if not config.get("demo_execution_enabled") or config.get("mode") != expected_mode or config.get("emergency_stop"):
        _reject(api, job, "Server mode/safety gate changed after job claim; no order sent")
        return
    settings = config["risk_settings"]
    signal_time = datetime.fromisoformat(job["signal_timestamp"]).astimezone(timezone.utc)
    signal_age = (datetime.now(timezone.utc) - signal_time).total_seconds()
    max_age = min(int(settings["max_signal_age_seconds"]), int(config["max_signal_age_seconds"]))
    if signal_age < -30 or signal_age > max_age:
        _reject(api, job, "Signal exceeded maximum age before broker execution")
        return
    account = mt5.account_info()
    terminal = mt5.terminal_info()
    safe, why = demo_account_guard(account, terminal)
    if not safe:
        _reject(api, job, why)
        return

    symbol = job["symbol"]
    if symbol not in settings["allowed_symbols"]:
        _reject(api, job, "Symbol is no longer on the configured allowlist")
        return
    if not mt5.symbol_select(symbol, True):
        _reject(api, job, f"Broker symbol is unavailable or cannot be selected: {symbol}")
        return
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        _reject(api, job, "Broker symbol contract or quote is unavailable")
        return
    point = float(info.point)
    if point <= 0 or not tick.bid or not tick.ask or tick.ask < tick.bid:
        _reject(api, job, "Broker returned an invalid bid/ask quote")
        return
    quote_age = time.time() - float(tick.time)
    if quote_age > 60 or quote_age < -10:
        _reject(api, job, f"Broker quote is stale or future-dated ({quote_age:.1f}s)")
        return
    if not is_within_trading_session(datetime.now(timezone.utc), settings.get("allowed_trading_sessions_utc", [])):
        _reject(api, job, "Current UTC time is outside the configured trading sessions")
        return
    spread_points = (float(tick.ask) - float(tick.bid)) / point
    if spread_points > settings["max_spread_points"]:
        _reject(api, job, f"Spread {spread_points:.1f} points exceeds limit {settings['max_spread_points']}")
        return

    action = job["action"]
    trade_mode = int(info.trade_mode)
    full_mode = getattr(mt5, "SYMBOL_TRADE_MODE_FULL", 4)
    long_only = getattr(mt5, "SYMBOL_TRADE_MODE_LONGONLY", 1)
    short_only = getattr(mt5, "SYMBOL_TRADE_MODE_SHORTONLY", 2)
    if trade_mode not in {full_mode, long_only, short_only}:
        _reject(api, job, "Broker symbol is disabled or close-only; new positions are not permitted")
        return
    if action == "BUY" and trade_mode == short_only:
        _reject(api, job, "Broker symbol contract currently permits sell orders only")
        return
    if action == "SELL" and trade_mode == long_only:
        _reject(api, job, "Broker symbol contract currently permits buy orders only")
        return
    if settings.get("min_recent_tick_volume", 0) > 0:
        recent_rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, 1)
        if recent_rates is None or len(recent_rates) == 0:
            _reject(api, job, "Recent broker volume data is unavailable for the configured liquidity check")
            return
        if int(recent_rates[-1]["tick_volume"]) < int(settings["min_recent_tick_volume"]):
            _reject(api, job, "Recent tick volume is below the configured liquidity threshold")
            return

    order_type = mt5.ORDER_TYPE_BUY if action == "BUY" else mt5.ORDER_TYPE_SELL
    price = round(float(tick.ask if action == "BUY" else tick.bid), int(info.digits))
    try:
        if settings.get("stop_target_mode", "SIGNAL") == "SIGNAL":
            if job.get("stop_loss") is None or job.get("take_profit") is None:
                _reject(api, job, "Signal is missing stop-loss or take-profit")
                return
            stop, target = round(float(job["stop_loss"]), int(info.digits)), round(float(job["take_profit"]), int(info.digits))
        else:
            stop, target = derive_stop_target(mt5, action, float(job["entry"]), settings, info)
            rr = abs(target - float(job["entry"])) / abs(float(job["entry"]) - stop)
            if rr < float(settings["min_reward_risk"]):
                _reject(api, job, "Calculated stop/target levels are below the minimum reward/risk ratio")
                return
    except (KeyError, TypeError, ValueError) as exc:
        _reject(api, job, f"Could not calculate stop/target levels: {exc}")
        return
    deviation = abs(price - float(job["entry"])) / point
    if deviation > settings["max_entry_deviation_points"]:
        _reject(api, job, f"Market moved {deviation:.1f} points from signal entry; limit is {settings['max_entry_deviation_points']}")
        return

    if action == "BUY":
        if stop >= float(tick.bid) or target <= float(tick.ask):
            _reject(api, job, "BUY SL/TP are invalid relative to current bid/ask")
            return
    else:
        if stop <= float(tick.ask) or target >= float(tick.bid):
            _reject(api, job, "SELL SL/TP are invalid relative to current bid/ask")
            return
    stop_reference = float(tick.bid if action == "BUY" else tick.ask)
    stop_error = validate_stops(action, stop_reference, stop, target, point, int(info.trade_stops_level))
    if stop_error:
        _reject(api, job, stop_error)
        return

    positions = mt5.positions_get()
    if positions is None:
        _reject(api, job, f"Cannot inspect open positions: {mt5.last_error()}")
        return
    same_direction_positions = []
    opposite_positions = []
    for position in positions:
        if position.symbol != symbol:
            continue
        position_is_buy = int(position.type) == int(getattr(mt5, "POSITION_TYPE_BUY", 0))
        if (action == "BUY") == position_is_buy:
            same_direction_positions.append(position)
        else:
            opposite_positions.append(position)
    if same_direction_positions and not settings.get("allow_pyramiding", False):
        _reject(api, job, f"Duplicate {action} position already exists for {symbol}; pyramiding is disabled")
        return
    projected_positions = len(positions) - len(opposite_positions) + 1
    if projected_positions > settings["max_open_positions"]:
        _reject(api, job, f"Open position cap would be exceeded ({projected_positions}/{settings['max_open_positions']})")
        return
    if settings.get("higher_timeframe_filter_enabled", False):
        higher_rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_H1, 0, 2)
        if higher_rates is None or len(higher_rates) < 2:
            _reject(api, job, "Higher-timeframe trend data is unavailable")
            return
        previous_close = float(higher_rates[-2]["close"])
        latest_close = float(higher_rates[-1]["close"])
        if (action == "BUY" and latest_close <= previous_close) or (action == "SELL" and latest_close >= previous_close):
            _reject(api, job, "Signal conflicts with the configured H1 trend confirmation")
            return
    daily_trades, daily_net, day_start_balance = _get_daily_stats(mt5, account)
    if daily_trades >= settings["max_trades_per_day"]:
        _reject(api, job, f"Daily trade cap reached ({daily_trades}/{settings['max_trades_per_day']})")
        return
    daily_equity_pnl = float(account.equity) - day_start_balance
    daily_loss_limit = day_start_balance * settings["max_daily_loss_pct"] / 100.0
    if daily_equity_pnl <= -daily_loss_limit:
        api.request("POST", "/api/v1/bridge/circuit-breaker")
        _reject(api, job, f"Daily equity loss limit reached ({daily_equity_pnl:.2f} {account.currency})")
        return
    if float(account.equity) <= 0 or (not opposite_positions and
            float(account.margin_free) < float(account.equity) * settings["min_free_margin_pct"] / 100.0):
        _reject(api, job, "Free margin is below the configured equity percentage floor")
        return

    volume_result = calculate_risk_volume(
        mt5, symbol, order_type, price, stop, float(account.equity),
        float(settings["risk_per_trade_pct"]), float(info.volume_min),
        float(info.volume_max), float(info.volume_step), float(settings["max_volume_lots"]),
    )
    if volume_result.volume is None:
        _reject(api, job, volume_result.reason)
        return
    volume = volume_result.volume
    current_symbol_volume = sum(float(p.volume) for p in positions if p.symbol == symbol)
    reversal_volume = sum(float(p.volume) for p in opposite_positions)
    projected_symbol_volume = current_symbol_volume - reversal_volume + volume
    projected_portfolio_volume = sum(float(p.volume) for p in positions) - reversal_volume + volume
    if projected_symbol_volume > float(settings.get("max_symbol_volume_lots", 2.0)):
        _reject(api, job, "Projected symbol exposure exceeds the configured lot cap")
        return
    if projected_portfolio_volume > float(settings.get("max_portfolio_volume_lots", 5.0)):
        _reject(api, job, "Projected portfolio exposure exceeds the configured lot cap")
        return
    margin_required = mt5.order_calc_margin(order_type, symbol, volume, price)
    if margin_required is None or not float(margin_required) >= 0:
        _reject(api, job, "Broker could not calculate required margin")
        return
    if (not opposite_positions and
            float(account.margin_free) - float(margin_required) < float(account.equity) * settings["min_free_margin_pct"] / 100.0):
        _reject(api, job, "Projected free margin after order would fall below the configured floor")
        return

    supported = int(getattr(info, "filling_mode", 0))
    if supported & int(getattr(mt5, "SYMBOL_FILLING_FOK", 1)):
        filling = mt5.ORDER_FILLING_FOK
    elif supported & int(getattr(mt5, "SYMBOL_FILLING_IOC", 2)):
        filling = mt5.ORDER_FILLING_IOC
    elif int(getattr(info, "trade_exemode", -1)) != getattr(mt5, "SYMBOL_TRADE_EXECUTION_MARKET", 2):
        filling = mt5.ORDER_FILLING_RETURN
    else:
        _reject(api, job, "Broker does not advertise a supported market-order filling policy")
        return
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "sl": stop,
        "tp": target,
        "deviation": int(settings["max_slippage_points"]),
        "magic": MAGIC_NUMBER,
        "comment": f"MyfxTA:{job['id']}",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }
    checked = mt5.order_check(request)
    if checked is None:
        _reject(api, job, f"MT5 order_check returned no result: {mt5.last_error()}")
        return
    check_code = int(getattr(checked, "retcode", -1))
    if check_code != 0:
        _reject(api, job, f"MT5 order_check rejected request: {getattr(checked, 'comment', 'unknown reason')}", check_code)
        return

    # Recheck both API stop state and the actual terminal account after order_check,
    # immediately before the single broker submission attempt.
    latest_config = api.request("GET", "/api/v1/bridge/config")
    if (not latest_config.get("demo_execution_enabled") or latest_config.get("mode") != expected_mode
            or latest_config.get("emergency_stop")):
        _reject(api, job, "Server safety gate changed immediately before order submission")
        return
    if latest_config.get("risk_settings") != settings:
        _reject(api, job, "Risk settings changed during preflight; signal must be reviewed and approved again")
        return
    final_safe, final_reason = demo_account_guard(mt5.account_info(), mt5.terminal_info())
    if not final_safe:
        _reject(api, job, f"Final MT5 account guard blocked order: {final_reason}")
        return

    closed_tickets = close_reversal_positions(
        mt5, api, job, opposite_positions, info, filling, int(settings["max_slippage_points"])
    )
    if closed_tickets is None:
        return
    if closed_tickets:
        latest_config = api.request("GET", "/api/v1/bridge/config")
        if (not latest_config.get("demo_execution_enabled") or latest_config.get("mode") != expected_mode
                or latest_config.get("emergency_stop") or latest_config.get("risk_settings") != settings):
            _reject(api, job, "Opposite position closed, but API safety settings changed before reversal entry; no new position sent")
            return
        final_safe, final_reason = demo_account_guard(mt5.account_info(), mt5.terminal_info())
        if not final_safe:
            _reject(api, job, f"Opposite position closed, but final demo account guard blocked reversal entry: {final_reason}")
            return
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            _reject(api, job, "Opposite position closed, but a fresh quote is unavailable; no reversal entry sent")
            return
        price = round(float(tick.ask if action == "BUY" else tick.bid), int(info.digits))
        deviation = abs(price - float(job["entry"])) / point
        if deviation > settings["max_entry_deviation_points"]:
            _reject(api, job, "Opposite position closed, but price moved outside the entry deviation limit; no reversal entry sent")
            return
        if action == "BUY" and (stop >= float(tick.bid) or target <= float(tick.ask)):
            _reject(api, job, "Opposite position closed, but BUY stop/target is no longer valid at the current quote")
            return
        if action == "SELL" and (stop <= float(tick.ask) or target >= float(tick.bid)):
            _reject(api, job, "Opposite position closed, but SELL stop/target is no longer valid at the current quote")
            return
        stop_error = validate_stops(
            action, float(tick.bid if action == "BUY" else tick.ask),
            stop, target, point, int(info.trade_stops_level),
        )
        if stop_error:
            _reject(api, job, f"Opposite position closed, but updated stop/target is invalid: {stop_error}")
            return
        margin_required = mt5.order_calc_margin(order_type, symbol, volume, price)
        account = mt5.account_info()
        if (margin_required is None or account is None or account.equity <= 0
                or float(account.margin_free) - float(margin_required) < float(account.equity) * settings["min_free_margin_pct"] / 100.0):
            _reject(api, job, "Opposite position closed, but projected margin check blocked reversal entry")
            return
        request["price"] = price
        checked = mt5.order_check(request)
        if checked is None or int(getattr(checked, "retcode", -1)) != 0:
            _reject(api, job, "Opposite position closed, but final MT5 order_check blocked reversal entry")
            return

    result = mt5.order_send(request)
    if result is None:
        # A missing result may mean the terminal/broker received the request but the
        # client did not receive the response. Never blindly retry this job.
        api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
            "bridge_id": BRIDGE_ID, "outcome": "UNKNOWN",
            "reason": f"order_send returned no result ({mt5.last_error()}); inspect MT5 history before any retry.",
        })
        log.error("Job %s result is UNKNOWN; manual broker-history reconciliation required", job["id"])
        return

    accepted_codes = {
        getattr(mt5, "TRADE_RETCODE_DONE", 10009),
        getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010),
    }
    retcode = int(getattr(result, "retcode", -1))
    if retcode == getattr(mt5, "TRADE_RETCODE_PLACED", 10008):
        api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
            "bridge_id": BRIDGE_ID, "outcome": "UNKNOWN",
            "broker_order_id": str(getattr(result, "order", "") or "") or None,
            "reason": "Broker acknowledged placement but fill is not confirmed; reconciling against deal/position history.",
            "broker_retcode": retcode,
        })
        log.warning("Job %s accepted as placed but not confirmed filled; reconciliation required", job["id"])
    elif retcode in accepted_codes:
        api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
            "bridge_id": BRIDGE_ID,
            "outcome": "EXECUTED",
            "broker_order_id": str(getattr(result, "order", "") or "") or None,
            "broker_deal_id": str(getattr(result, "deal", "") or "") or None,
            "volume": float(getattr(result, "volume", volume) or volume),
            "executed_price": float(getattr(result, "price", price) or price),
            "reason": (f"Reversal closed position(s) {', '.join(closed_tickets)}; " if closed_tickets else "")
                      + str(getattr(result, "comment", "Demo order accepted"))[:500],
            "broker_retcode": retcode,
        })
        log.info("Job %s filled on DEMO account: %s %s lots", job["id"], action, volume)
    else:
        _reject(api, job, f"Broker rejected order: {getattr(result, 'comment', 'unknown reason')}", retcode)


def reconcile_unknown_jobs(mt5, api: ApiClient) -> None:
    """Resolve an uncertain send only when broker history contains its unique comment."""
    params = urllib.parse.urlencode({"bridge_id": BRIDGE_ID})
    response = api.request("GET", f"/api/v1/bridge/reconciliation?{params}")
    if not response.get("jobs"):
        return
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=7)
    deals = mt5.history_deals_get(start, now) or ()
    positions = mt5.positions_get() or ()
    for job in response["jobs"]:
        marker = f"MyfxTA:{job['id']}"
        matches = []
        for item in (*deals, *positions):
            if str(getattr(item, "comment", "")) == marker:
                matches.append(item)
        if not matches:
            # Absence from the current history response is not proof that no order
            # reached the broker. Keep this job unresolved and never resubmit it.
            log.warning("Job %s remains UNKNOWN: no matching broker record found yet", job["id"])
            continue
        order = next((x for x in matches if getattr(x, "order", None)), matches[0])
        deal_id = next((str(getattr(x, "ticket")) for x in matches if hasattr(x, "profit") and getattr(x, "ticket", None)), None)
        order_id = next((str(getattr(x, "ticket")) for x in matches if hasattr(x, "volume_initial") and getattr(x, "ticket", None)), None)
        volume = getattr(order, "volume_current", None) or getattr(order, "volume_initial", None) or getattr(order, "volume", None)
        price = getattr(order, "price_current", None) or getattr(order, "price_open", None) or getattr(order, "price", None)
        api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
            "bridge_id": BRIDGE_ID,
            "outcome": "EXECUTED",
            "broker_order_id": order_id,
            "broker_deal_id": deal_id,
            "volume": float(volume) if volume else None,
            "executed_price": float(price) if price else None,
            "reason": "Reconciled from MT5 broker history using unique MyfxTA job comment",
            "reconciled": True,
        })
        log.warning("Job %s reconciled as executed from broker history", job["id"])


def main() -> int:
    if not BRIDGE_API_TOKEN:
        log.error("BRIDGE_API_TOKEN is required")
        return 2
    if not API_BASE_URL.startswith("https://") and "localhost" not in API_BASE_URL and "127.0.0.1" not in API_BASE_URL:
        log.error("Use HTTPS for a non-local MYFX_API_URL")
        return 2
    try:
        import MetaTrader5 as mt5
    except ImportError:
        log.error("MetaTrader5 package missing. Install on Windows with: pip install MetaTrader5")
        return 2

    initialize_args: dict[str, Any] = {}
    if MT5_PATH:
        initialize_args["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        initialize_args.update(login=int(MT5_LOGIN), password=MT5_PASSWORD, server=MT5_SERVER)
    api = ApiClient(API_BASE_URL, BRIDGE_API_TOKEN)
    last_heartbeat = 0.0
    last_market_update = 0.0
    last_catalog_update = None
    last_reconcile = 0.0
    attached = False
    try:
        while True:
            current = time.monotonic()
            if current - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = current
                try:
                    terminal = mt5.terminal_info() if attached else None
                    if terminal is None or not terminal.connected or mt5.account_info() is None:
                        if attached:
                            mt5.shutdown()
                        attached = mt5.initialize(timeout=8000, **initialize_args)
                        last_catalog_update = None
                    if PERSONAL_CONNECTION:
                        account = mt5.account_info() if attached else None
                        terminal = mt5.terminal_info() if attached else None
                        safe, message = demo_connection_guard(account, terminal)
                        heartbeat = {
                            "bridge_id": BRIDGE_ID, "connected": safe,
                            "account_trade_mode": _account_trade_mode(account, mt5),
                        }
                        api.request("POST", "/api/v1/bridge/heartbeat", heartbeat)
                        if safe:
                            log.info("Connected to Myfx. Keep this window and MT5 open.")
                        else:
                            log.info("Waiting for your MT5 demo account: %s", message)
                    else:
                        heartbeat = _heartbeat_payload(mt5, attached)
                        api.request("POST", "/api/v1/bridge/heartbeat", heartbeat)
                        if heartbeat["connected"]:
                            publish_positions(mt5, api)
                    if heartbeat.get("account_trade_mode") != "DEMO":
                        log.error("SAFETY BLOCK: bridge account mode is %s; only DEMO is accepted", heartbeat.get("account_trade_mode"))
                except Exception as exc:
                    log.warning("Heartbeat failed: %s", exc)
            try:
                if not PERSONAL_CONNECTION and current - last_reconcile >= 30:
                    try:
                        reconcile_unknown_jobs(mt5, api)
                    except Exception as exc:
                        log.warning("Broker reconciliation check failed: %s", exc)
                    last_reconcile = current
                config = {} if PERSONAL_CONNECTION else api.request("GET", "/api/v1/bridge/config")
                if last_catalog_update is None or current - last_catalog_update >= 600:
                    try:
                        if publish_market_catalog(mt5, api):
                            last_catalog_update = current
                    except Exception as exc:
                        log.warning("MT5 instrument catalog update failed: %s", exc)
                if current - last_market_update >= 5:
                    try:
                        publish_market_data(mt5, api, config)
                    except Exception as exc:
                        log.warning("MT5 market data update failed: %s", exc)
                    last_market_update = current
                if config.get("demo_execution_enabled") and config.get("mode") in {"MANUAL", "AUTO_DEMO"} and not config.get("emergency_stop"):
                    params = urllib.parse.urlencode({"bridge_id": BRIDGE_ID})
                    batch = api.request("GET", f"/api/v1/bridge/jobs?{params}")
                    for job in batch.get("jobs", []):
                        try:
                            execute_job(mt5, api, job, config)
                        except Exception as exc:
                            # Avoid automatic retries if exception occurred during/after order_send.
                            log.exception("Unhandled job error for %s: %s", job.get("id"), exc)
                            try:
                                api.request("POST", f"/api/v1/bridge/jobs/{job['id']}/result", {
                                    "bridge_id": BRIDGE_ID, "outcome": "UNKNOWN",
                                    "reason": "Bridge crashed during processing; inspect broker order/deal history before any retry.",
                                })
                            except Exception:
                                log.error("Could not report uncertain job %s; leave it claimed for manual reconciliation", job.get("id"))
                time.sleep(POLL_SECONDS)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                log.warning("Bridge cycle failed: %s", exc)
                time.sleep(max(POLL_SECONDS, 5))
    except KeyboardInterrupt:
        log.info("Stopping bridge agent")
    finally:
        mt5.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
