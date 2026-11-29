"""MyfxTradeassistant API.

TradingView intake, risk gates, demo-only MT5 job queue, dashboard API, and bridge API.
Live-account execution is intentionally unsupported.
"""
from __future__ import annotations

import hmac
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
import hashlib
import json
import os
import re
import sqlite3
import secrets
import subprocess
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import Lock
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from dotenv import load_dotenv
from fastapi.staticfiles import StaticFiles

from crypto_market import public_market_preview, router as crypto_router
from simulation_engine import run_simulation

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env")
DB_PATH = Path(os.getenv("MYFX_DB_PATH", "myfxtradeassistant.db")).expanduser()
if not DB_PATH.is_absolute():
    DB_PATH = APP_DIR / DB_PATH
CLOUD_DATABASE_URL = os.getenv("TURSO_DATABASE_URL", "")
CLOUD_DATABASE_TOKEN = os.getenv("TURSO_AUTH_TOKEN", "")
WEBHOOK_SECRET = os.getenv("TRADINGVIEW_WEBHOOK_SECRET", "")
AUTH_BOOTSTRAP_TOKEN = os.getenv("AUTH_BOOTSTRAP_TOKEN", "")
AUTH_SESSION_HOURS = max(1, int(os.getenv("AUTH_SESSION_HOURS", "12")))
BRIDGE_API_TOKEN = os.getenv("BRIDGE_API_TOKEN", "")
MAX_SIGNAL_AGE_SECONDS = int(os.getenv("MAX_SIGNAL_AGE_SECONDS", "300"))
DEMO_EXECUTION_ENABLED = os.getenv("DEMO_EXECUTION_ENABLED", "false").lower() == "true"
BRIDGE_ONLINE_SECONDS = int(os.getenv("BRIDGE_ONLINE_SECONDS", "45"))

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield

app = FastAPI(
    title="MyfxTradeassistant API",
    version="1.0.0",
    description="TradingView signal validation and demo-only MT5 bridge orchestration. Live-account execution is not supported.",
    lifespan=lifespan,
)

@app.exception_handler(RequestValidationError)
async def safe_validation_error_handler(request: Request, exc: RequestValidationError):
    safe_errors = [
        {"loc": error.get("loc", []), "msg": error.get("msg", "Invalid request"), "type": error.get("type", "value_error")}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": safe_errors})

origins = [x.strip() for x in os.getenv("ALLOWED_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080").split(",") if x.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH"],
    allow_headers=["Content-Type", "Authorization", "X-Webhook-Secret", "X-Bridge-Token"],
)


class SignalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signal_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    symbol: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9._/!+-]+$")
    action: Literal["BUY", "SELL"]
    timeframe: str = Field(min_length=1, max_length=12)
    timestamp: datetime
    entry: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    stop_loss: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    confidence: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    strategy: Optional[str] = Field(default=None, max_length=100)
    strategy_position: Literal["long", "short", "flat"] | None = None
    secret: Optional[str] = Field(default=None, max_length=256, exclude=True)

    @field_validator("action", mode="before")
    @classmethod
    def normalize_action(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper().strip()

    @field_validator("timestamp")
    @classmethod
    def timestamp_must_have_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamp must include a timezone, preferably UTC")
        return value


class ModeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["MANUAL", "AUTO_DEMO", "PAUSED", "STOPPED"]


class EmergencyReset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=5, max_length=300)

    @field_validator("reason")
    @classmethod
    def reason_not_blank(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 5:
            raise ValueError("A meaningful reset reason is required")
        return value


class AuthCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_. \x2d]+$")
    password: str = Field(min_length=12, max_length=128)


class BootstrapAdmin(AuthCredentials):
    setup_token: str = Field(min_length=24, max_length=256)


class CreateUser(AuthCredentials):
    role: Literal["admin", "user"] = "user"


class SetUserActive(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=12, max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class RiskSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stop_target_mode: Literal["SIGNAL", "PERCENT", "ATR"] = "SIGNAL"
    stop_loss_pct: float = Field(default=0.5, gt=0, le=20, allow_inf_nan=False)
    take_profit_pct: float = Field(default=1.0, gt=0, le=50, allow_inf_nan=False)
    atr_timeframe: Literal["M1", "M5", "M15", "H1"] = "H1"
    atr_period: int = Field(default=14, ge=2, le=100, strict=True)
    atr_stop_multiplier: float = Field(default=1.5, gt=0, le=20, allow_inf_nan=False)
    atr_target_multiplier: float = Field(default=2.5, gt=0, le=50, allow_inf_nan=False)
    risk_per_trade_pct: float = Field(default=0.5, gt=0, le=2.0, allow_inf_nan=False)
    max_daily_loss_pct: float = Field(default=2.0, gt=0, le=10.0, allow_inf_nan=False)
    max_trades_per_day: int = Field(default=5, ge=1, le=500, strict=True)
    max_open_positions: int = Field(default=2, ge=1, le=100, strict=True)
    max_signal_age_seconds: int = Field(default=300, ge=10, le=3600, strict=True)
    min_reward_risk: float = Field(default=1.5, ge=0.1, le=20, allow_inf_nan=False)
    max_spread_points: int = Field(default=40, ge=1, le=100000, strict=True)
    max_entry_deviation_points: int = Field(default=100, ge=1, le=1000000, strict=True)
    max_slippage_points: int = Field(default=20, ge=1, le=100000, strict=True)
    max_volume_lots: float = Field(default=1.0, gt=0, le=1000, allow_inf_nan=False)
    max_symbol_volume_lots: float = Field(default=2.0, gt=0, le=10000, allow_inf_nan=False)
    max_portfolio_volume_lots: float = Field(default=5.0, gt=0, le=100000, allow_inf_nan=False)
    min_recent_tick_volume: int = Field(default=0, ge=0, le=100000000, strict=True)
    min_free_margin_pct: float = Field(default=20.0, ge=0, le=95, allow_inf_nan=False)
    allow_pyramiding: bool = False
    higher_timeframe_filter_enabled: bool = False
    allowed_trading_sessions_utc: list[str] = Field(default_factory=list, max_length=12)
    allowed_symbols: list[str] = Field(default_factory=lambda: ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD"], min_length=1, max_length=100)

    @field_validator("allowed_symbols")
    @classmethod
    def normalize_symbols(cls, values: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(v.upper().strip() for v in values if v.strip()))
        if not normalized:
            raise ValueError("At least one valid symbol is required")
        return normalized

    @field_validator("allowed_trading_sessions_utc")
    @classmethod
    def validate_trading_sessions(cls, values: list[str]) -> list[str]:
        for value in values:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("Sessions must use 24-hour HH:MM-HH:MM UTC format")
            if value[:5] == value[6:]:
                raise ValueError("A trading session start and end time must differ")
        return list(dict.fromkeys(values))


class ApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acknowledge_demo_only: Literal[True]


class BridgeHeartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bridge_id: str = Field(min_length=3, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")
    connected: bool
    terminal_name: Optional[str] = Field(default=None, max_length=120)
    terminal_build: Optional[int] = Field(default=None, ge=0)
    account_server: Optional[str] = Field(default=None, max_length=120)
    account_company: Optional[str] = Field(default=None, max_length=120)
    account_currency: Optional[str] = Field(default=None, max_length=12)
    account_trade_mode: Optional[Literal["DEMO", "CONTEST", "REAL", "UNKNOWN"]] = None
    account_balance: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    account_equity: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    account_margin: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    account_free_margin: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    account_leverage: Optional[int] = Field(default=None, ge=1)
    open_positions: int = Field(default=0, ge=0, le=10000, strict=True)
    daily_trade_count: Optional[int] = Field(default=None, ge=0, strict=True)
    daily_realized_pnl: Optional[float] = Field(default=None, allow_inf_nan=False)
    floating_pnl: Optional[float] = Field(default=None, allow_inf_nan=False)
    closed_trade_count: Optional[int] = Field(default=None, ge=0, strict=True)
    winning_trade_count: Optional[int] = Field(default=None, ge=0, strict=True)
    profit_factor: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    max_drawdown_pct: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    trade_allowed: bool = False
    message: Optional[str] = Field(default=None, max_length=300)


class MarketBar(BaseModel):
    model_config = ConfigDict(extra="forbid")
    time: datetime
    open: float = Field(gt=0, allow_inf_nan=False)
    high: float = Field(gt=0, allow_inf_nan=False)
    low: float = Field(gt=0, allow_inf_nan=False)
    close: float = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_ohlc(self):
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close) or self.high < self.low:
            raise ValueError("Candle high/low must contain its open and close")
        return self


class SimulationSignal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    signal_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    action: Literal["BUY", "SELL"]
    timestamp: datetime
    stop_loss: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    confidence: Optional[float] = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    strategy: Optional[str] = Field(default=None, max_length=100)

    @field_validator("timestamp")
    @classmethod
    def signal_timestamp_must_have_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("timestamp must include a timezone")
        return value


class SimulationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9._/!+-]+$")
    timeframe: Literal["M1", "M5", "M15", "H1"]
    candles: list[MarketBar] = Field(min_length=2, max_length=10000)
    signals: list[SimulationSignal] = Field(min_length=1, max_length=2000)
    initial_balance: float = Field(default=10000, gt=0, le=1000000000, allow_inf_nan=False)
    contract_size: float = Field(default=100000, gt=0, le=1000000000, allow_inf_nan=False)
    volume_min: float = Field(default=0.01, gt=0, allow_inf_nan=False)
    volume_max: float = Field(default=100, gt=0, allow_inf_nan=False)
    volume_step: float = Field(default=0.01, gt=0, allow_inf_nan=False)
    point_size: float = Field(default=0.00001, gt=0, allow_inf_nan=False)
    spread_price: float = Field(default=0, ge=0, allow_inf_nan=False)
    commission_per_lot: float = Field(default=0, ge=0, allow_inf_nan=False)

    @field_validator("symbol")
    @classmethod
    def normalize_simulation_symbol(cls, value: str) -> str:
        return value.upper().strip()

    @model_validator(mode="after")
    def validate_simulation_data(self):
        candle_times = [bar.time for bar in self.candles]
        if any(value.tzinfo is None for value in candle_times):
            raise ValueError("Candle timestamps must include a timezone")
        if any(candle_times[index] >= candle_times[index + 1] for index in range(len(candle_times) - 1)):
            raise ValueError("Candles must be supplied in strictly ascending time order")
        if len({signal.signal_id for signal in self.signals}) != len(self.signals):
            raise ValueError("Signal IDs must be unique within a simulation")
        if self.volume_max < self.volume_min:
            raise ValueError("Maximum volume must not be less than minimum volume")
        return self


class BridgeMarketData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bridge_id: str = Field(min_length=3, max_length=80)
    symbol: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._/!+\-#$&=]+$")
    timeframe: Literal["M1", "M5", "M15", "H1"] = "M5"
    bid: float | None = Field(gt=0, allow_inf_nan=False)
    ask: float | None = Field(gt=0, allow_inf_nan=False)
    price_digits: int | None = Field(default=None, ge=0, le=16)
    observed_at: datetime
    quote_at: datetime | None = None
    candles: list[MarketBar] = Field(min_length=1, max_length=200)

    @field_validator("symbol")
    @classmethod
    def normalize_market_symbol(cls, value: str) -> str:
        return value.upper().strip()

    @model_validator(mode="after")
    def validate_market_data(self):
        if (self.ask is None) != (self.bid is None):
            raise ValueError("Bid and ask must both be present or both be unavailable")
        if self.ask is not None and self.bid is not None and self.ask < self.bid:
            raise ValueError("Ask must be greater than or equal to bid")
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        if self.quote_at is not None and self.quote_at.tzinfo is None:
            raise ValueError("quote_at must include a timezone")
        if any(bar.time.tzinfo is None for bar in self.candles):
            raise ValueError("Candle timestamps must include a timezone")
        if any(self.candles[index].time >= self.candles[index + 1].time for index in range(len(self.candles) - 1)):
            raise ValueError("Candle timestamps must be in ascending order")
        return self


class BrokerInstrument(BaseModel):
    symbol: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._/!+\-#$&=]+$")
    folder: str = Field(max_length=160)
    description: str = Field(max_length=200)


class BrokerCatalog(BaseModel):
    bridge_id: str = Field(min_length=3, max_length=80)
    instruments: list[BrokerInstrument] = Field(max_length=50000)


class OpenPosition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(min_length=1, max_length=80)
    symbol: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9._/!+-]+$")
    action: Literal["BUY", "SELL"]
    volume: float = Field(gt=0, allow_inf_nan=False)
    entry_price: float = Field(gt=0, allow_inf_nan=False)
    current_price: float = Field(gt=0, allow_inf_nan=False)
    stop_loss: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    take_profit: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    floating_pnl: float = Field(allow_inf_nan=False)
    swap: float = Field(default=0, allow_inf_nan=False)
    opened_at: datetime


class BridgePositions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bridge_id: str = Field(min_length=3, max_length=80)
    observed_at: datetime
    positions: list[OpenPosition] = Field(max_length=1000)

    @model_validator(mode="after")
    def validate_snapshot(self):
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        if len({position.ticket for position in self.positions}) != len(self.positions):
            raise ValueError("Position tickets must be unique in a snapshot")
        return self


class BridgeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bridge_id: str = Field(min_length=3, max_length=80)
    outcome: Literal["EXECUTED", "REJECTED", "UNKNOWN"]
    broker_order_id: Optional[str] = Field(default=None, max_length=80)
    broker_deal_id: Optional[str] = Field(default=None, max_length=80)
    volume: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    executed_price: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    reason: str = Field(default="", max_length=500)
    broker_retcode: Optional[int] = None
    reconciled: bool = False


@contextmanager
def db_conn():
    if CLOUD_DATABASE_URL:
        from cloud_database import CloudDatabase

        if not CLOUD_DATABASE_TOKEN:
            raise RuntimeError("Hosted database authentication is missing")
        conn = CloudDatabase(CLOUD_DATABASE_URL, CLOUD_DATABASE_TOKEN)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return
    if os.getenv("VERCEL") == "1":
        raise RuntimeError("Configure a persistent database for hosted Myfx")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_dt().isoformat()


def init_db() -> None:
    with db_conn() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS signals (
          signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, action TEXT NOT NULL,
          timeframe TEXT NOT NULL, signal_timestamp TEXT NOT NULL, entry REAL,
          stop_loss REAL, take_profit REAL, confidence REAL, strategy TEXT, received_at TEXT NOT NULL,
          status TEXT NOT NULL, reason TEXT NOT NULL, payload_json TEXT NOT NULL,
          approved_at TEXT, completed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
          level TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
          signal_id TEXT
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS runtime (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bridge_status (
          bridge_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL, connected INTEGER NOT NULL,
          terminal_name TEXT, terminal_build INTEGER, account_server TEXT, account_company TEXT,
          account_currency TEXT, account_trade_mode TEXT, account_balance REAL, account_equity REAL,
          account_margin REAL, account_free_margin REAL, account_leverage INTEGER,
          open_positions INTEGER NOT NULL DEFAULT 0, daily_trade_count INTEGER, daily_realized_pnl REAL,
          floating_pnl REAL, closed_trade_count INTEGER, winning_trade_count INTEGER,
          profit_factor REAL, max_drawdown_pct REAL,
          trade_allowed INTEGER NOT NULL, message TEXT
        );
        CREATE TABLE IF NOT EXISTS market_data (
          bridge_id TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
          observed_at TEXT NOT NULL, payload_json TEXT NOT NULL,
          PRIMARY KEY(bridge_id, symbol, timeframe)
        );
        CREATE TABLE IF NOT EXISTS market_catalog (
          bridge_id TEXT NOT NULL, symbol TEXT NOT NULL, broker_symbol TEXT NOT NULL,
          folder TEXT NOT NULL, description TEXT NOT NULL, PRIMARY KEY(bridge_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS market_watch (
          bridge_id TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
          requested_at TEXT NOT NULL, PRIMARY KEY(bridge_id, symbol, timeframe)
        );
        CREATE TABLE IF NOT EXISTS bridge_positions (
          ticket TEXT PRIMARY KEY, bridge_id TEXT NOT NULL, symbol TEXT NOT NULL,
          action TEXT NOT NULL, volume REAL NOT NULL, entry_price REAL NOT NULL,
          current_price REAL NOT NULL, stop_loss REAL, take_profit REAL,
          floating_pnl REAL NOT NULL, swap REAL NOT NULL, opened_at TEXT NOT NULL,
          seen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bridge_position_status (
          bridge_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS users (
         id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
         password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','user')),
         active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS personal_connections (
          owner_id INTEGER NOT NULL, platform TEXT NOT NULL, bridge_id TEXT NOT NULL UNIQUE,
          token_hash TEXT NOT NULL UNIQUE, PRIMARY KEY(owner_id, platform),
          FOREIGN KEY(owner_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS personal_chart_preferences (
          owner_id INTEGER PRIMARY KEY, platform TEXT NOT NULL,
          FOREIGN KEY(owner_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS auth_sessions (
         token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL,
         expires_at TEXT NOT NULL,
         FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS auth_attempts (
         attempt_key TEXT NOT NULL, attempted_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS simulations (
         id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
         kind TEXT NOT NULL CHECK(kind IN ('BACKTEST','PAPER_REPLAY')),
         symbol TEXT NOT NULL, timeframe TEXT NOT NULL, created_at TEXT NOT NULL,
         request_json TEXT NOT NULL, result_json TEXT NOT NULL,
         FOREIGN KEY(user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS event_reads (
         user_id INTEGER NOT NULL, event_id INTEGER NOT NULL, read_at TEXT NOT NULL,
         PRIMARY KEY(user_id,event_id),
         FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
         FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS execution_jobs (
          id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL UNIQUE,
          source TEXT NOT NULL DEFAULT 'MANUAL', status TEXT NOT NULL, created_at TEXT NOT NULL, claimed_at TEXT,
          claimed_by TEXT, completed_at TEXT, broker_order_id TEXT, broker_deal_id TEXT,
          volume REAL, executed_price REAL, broker_retcode INTEGER, reason TEXT NOT NULL DEFAULT '',
          FOREIGN KEY(signal_id) REFERENCES signals(signal_id)
        );
        CREATE INDEX IF NOT EXISTS idx_signals_received ON signals(received_at DESC);
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(id DESC);
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON execution_jobs(status,created_at);
        CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at);
        CREATE INDEX IF NOT EXISTS idx_auth_attempts_key_time ON auth_attempts(attempt_key,attempted_at);
        CREATE INDEX IF NOT EXISTS idx_simulations_user_created ON simulations(user_id,created_at DESC);
        """)
        # Additive migration for databases created by earlier MyfxTradeassistant builds.
        signal_columns = {row["name"] for row in db.execute("PRAGMA table_info(signals)")}
        if "approved_at" not in signal_columns:
            db.execute("ALTER TABLE signals ADD COLUMN approved_at TEXT")
        if "completed_at" not in signal_columns:
            db.execute("ALTER TABLE signals ADD COLUMN completed_at TEXT")
        if "confidence" not in signal_columns:
            db.execute("ALTER TABLE signals ADD COLUMN confidence REAL")
        job_columns = {row["name"] for row in db.execute("PRAGMA table_info(execution_jobs)")}
        if "source" not in job_columns:
            db.execute("ALTER TABLE execution_jobs ADD COLUMN source TEXT NOT NULL DEFAULT 'MANUAL'")
        bridge_columns = {row["name"] for row in db.execute("PRAGMA table_info(bridge_status)")}
        if "open_positions" not in bridge_columns:
            db.execute("ALTER TABLE bridge_status ADD COLUMN open_positions INTEGER NOT NULL DEFAULT 0")
        for column, sql_type in (
            ("daily_trade_count", "INTEGER"), ("daily_realized_pnl", "REAL"),
            ("floating_pnl", "REAL"), ("closed_trade_count", "INTEGER"),
            ("winning_trade_count", "INTEGER"), ("profit_factor", "REAL"),
            ("max_drawdown_pct", "REAL"),
        ):
            if column not in bridge_columns:
                db.execute(f"ALTER TABLE bridge_status ADD COLUMN {column} {sql_type}")
        db.execute("INSERT OR IGNORE INTO runtime(key,value) VALUES('mode','MANUAL')")
        db.execute("INSERT OR IGNORE INTO runtime(key,value) VALUES('emergency_stop','0')")
        db.execute("INSERT OR IGNORE INTO settings(key,value_json) VALUES('risk',?)", (json.dumps(RiskSettings().model_dump()),))


def add_event(db: sqlite3.Connection, level: str, title: str, detail: str, signal_id: str | None = None) -> None:
    db.execute(
        "INSERT INTO events(created_at,level,title,detail,signal_id) VALUES(?,?,?,?,?)",
        (now_iso(), level, title[:120], detail[:500], signal_id),
    )


def event(level: str, title: str, detail: str, signal_id: str | None = None) -> None:
    with db_conn() as db:
        add_event(db, level, title, detail, signal_id)


def _check_secret(provided: str | None, expected: str, label: str) -> None:
    if not expected:
        raise HTTPException(status_code=503, detail=f"{label} is not configured on the server")
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail=f"Invalid {label.lower()}")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, rounds, salt_hex, digest_hex = stored_hash.split("$", 3)
        iterations = int(rounds)
        if algorithm != "pbkdf2_sha256" or not 100_000 <= iterations <= 2_000_000:
            return False
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iterations)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def require_user(authorization: str | None = Header(default=None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sign in to continue")
    token = authorization[7:].strip()
    if len(token) < 32 or len(token) > 256:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    token_hash = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    with db_conn() as db:
        session = db.execute(
            """SELECT u.id,u.username,u.role,u.active,s.expires_at
               FROM auth_sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?""",
            (token_hash,),
        ).fetchone()
        if not session or not session["active"] or datetime.fromisoformat(session["expires_at"]) <= now_dt():
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        return {"id": session["id"], "username": session["username"], "role": session["role"]}


def require_admin(user: dict = Depends(require_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator permission is required")
    return user


def create_auth_session(db: sqlite3.Connection, user_id: int) -> tuple[str, str]:
    token = secrets.token_urlsafe(48)
    expires_at = (now_dt() + timedelta(hours=AUTH_SESSION_HOURS)).isoformat()
    db.execute(
        "INSERT INTO auth_sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
        (hashlib.sha256(token.encode("ascii")).hexdigest(), user_id, now_iso(), expires_at),
    )
    return token, expires_at


@app.get("/api/v1/auth/status")
def auth_status():
    with db_conn() as db:
        has_admin = db.execute("SELECT 1 FROM users WHERE role='admin' AND active=1 LIMIT 1").fetchone() is not None
        has_users = db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None
    return {"has_admin": has_admin, "setup_available": not has_users and bool(AUTH_BOOTSTRAP_TOKEN)}


@app.post("/api/v1/auth/bootstrap")
def bootstrap_admin(body: BootstrapAdmin):
    if not AUTH_BOOTSTRAP_TOKEN:
        raise HTTPException(status_code=503, detail="Administrator setup is not configured on the server")
    if not hmac.compare_digest(body.setup_token, AUTH_BOOTSTRAP_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid setup token")
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise HTTPException(status_code=409, detail="Initial administrator is already set up")
        cursor = db.execute(
            "INSERT INTO users(username,password_hash,role,active,created_at) VALUES(?,?,'admin',1,?)",
            (body.username.lower(), hash_password(body.password), now_iso()),
        )
        token, expires_at = create_auth_session(db, cursor.lastrowid)
    return {"token": token, "expires_at": expires_at, "user": {"username": body.username.lower(), "role": "admin"}}


@app.post("/api/v1/auth/login")
def login(body: AuthCredentials, request: Request):
    username = body.username.lower()
    remote = request.client.host if request.client else "unknown"
    attempt_key = hashlib.sha256(f"{username}|{remote}".encode("utf-8")).hexdigest()
    cutoff = (now_dt() - timedelta(minutes=15)).isoformat()
    failure = None
    with db_conn() as db:
        db.execute("DELETE FROM auth_attempts WHERE attempted_at<?", (cutoff,))
        db.execute("DELETE FROM auth_sessions WHERE expires_at<?", (now_iso(),))
        attempts = db.execute(
            "SELECT COUNT(*) AS count FROM auth_attempts WHERE attempt_key=? AND attempted_at>=?",
            (attempt_key, cutoff),
        ).fetchone()["count"]
        if attempts >= 8:
            failure = HTTPException(status_code=429, detail="Too many sign-in attempts. Try again in 15 minutes.")
        else:
            user = db.execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
            password_ok = verify_password(body.password, user["password_hash"]) if user else verify_password(
                body.password, "pbkdf2_sha256$310000$0123456789abcdef0123456789abcdef$" +
                hashlib.pbkdf2_hmac("sha256", b"not-a-real-password", bytes.fromhex("0123456789abcdef0123456789abcdef"), 310_000).hex(),
            )
            if not user or not password_ok:
                db.execute("INSERT INTO auth_attempts(attempt_key,attempted_at) VALUES(?,?)", (attempt_key, now_iso()))
                failure = HTTPException(status_code=401, detail="Username or password is incorrect")
            else:
                db.execute("DELETE FROM auth_attempts WHERE attempt_key=?", (attempt_key,))
                token, expires_at = create_auth_session(db, user["id"])
                response = {
                    "token": token, "expires_at": expires_at,
                    "user": {"username": user["username"], "role": user["role"]},
                }
    if failure:
        raise failure
    return response


@app.get("/recovery-build-4")
def recovery_build():
    return {"build": "MYFX-RECOVERY-4", "enabled": os.getenv("MYFX_LOCAL_RECOVERY") == "1"}


@app.post("/api/v1/auth/local-recovery")
def local_recovery(request: Request):
    if (os.getenv("MYFX_LOCAL_RECOVERY") != "1" or not request.client
        or request.client.host != "127.0.0.1" or request.headers.get("host") != "127.0.0.1:18765"
        or request.headers.get("origin") != "http://127.0.0.1:18765"
        or request.headers.get("x-local-recovery") != "1"):
        raise HTTPException(status_code=403, detail="Local recovery is disabled")
    with db_conn() as db:
        user = db.execute("SELECT id,username,role FROM users WHERE lower(username)=? AND role='admin' AND active=1", ("jtwrld7",)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="Administrator not found")
        token, expires_at = create_auth_session(db, user["id"])
    return {"token": token, "expires_at": expires_at, "user": dict(user)}


@app.get("/api/v1/auth/me")
def current_user(user: dict = Depends(require_user)):
    return user


@app.post("/api/v1/auth/logout")
def logout(authorization: str | None = Header(default=None), user: dict = Depends(require_user)):
    token = authorization[7:].strip()
    token_hash = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    with db_conn() as db:
        db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))
    return {"ok": True}


@app.put("/api/v1/auth/password")
def change_password(body: PasswordChange, authorization: str | None = Header(default=None), user: dict = Depends(require_user)):
    token = authorization[7:].strip()
    token_hash = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    with db_conn() as db:
        row = db.execute("SELECT password_hash FROM users WHERE id=? AND active=1", (user["id"],)).fetchone()
        if not row or not verify_password(body.current_password, row["password_hash"]):
            raise HTTPException(status_code=403, detail="Current password is incorrect")
        if hmac.compare_digest(body.current_password, body.new_password):
            raise HTTPException(status_code=422, detail="New password must be different from the current password")
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(body.new_password), user["id"]))
        db.execute("DELETE FROM auth_sessions WHERE user_id=? AND token_hash<>?", (user["id"], token_hash))
    return {"ok": True}


@app.get("/api/v1/auth/users")
def list_users(_: dict = Depends(require_admin)):
    with db_conn() as db:
        rows = db.execute("SELECT id,username,role,active,created_at FROM users ORDER BY id").fetchall()
    return [dict(row) for row in rows]


@app.post("/api/v1/auth/users", status_code=201)
def create_user(body: CreateUser, _: dict = Depends(require_admin)):
    try:
        with db_conn() as db:
            cursor = db.execute(
                "INSERT INTO users(username,password_hash,role,active,created_at) VALUES(?,?,?,?,?)",
                (body.username.lower(), hash_password(body.password), body.role, 1, now_iso()),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="That username is already in use") from None
    return {"id": cursor.lastrowid, "username": body.username.lower(), "role": body.role, "active": True}


@app.patch("/api/v1/auth/users/{user_id}")
def update_user(user_id: int, body: SetUserActive, actor: dict = Depends(require_admin)):
    with db_conn() as db:
        target = db.execute("SELECT id,role,active FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        if not body.active and target["id"] == actor["id"]:
            raise HTTPException(status_code=409, detail="You cannot deactivate your own account")
        if not body.active and target["role"] == "admin":
            active_admins = db.execute("SELECT COUNT(*) AS count FROM users WHERE role='admin' AND active=1").fetchone()["count"]
            if active_admins <= 1:
                raise HTTPException(status_code=409, detail="The last active administrator cannot be deactivated")
        db.execute("UPDATE users SET active=? WHERE id=?", (int(body.active), user_id))
        if not body.active:
            db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
    return {"id": user_id, "active": body.active}


def check_bridge_token(x_bridge_token: str | None = Header(default=None)) -> None:
    _check_secret(x_bridge_token, BRIDGE_API_TOKEN, "Bridge API token")


def get_runtime(db: sqlite3.Connection, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM runtime WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def load_risk(db: sqlite3.Connection) -> RiskSettings:
    row = db.execute("SELECT value_json FROM settings WHERE key='risk'").fetchone()
    return RiskSettings.model_validate_json(row["value_json"] if row else "{}")


MT4_BRIDGE_ID = "managed-mt4"


def selected_platform(db: sqlite3.Connection) -> str:
    return get_runtime(db, "bridge_platform", "MT5")


def bridge_snapshot(db: sqlite3.Connection, platform: str | None = None, bridge_id: str | None = None) -> dict | None:
    platform = platform or selected_platform(db)
    if bridge_id:
        row = db.execute("SELECT * FROM bridge_status WHERE bridge_id=?", (bridge_id,)).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM bridge_status WHERE bridge_id NOT LIKE 'personal-%' AND (bridge_id=?)=? ORDER BY seen_at DESC LIMIT 1",
            (MT4_BRIDGE_ID, int(platform == "MT4")),
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    data["platform"] = platform
    seen = datetime.fromisoformat(data["seen_at"])
    data["online"] = (now_dt() - seen).total_seconds() <= BRIDGE_ONLINE_SECONDS and bool(data["connected"])
    return data


class PlatformSelection(BaseModel):
    platform: Literal["MT4", "MT5"]


Platform = Literal["MT4", "MT5"]
PRIVATE_DOWNLOAD = {"Cache-Control": "no-store"}


def preferred_terminal(db, user_id):
    row = db.execute("SELECT platform FROM personal_chart_preferences WHERE owner_id=?", (user_id,)).fetchone()
    return row["platform"] if row else None


def personal_terminal(db, user_id, platform):
    row = db.execute(
        "SELECT bridge_id FROM personal_connections WHERE owner_id=? AND platform=?", (user_id, platform)
    ).fetchone()
    return row["bridge_id"] if row else None


def chart_terminal(db, user_id):
    platform = preferred_terminal(db, user_id)
    if platform:
        bridge_id = personal_terminal(db, user_id, platform)
        return bridge_snapshot(db, platform, bridge_id) if bridge_id else None
    return None if CLOUD_DATABASE_URL else bridge_snapshot(db)


@app.get("/api/v1/me/connections")
def personal_connections(user: dict = Depends(require_user)):
    with db_conn() as db:
        terminals = {}
        for platform in ("MT4", "MT5"):
            bridge_id = personal_terminal(db, user["id"], platform)
            bridge = bridge_snapshot(db, platform, bridge_id) if bridge_id else None
            terminals[platform] = {
                "paired": bool(bridge_id),
                "online": bool(bridge and bridge["online"] and bridge["account_trade_mode"] == "DEMO"),
                "seen_at": bridge["seen_at"] if bridge else None,
                "demo_required": bool(bridge and bridge["account_trade_mode"] in ("REAL", "CONTEST")),
            }
        platform = preferred_terminal(db, user["id"])
        legacy = chart_terminal(db, user["id"]) if platform is None else None
        return {"platform": platform, "terminals": terminals, "legacy": (
            {"platform": legacy["platform"], "online": legacy["online"] and legacy["account_trade_mode"] == "DEMO"}
            if legacy else None
        )}


@app.put("/api/v1/me/connections")
def prefer_personal_terminal(body: PlatformSelection, user: dict = Depends(require_user)):
    with db_conn() as db:
        db.execute(
            "INSERT INTO personal_chart_preferences VALUES(?,?) ON CONFLICT(owner_id) DO UPDATE SET platform=excluded.platform",
            (user["id"], body.platform),
        )
    return {"platform": body.platform}


def clear_personal_terminal(db, user_id, platform):
    bridge_id = personal_terminal(db, user_id, platform)
    if bridge_id:
        db.execute("DELETE FROM personal_connections WHERE bridge_id=?", (bridge_id,))
        db.execute("DELETE FROM bridge_status WHERE bridge_id=?", (bridge_id,))
        db.execute("DELETE FROM market_catalog WHERE bridge_id=?", (bridge_id,))
        db.execute("DELETE FROM market_data WHERE bridge_id=?", (bridge_id,))
        db.execute("DELETE FROM market_watch WHERE bridge_id=?", (bridge_id,))


@app.delete("/api/v1/me/connections/{platform}", status_code=204)
def disconnect_personal_terminal(platform: Platform, user: dict = Depends(require_user)):
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        clear_personal_terminal(db, user["id"], platform)
    return Response(status_code=204)


def pair_personal_terminal(user_id, platform):
    key = "personal-" + secrets.token_urlsafe(32)
    bridge_id = "personal-" + secrets.token_hex(16)
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        clear_personal_terminal(db, user_id, platform)
        db.execute(
            "INSERT INTO personal_connections(owner_id,platform,bridge_id,token_hash) VALUES(?,?,?,?)",
            (user_id, platform, bridge_id, hashlib.sha256(key.encode()).hexdigest()),
        )
        db.execute(
            "INSERT INTO personal_chart_preferences VALUES(?,?) ON CONFLICT(owner_id) DO UPDATE SET platform=excluded.platform",
            (user_id, platform),
        )
    return key


@app.post("/api/v1/me/connections/MT4/key")
def pair_personal_mt4(user: dict = Depends(require_user)):
    return JSONResponse({"key": pair_personal_terminal(user["id"], "MT4")}, headers=PRIVATE_DOWNLOAD)


@app.post("/api/v1/me/connections/MT5/download")
def download_personal_mt5(request: Request, user: dict = Depends(require_user)):
    if CLOUD_DATABASE_URL:
        if request.url.scheme != "https":
            raise HTTPException(status_code=400, detail="Open Myfx using HTTPS.")
        origin = f"https://{request.url.netloc}"
    else:
        origin = "http://127.0.0.1:8000"
    kit = BytesIO()
    with ZipFile(kit, "w", ZIP_DEFLATED) as archive:
        for name in ("bridge_agent.py", "execution_guard.py", "order_preflight.py"):
            archive.write(APP_DIR / name, name)
        archive.write(APP_DIR / "Start Myfx MT5.cmd", "Start Myfx MT5.cmd")
        key = pair_personal_terminal(user["id"], "MT5")
        archive.writestr(".env.bridge", f"MYFX_API_URL={origin}\nBRIDGE_API_TOKEN={key}\nMYFX_PERSONAL_CONNECTION=1\n")
    return Response(kit.getvalue(), media_type="application/zip", headers={
        **PRIVATE_DOWNLOAD, "Content-Disposition": 'attachment; filename="Myfx-MT5-Connector.zip"'
    })


def authenticate_personal_terminal(key, platform):
    if not key or not key.startswith("personal-"):
        raise HTTPException(status_code=401, detail="A personal connection code is required")
    with db_conn() as db:
        row = db.execute(
            """SELECT c.bridge_id FROM personal_connections c JOIN users u ON u.id=c.owner_id
               WHERE c.token_hash=? AND c.platform=? AND u.active=1""",
            (hashlib.sha256(key.encode()).hexdigest(), platform),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="This connection was replaced or disconnected")
    return row["bridge_id"]


def check_personal_mt5(x_bridge_token: str | None = Header(default=None)):
    return authenticate_personal_terminal(x_bridge_token, "MT5")


def personal_heartbeat(body, bridge_id):
    # The connector only needs to report demo login and connectivity for chart access.
    return store_heartbeat(BridgeHeartbeat(
        bridge_id=bridge_id, connected=body.connected and body.account_trade_mode == "DEMO",
        account_trade_mode=body.account_trade_mode, trade_allowed=False,
    ), personal=True)


@app.post("/api/v1/personal-mt5/heartbeat")
def personal_mt5_heartbeat(body: BridgeHeartbeat, bridge_id: str = Depends(check_personal_mt5)):
    return personal_heartbeat(body, bridge_id)


@app.post("/api/v1/personal-mt5/market/symbols")
def personal_mt5_symbols(body: BrokerCatalog, bridge_id: str = Depends(check_personal_mt5)):
    return store_market_catalog(body.model_copy(update={"bridge_id": bridge_id}), "MT5", personal=True)


@app.get("/api/v1/personal-mt5/market/watch")
def personal_mt5_watch(bridge_id: str = Depends(check_personal_mt5)):
    return get_market_watch(bridge_id)


@app.post("/api/v1/personal-mt5/market")
def personal_mt5_market(body: BridgeMarketData, bridge_id: str = Depends(check_personal_mt5)):
    return store_bridge_market_data(body.model_copy(update={"bridge_id": bridge_id}), "MT5", personal=True)


local_bridge_process = None
local_bridge_start_lock = Lock()


def can_start_local_mt5(request: Request) -> bool:
    return (
        os.name == "nt" and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
        and request.url.hostname in {"127.0.0.1", "localhost"}
        and request.url.scheme == "http" and request.url.port == 8000
    )


@app.get("/api/v1/connections", dependencies=[Depends(require_user)])
def connections(request: Request):
    with db_conn() as db:
        return {
            "platform": selected_platform(db),
            "can_start_local_mt5": can_start_local_mt5(request),
            "mt4_key_created": bool(get_runtime(db, "mt4_key_hash")),
            "terminals": {
                platform: {
                    "online": bool(bridge and bridge["online"] and bridge["account_trade_mode"] == "DEMO"),
                    "seen_at": bridge["seen_at"] if bridge else None,
                    "orders_supported": platform == "MT5",
                }
                for platform in ("MT4", "MT5") for bridge in [bridge_snapshot(db, platform)]
            },
        }


@app.post("/api/v1/connections/mt5/start", dependencies=[Depends(require_admin)])
def start_mt5_connection(request: Request):
    global local_bridge_process
    if not can_start_local_mt5(request) or request.headers.get("origin") != f"http://{request.url.netloc}":
        raise HTTPException(status_code=403, detail="Open Myfx on the Windows PC running MT5 to start the connection.")
    bridge_python = APP_DIR / ".venv-bridge" / "Scripts" / "python.exe"
    if not bridge_python.is_file() or not (APP_DIR / ".env.bridge").is_file() or not BRIDGE_API_TOKEN:
        raise HTTPException(status_code=409, detail="Finish the Windows MT5 connector setup first.")
    with local_bridge_start_lock:
        with db_conn() as db:
            bridge = bridge_snapshot(db, "MT5")
        if bridge and (now_dt() - datetime.fromisoformat(bridge["seen_at"])).total_seconds() < BRIDGE_ONLINE_SECONDS:
            return {"status": "running"}
        if local_bridge_process is not None and local_bridge_process.poll() is None:
            return {"status": "running"}
        env = {**os.environ, "MYFX_API_URL": "http://127.0.0.1:8000", "BRIDGE_API_TOKEN": BRIDGE_API_TOKEN}
        try:
            with (bridge_python.parent.parent / "myfx-start.log").open("ab") as log:
                local_bridge_process = subprocess.Popen(
                    [str(bridge_python), "-B", "-u", str(APP_DIR / "bridge_agent.py")],
                    cwd=APP_DIR, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        except OSError:
            raise HTTPException(status_code=503, detail="Could not start the MT5 connector on this PC.") from None
    return {"status": "starting"}


@app.put("/api/v1/connections", dependencies=[Depends(require_admin)])
def select_connection(body: PlatformSelection):
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        if body.platform != selected_platform(db):
            if get_runtime(db, "mode", "MANUAL") == "AUTO_DEMO" or db.execute(
                "SELECT 1 FROM execution_jobs WHERE status IN ('QUEUED','CLAIMED','UNKNOWN') LIMIT 1"
            ).fetchone():
                raise HTTPException(status_code=409, detail="Switch to Manual mode and resolve pending orders before changing terminals.")
            db.execute("INSERT OR REPLACE INTO runtime(key,value) VALUES('bridge_platform',?)", (body.platform,))
    return {"platform": body.platform}


@app.post("/api/v1/connections/mt4/key", dependencies=[Depends(require_admin)])
def generate_mt4_key():
    key = secrets.token_urlsafe(32)
    with db_conn() as db:
        db.execute("INSERT OR REPLACE INTO runtime(key,value) VALUES('mt4_key_hash',?)", (hashlib.sha256(key.encode()).hexdigest(),))
        db.execute("UPDATE bridge_status SET connected=0 WHERE bridge_id=?", (MT4_BRIDGE_ID,))
        db.execute("DELETE FROM market_catalog WHERE bridge_id=?", (MT4_BRIDGE_ID,))
        db.execute("DELETE FROM market_data WHERE bridge_id=?", (MT4_BRIDGE_ID,))
    return JSONResponse({"key": key}, headers={"Cache-Control": "no-store"})


def check_mt4_key(x_bridge_token: str | None = Header(default=None)) -> str:
    if x_bridge_token and x_bridge_token.startswith("personal-"):
        return authenticate_personal_terminal(x_bridge_token, "MT4")
    with db_conn() as db:
        expected = get_runtime(db, "mt4_key_hash")
    supplied = hashlib.sha256(x_bridge_token.encode()).hexdigest() if x_bridge_token else None
    _check_secret(supplied, expected, "MT4 connection key")
    return MT4_BRIDGE_ID


@app.post("/api/v1/mt4/heartbeat")
def mt4_heartbeat(body: BridgeHeartbeat, bridge_id: str = Depends(check_mt4_key)):
    if bridge_id != MT4_BRIDGE_ID:
        return personal_heartbeat(body, bridge_id)
    return store_heartbeat(body.model_copy(update={
        "bridge_id": MT4_BRIDGE_ID,
        "trade_allowed": False,
        "daily_realized_pnl": None,
        "connected": body.connected and body.account_trade_mode == "DEMO",
    }))


@app.post("/api/v1/mt4/symbols")
def mt4_symbols(body: BrokerCatalog, bridge_id: str = Depends(check_mt4_key)):
    return store_market_catalog(body.model_copy(update={"bridge_id": bridge_id}), "MT4", personal=bridge_id != MT4_BRIDGE_ID)


@app.get("/api/v1/mt4/watch", response_class=PlainTextResponse)
def mt4_watch(bridge_id: str = Depends(check_mt4_key)):
    if bridge_id == MT4_BRIDGE_ID:
        with db_conn() as db:
            if selected_platform(db) != "MT4":
                return ""
    return "\n".join(f"{row['symbol']}|{row['timeframe']}" for row in get_market_watch(bridge_id))


@app.post("/api/v1/mt4/market")
def mt4_market(body: BridgeMarketData, bridge_id: str = Depends(check_mt4_key)):
    return store_bridge_market_data(body.model_copy(update={"bridge_id": bridge_id}), "MT4", personal=bridge_id != MT4_BRIDGE_ID)


def signal_validation_reasons(signal: SignalIn, risk: RiskSettings, age_seconds: float) -> list[str]:
    reasons: list[str] = []
    max_age = min(risk.max_signal_age_seconds, MAX_SIGNAL_AGE_SECONDS)
    if age_seconds < -30:
        reasons.append("Signal timestamp is too far in the future")
    elif age_seconds > max_age:
        reasons.append(f"Signal is stale ({int(age_seconds)}s old; max {max_age}s)")
    if signal.symbol not in set(risk.allowed_symbols):
        reasons.append("Symbol is not on the configured allowlist")
    expected_position = "long" if signal.action == "BUY" else "short"
    if signal.strategy_position is not None and signal.strategy_position != expected_position:
        reasons.append("Strategy closed or reduced a position. Only entry alerts are accepted.")
    if signal.entry is None:
        reasons.append("Entry price is required")
    if risk.stop_target_mode == "SIGNAL" and (signal.stop_loss is None or signal.take_profit is None):
        reasons.append("Both stop-loss and take-profit are required in SIGNAL stop/target mode")
    if risk.stop_target_mode == "PERCENT" and risk.take_profit_pct / risk.stop_loss_pct < risk.min_reward_risk:
        reasons.append("Configured take-profit percentage is below the minimum reward/risk ratio")
    if risk.stop_target_mode == "ATR" and risk.atr_target_multiplier / risk.atr_stop_multiplier < risk.min_reward_risk:
        reasons.append("Configured ATR target multiplier is below the minimum reward/risk ratio")
    if (risk.stop_target_mode == "SIGNAL" and signal.entry is not None
            and signal.stop_loss is not None and signal.take_profit is not None):
        if signal.action == "BUY":
            if signal.stop_loss >= signal.entry:
                reasons.append("BUY stop-loss must be below entry")
            if signal.take_profit <= signal.entry:
                reasons.append("BUY take-profit must be above entry")
        else:
            if signal.stop_loss <= signal.entry:
                reasons.append("SELL stop-loss must be above entry")
            if signal.take_profit >= signal.entry:
                reasons.append("SELL take-profit must be below entry")
        risk_distance = abs(signal.entry - signal.stop_loss)
        reward_distance = abs(signal.take_profit - signal.entry)
        if risk_distance <= 0 or reward_distance / risk_distance < risk.min_reward_risk:
            reasons.append(f"Reward/risk ratio is below configured minimum ({risk.min_reward_risk:g}:1)")
    return reasons


def _signal_columns(row: sqlite3.Row) -> dict:
    signal = {k: row[k] for k in row.keys() if k != "payload_json"}
    entry, stop, target = signal.get("entry"), signal.get("stop_loss"), signal.get("take_profit")
    signal["risk_reward"] = (
        abs(target - entry) / abs(entry - stop)
        if entry is not None and stop is not None and target is not None and entry != stop
        else None
    )
    return signal


@app.get("/health")
def health():
    with db_conn() as db:
        bridge = bridge_snapshot(db)
    return {
        "status": "ok", "service": "MyfxTradeassistant API", "version": "1.0.0",
        "broker_connected": bool(bridge and bridge["online"] and bridge.get("account_trade_mode") == "DEMO"),
        "execution_enabled": False,
        "demo_execution_configured": DEMO_EXECUTION_ENABLED,
        "live_execution_supported": False,
    }


@app.get("/api/v1/market/symbols")
def market_symbols(user: dict = Depends(require_user)):
    with db_conn() as db:
        bridge = chart_terminal(db, user["id"])
        rows = db.execute(
            "SELECT broker_symbol AS symbol, folder, description FROM market_catalog WHERE bridge_id=? ORDER BY symbol",
            (bridge["bridge_id"],),
        ).fetchall() if bridge and (not bridge["bridge_id"].startswith("personal-") or bridge["online"]) else []
    return [dict(row) for row in rows]


@app.post("/api/v1/bridge/market/symbols", dependencies=[Depends(check_bridge_token)])
def replace_market_catalog(body: BrokerCatalog):
    return store_market_catalog(body, "MT5")


def store_market_catalog(body: BrokerCatalog, platform: str, *, personal=False):
    with db_conn() as db:
        bridge = bridge_snapshot(db, platform, body.bridge_id if personal else None)
        if not bridge or not bridge["online"] or bridge["bridge_id"] != body.bridge_id or bridge["account_trade_mode"] != "DEMO":
            raise HTTPException(status_code=409, detail="A fresh demo heartbeat is required")
        db.execute("DELETE FROM market_catalog WHERE bridge_id=?", (body.bridge_id,))
        db.executemany(
            "INSERT OR REPLACE INTO market_catalog VALUES(?,?,?,?,?)",
            ((body.bridge_id, row.symbol.upper(), row.symbol, row.folder, row.description) for row in body.instruments),
        )
    return {"ok": True}


@app.get("/api/v1/bridge/market/watch", dependencies=[Depends(check_bridge_token)])
def market_watch(bridge_id: str):
    if bridge_id.startswith("personal-"):
        raise HTTPException(status_code=403, detail="Use the personal connection endpoint")
    return get_market_watch(bridge_id)


def get_market_watch(bridge_id: str):
    cutoff = (now_dt() - timedelta(seconds=30)).isoformat()
    with db_conn() as db:
        return [dict(row) for row in db.execute(
            """SELECT c.broker_symbol AS symbol, w.timeframe FROM market_watch w
               JOIN market_catalog c USING(bridge_id, symbol)
               WHERE w.bridge_id=? AND w.requested_at>=? ORDER BY w.requested_at DESC LIMIT 16""",
            (bridge_id, cutoff),
        )]


@app.get("/api/v1/market")
def market_data(symbol: str = Query(min_length=1, max_length=32), timeframe: str = "M5",
                count: int = Query(default=100, ge=10, le=200), user: dict = Depends(require_user)):
    normalized = symbol.upper().strip()
    if timeframe not in {"M1", "M5", "M15", "H1"}:
        raise HTTPException(status_code=400, detail="Supported timeframes: M1, M5, M15, H1")
    with db_conn() as db:
        bridge = chart_terminal(db, user["id"])
        if not bridge or not bridge["online"] or bridge["account_trade_mode"] != "DEMO":
            raise HTTPException(status_code=503, detail="Connect your MetaTrader demo account in Settings to see broker charts.")
        catalog_symbol = db.execute("SELECT 1 FROM market_catalog WHERE bridge_id=? AND symbol=?", (bridge["bridge_id"], normalized)).fetchone()
        if catalog_symbol:
            db.execute("DELETE FROM market_watch WHERE requested_at < ?", ((now_dt() - timedelta(seconds=60)).isoformat(),))
            db.execute(
                "INSERT INTO market_watch VALUES(?,?,?,?) ON CONFLICT(bridge_id,symbol,timeframe) DO UPDATE SET requested_at=excluded.requested_at",
                (bridge["bridge_id"], normalized, timeframe, now_iso()),
            )
        row = db.execute(
            "SELECT observed_at, payload_json FROM market_data WHERE bridge_id=? AND symbol=? AND timeframe=?",
            (bridge["bridge_id"], normalized, timeframe),
        ).fetchone()
        if not row:
            if catalog_symbol:
                return JSONResponse(status_code=202, content={"status": "waiting"})
            raise HTTPException(status_code=503, detail="No chart data is available yet. Start the bridge and select a broker symbol.")
        freshness = (now_dt() - datetime.fromisoformat(row["observed_at"]).astimezone(timezone.utc)).total_seconds()
        if freshness > BRIDGE_ONLINE_SECONDS or freshness < -30:
            if catalog_symbol:
                return JSONResponse(status_code=202, content={"status": "waiting"})
            raise HTTPException(status_code=503, detail="The market feed is stale or the bridge is offline.")
        payload = json.loads(row["payload_json"])
    return {**payload, "source": bridge["platform"], "freshness_seconds": max(0, int(freshness)), "candles": payload["candles"][-count:]}


@app.post("/api/v1/bridge/market", dependencies=[Depends(check_bridge_token)])
def update_bridge_market_data(body: BridgeMarketData):
    return store_bridge_market_data(body, "MT5")


def store_bridge_market_data(body: BridgeMarketData, platform: str, *, personal=False):
    observed_at = body.observed_at.astimezone(timezone.utc)
    age = (now_dt() - observed_at).total_seconds()
    if age < -30 or age > 60:
        raise HTTPException(status_code=422, detail="Market data timestamp is stale or future-dated")
    with db_conn() as db:
        bridge = bridge_snapshot(db, platform, body.bridge_id if personal else None)
        if (not bridge or not bridge["online"] or bridge["bridge_id"] != body.bridge_id
                or bridge.get("account_trade_mode") != "DEMO"):
            raise HTTPException(status_code=409, detail="A fresh heartbeat from this demo bridge is required")
        allowed = not personal and body.symbol in load_risk(db).allowed_symbols
        if not allowed and not db.execute(
            "SELECT 1 FROM market_catalog WHERE bridge_id=? AND symbol=?", (body.bridge_id, body.symbol)
        ).fetchone():
            raise HTTPException(status_code=403, detail="Market symbol is not in the configured broker allowlist")
        payload = body.model_dump(mode="json")
        db.execute(
            """INSERT INTO market_data(bridge_id,symbol,timeframe,observed_at,payload_json)
               VALUES(?,?,?,?,?) ON CONFLICT(bridge_id,symbol,timeframe) DO UPDATE SET
               observed_at=excluded.observed_at,payload_json=excluded.payload_json""",
            (body.bridge_id, body.symbol, body.timeframe, observed_at.isoformat(), json.dumps(payload)),
        )
    return {"ok": True, "symbol": body.symbol, "timeframe": body.timeframe, "candle_count": len(body.candles)}


@app.post("/api/v1/webhooks/tradingview")
def tradingview_webhook(signal: SignalIn, x_webhook_secret: str | None = Header(default=None)):
    _check_secret(x_webhook_secret or signal.secret, WEBHOOK_SECRET, "Webhook secret")
    now = now_dt()
    signal_time = signal.timestamp.astimezone(timezone.utc)
    age = (now - signal_time).total_seconds()
    payload = json.loads(signal.model_dump_json(exclude={"secret"}))
    received = now_iso()

    with db_conn() as db:
        try:
            db.execute("""INSERT INTO signals(signal_id,symbol,action,timeframe,signal_timestamp,entry,stop_loss,take_profit,confidence,strategy,received_at,status,reason,payload_json)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                signal.signal_id, signal.symbol, signal.action, signal.timeframe, signal_time.isoformat(),
                signal.entry, signal.stop_loss, signal.take_profit, signal.confidence, signal.strategy, received,
                "RECEIVED", "Validating", json.dumps(payload),
            ))
        except sqlite3.IntegrityError:
            add_event(db, "WARN", "Duplicate signal blocked", "This signal ID has already been received", signal.signal_id)
            return {"accepted": False, "duplicate": True, "signal_id": signal.signal_id, "status": "DUPLICATE_BLOCKED", "execution": "NOT_SENT"}

        risk = load_risk(db)
        reasons = signal_validation_reasons(signal, risk, age)
        mode = get_runtime(db, "mode", "MANUAL")
        emergency_stop = get_runtime(db, "emergency_stop", "0") == "1"
        if mode in ("PAUSED", "STOPPED") or emergency_stop:
            reasons.append("System is paused or emergency stop is active")
        if get_runtime(db, "daily_loss_lock_utc", "") == now.date().isoformat():
            reasons.append("Daily loss circuit breaker is active until the next UTC trading day")
        if mode == "AUTO_DEMO":
            bridge = bridge_snapshot(db)
            if not DEMO_EXECUTION_ENABLED or not BRIDGE_API_TOKEN:
                reasons.append("Demo automation is not enabled or the bridge token is missing")
            if not bridge or not bridge["online"] or bridge.get("account_trade_mode") != "DEMO" or not bridge.get("trade_allowed"):
                reasons.append("A connected, trade-enabled MT5 demo bridge is required for demo auto mode")
        if reasons:
            status, reason, level = "REJECTED", "; ".join(reasons), "WARN"
            title = "Signal rejected by validation"
        elif mode == "AUTO_DEMO":
            cur = db.execute("INSERT INTO execution_jobs(signal_id,source,status,created_at,reason) VALUES(?,?,?,?,?)", (signal.signal_id, "AUTO_DEMO", "QUEUED", received, "Automatically queued in operator-enabled demo mode; broker preflight required"))
            status = "QUEUED_FOR_DEMO_AUTO"
            reason = f"Queued as demo job #{cur.lastrowid}; broker quote and risk checks still have final veto."
            level = "WARN"
            title = "Signal automatically queued for MT5 demo preflight"
            db.execute("UPDATE signals SET status=?,reason=?,approved_at=? WHERE signal_id=?", (status, reason, received, signal.signal_id))
        elif mode == "MANUAL":
            status, reason, level = "AWAITING_CONFIRMATION", "Passed initial signal checks; current broker quote and risk checks are still required.", "INFO"
            title = "Signal awaiting manual approval"
        else:
            status, reason, level = "REJECTED", "System mode does not permit new signal execution", "WARN"
            title = "Signal rejected by mode gate"
        db.execute("UPDATE signals SET status=?,reason=? WHERE signal_id=?", (status, reason, signal.signal_id))
        add_event(db, level, title, reason, signal.signal_id)

    execution = "QUEUED_DEMO" if status == "QUEUED_FOR_DEMO_AUTO" else "NOT_SENT"
    return {"accepted": status != "REJECTED", "duplicate": False, "signal_id": signal.signal_id, "status": status, "reason": reason, "execution": execution}


@app.get("/api/v1/dashboard", dependencies=[Depends(require_user)])
def dashboard():
    with db_conn() as db:
        mode = get_runtime(db, "mode", "MANUAL")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
        risk = load_risk(db)
        platform = selected_platform(db)
        signals = [_signal_columns(r) for r in db.execute("SELECT * FROM signals ORDER BY received_at DESC LIMIT 25")]
        events = [dict(r) for r in db.execute("SELECT id,created_at,level,title,detail,signal_id FROM events ORDER BY id DESC LIMIT 25")]
        counts = {r["status"]: r["n"] for r in db.execute("SELECT status,COUNT(*) n FROM signals GROUP BY status")}
        jobs = [dict(r) for r in db.execute("SELECT id,signal_id,status,created_at,claimed_at,completed_at,broker_order_id,broker_deal_id,volume,executed_price,reason FROM execution_jobs ORDER BY id DESC LIMIT 10")]
        bridge = bridge_snapshot(db)
        daily_loss_lock = get_runtime(db, "daily_loss_lock_utc", "") == now_dt().date().isoformat()
        positions = []
        position_status = db.execute(
            "SELECT seen_at FROM bridge_position_status WHERE bridge_id=?",
            (bridge["bridge_id"],),
        ).fetchone() if bridge else None
        positions_available = bool(
            bridge and bridge["online"] and bridge.get("account_trade_mode") == "DEMO"
            and position_status
            and (now_dt() - datetime.fromisoformat(position_status["seen_at"])).total_seconds() <= 60
        )
        if positions_available:
            positions = [dict(r) for r in db.execute(
                "SELECT ticket,symbol,action,volume,entry_price,current_price,stop_loss,take_profit,floating_pnl,swap,opened_at,seen_at "
                "FROM bridge_positions WHERE bridge_id=? AND seen_at>=? ORDER BY opened_at DESC",
                (bridge["bridge_id"], (now_dt() - timedelta(seconds=60)).isoformat()),
            )]
    account = None
    if bridge:
        account = {k: bridge.get(k) for k in (
            "account_server", "account_company", "account_currency", "account_trade_mode",
            "account_balance", "account_equity", "account_margin", "account_free_margin",
            "account_leverage", "open_positions", "daily_trade_count", "daily_realized_pnl",
            "floating_pnl", "closed_trade_count", "winning_trade_count", "profit_factor",
            "max_drawdown_pct",
        )}
    return {
        "mode": mode, "emergency_stop": stopped, "broker_connected": bool(bridge and bridge["online"]),
        "bridge": bridge, "bridge_platform": platform, "execution_enabled": False, "demo_execution_configured": DEMO_EXECUTION_ENABLED,
        "live_execution_supported": False, "tradingview_alerts_enabled": bool(WEBHOOK_SECRET),
        "risk_settings": risk.model_dump(), "signals": signals,
        "events": events, "signal_counts": counts, "jobs": jobs, "account": account,
        "daily_loss_lock": daily_loss_lock, "positions": positions, "positions_available": positions_available,
    }


@app.patch("/api/v1/mode", dependencies=[Depends(require_admin)])
def update_mode(body: ModeUpdate):
    with db_conn() as db:
        old_mode = get_runtime(db, "mode", "MANUAL")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
        daily_lock = get_runtime(db, "daily_loss_lock_utc", "")
        if body.mode in {"MANUAL", "AUTO_DEMO"} and daily_lock == now_dt().date().isoformat():
            raise HTTPException(status_code=409, detail="Daily loss circuit breaker is active until the next UTC trading day")
        if body.mode == "AUTO_DEMO":
            bridge = bridge_snapshot(db)
            if stopped:
                raise HTTPException(status_code=409, detail="Reset the emergency stop first; the system will remain PAUSED")
            if not DEMO_EXECUTION_ENABLED or not BRIDGE_API_TOKEN:
                raise HTTPException(status_code=503, detail="Demo automation is disabled on the API server or bridge token is missing")
            if not bridge or not bridge["online"] or bridge.get("account_trade_mode") != "DEMO" or not bridge.get("trade_allowed"):
                raise HTTPException(status_code=409, detail="A connected, trade-enabled MT5 DEMO account is required before enabling AUTO_DEMO")
        if body.mode == "STOPPED":
            db.execute("INSERT INTO runtime(key,value) VALUES('emergency_stop','1') ON CONFLICT(key) DO UPDATE SET value='1'")
            # Cancel anything not yet claimed. A currently claimed order is rechecked
            # by the bridge immediately before submission; no in-flight broker order
            # can be undone by an API mode change.
            pending = db.execute("SELECT signal_id FROM execution_jobs WHERE status='QUEUED'").fetchall()
            db.execute("UPDATE execution_jobs SET status='CANCELLED',completed_at=?,reason='Cancelled by emergency stop' WHERE status='QUEUED'", (now_iso(),))
            for item in pending:
                db.execute("UPDATE signals SET status='AWAITING_CONFIRMATION',reason='Queued job cancelled by emergency stop; manual review required',approved_at=NULL,completed_at=NULL WHERE signal_id=?", (item["signal_id"],))
        elif body.mode == "MANUAL" and old_mode != "MANUAL":
            # AUTO_DEMO jobs that have not been claimed must not run after the
            # operator returns to manual mode. They become pending manual review.
            pending = db.execute("SELECT signal_id FROM execution_jobs WHERE status='QUEUED' AND source='AUTO_DEMO'").fetchall()
            db.execute("UPDATE execution_jobs SET status='CANCELLED',completed_at=?,reason='AUTO_DEMO disabled; returned to manual review' WHERE status='QUEUED' AND source='AUTO_DEMO'", (now_iso(),))
            for item in pending:
                db.execute("UPDATE signals SET status='AWAITING_CONFIRMATION',reason='AUTO_DEMO disabled; review and approve this signal manually',approved_at=NULL,completed_at=NULL WHERE signal_id=?", (item["signal_id"],))
        db.execute("INSERT INTO runtime(key,value) VALUES('mode',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (body.mode,))
        level = "WARN" if body.mode in ("AUTO_DEMO", "PAUSED", "STOPPED") else "INFO"
        add_event(db, level, "Trading mode changed", f"Mode set to {body.mode}")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
    return {"mode": body.mode, "execution_enabled": False, "demo_auto_mode": body.mode == "AUTO_DEMO", "emergency_stop": stopped, "live_trading": False}


@app.post("/api/v1/emergency-stop/reset", dependencies=[Depends(require_admin)])
def reset_emergency_stop(body: EmergencyReset):
    with db_conn() as db:
        db.execute("INSERT INTO runtime(key,value) VALUES('emergency_stop','0') ON CONFLICT(key) DO UPDATE SET value='0'")
        db.execute("INSERT INTO runtime(key,value) VALUES('mode','PAUSED') ON CONFLICT(key) DO UPDATE SET value='PAUSED'")
        add_event(db, "WARN", "Emergency stop reset", body.reason)
    return {"mode": "PAUSED", "emergency_stop": False, "execution_enabled": False, "reason": body.reason}


@app.get("/api/v1/readiness", dependencies=[Depends(require_user)])
def readiness():
    with db_conn() as db:
        mode = get_runtime(db, "mode", "MANUAL")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
        signal_count = db.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        bridge = bridge_snapshot(db)
        platform = selected_platform(db)
        daily_loss_lock = get_runtime(db, "daily_loss_lock_utc", "") == now_dt().date().isoformat()
    blockers = []
    if not DEMO_EXECUTION_ENABLED:
        blockers.append("DEMO_EXECUTION_ENABLED is false on the API server")
    if not BRIDGE_API_TOKEN:
        blockers.append("BRIDGE_API_TOKEN is not configured")
    if platform == "MT4":
        blockers.append("MT4 provides charts. Select MT5 to place demo orders.")
    elif not bridge or not bridge["online"]:
        blockers.append("MT5 bridge agent is offline")
    elif bridge.get("account_trade_mode") != "DEMO":
        blockers.append("Connected account is not verified as a demo account")
    elif not bridge.get("trade_allowed"):
        blockers.append("MT5 terminal or account does not currently allow automated trading")
    if stopped:
        blockers.append("Emergency stop is active")
    if mode == "PAUSED":
        blockers.append("Trading mode is paused")
    if daily_loss_lock:
        blockers.append("Daily loss circuit breaker is active until the next UTC trading day")
    blockers.append("No live-account execution is supported by this project")
    return {
        "ready_for_demo_approval": not blockers[:-1], "ready": False,
        "mode": mode, "emergency_stop": stopped,
        "broker_connected": bool(bridge and bridge["online"]),
        "execution_enabled": False, "demo_execution_configured": DEMO_EXECUTION_ENABLED,
        "signal_count": signal_count, "blockers": blockers,
    }


@app.get("/api/v1/risk", dependencies=[Depends(require_user)])
def get_risk():
    with db_conn() as db:
        return load_risk(db).model_dump()


@app.put("/api/v1/risk", dependencies=[Depends(require_admin)])
def update_risk(body: RiskSettings):
    with db_conn() as db:
        db.execute("INSERT INTO settings(key,value_json) VALUES('risk',?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json", (body.model_dump_json(),))
        add_event(db, "INFO", "Risk settings updated", "Risk limits saved")
    return body.model_dump()


@app.get("/api/v1/signals", dependencies=[Depends(require_user)])
def list_signals(limit: int = Query(default=50, ge=1, le=200)):
    with db_conn() as db:
        return [_signal_columns(r) for r in db.execute("SELECT * FROM signals ORDER BY received_at DESC LIMIT ?", (limit,))]


@app.post("/api/v1/signals/{signal_id}/approve", dependencies=[Depends(require_admin)])
def approve_signal(signal_id: str, body: ApprovalIn):
    if not DEMO_EXECUTION_ENABLED:
        raise HTTPException(status_code=503, detail="Demo queue is disabled. Set DEMO_EXECUTION_ENABLED=true only after configuring the MT5 demo bridge.")
    if not BRIDGE_API_TOKEN:
        raise HTTPException(status_code=503, detail="Bridge token is not configured")
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        if selected_platform(db) != "MT5":
            raise HTTPException(status_code=409, detail="Select MT5 in Settings to approve demo orders.")
        mode = get_runtime(db, "mode", "MANUAL")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
        bridge = bridge_snapshot(db)
        if mode != "MANUAL" or stopped:
            raise HTTPException(status_code=409, detail="System must be in MANUAL mode with emergency stop cleared")
        if not bridge or not bridge["online"] or bridge.get("account_trade_mode") != "DEMO" or not bridge.get("trade_allowed"):
            raise HTTPException(status_code=409, detail="A connected, trade-enabled MT5 demo account is required")
        row = db.execute("SELECT * FROM signals WHERE signal_id=?", (signal_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Signal not found")
        if row["status"] != "AWAITING_CONFIRMATION":
            raise HTTPException(status_code=409, detail=f"Signal cannot be approved from status {row['status']}")
        risk = load_risk(db)
        age = (now_dt() - datetime.fromisoformat(row["signal_timestamp"]).astimezone(timezone.utc)).total_seconds()
        if age > min(risk.max_signal_age_seconds, MAX_SIGNAL_AGE_SECONDS):
            db.execute("UPDATE signals SET status='REJECTED',reason='Signal expired before approval',completed_at=? WHERE signal_id=?", (now_iso(), signal_id))
            add_event(db, "WARN", "Expired signal blocked", "Signal exceeded the configured age before manual approval", signal_id)
            return JSONResponse(status_code=409, content={"detail": "Signal has expired"})
        existing_job = db.execute("SELECT id,status FROM execution_jobs WHERE signal_id=?", (signal_id,)).fetchone()
        if existing_job:
            if existing_job["status"] != "CANCELLED":
                raise HTTPException(status_code=409, detail="An execution job already exists for this signal")
            job_id = existing_job["id"]
            db.execute("""UPDATE execution_jobs SET source='MANUAL',status='QUEUED',created_at=?,claimed_at=NULL,
              claimed_by=NULL,completed_at=NULL,broker_order_id=NULL,broker_deal_id=NULL,volume=NULL,
              executed_price=NULL,broker_retcode=NULL,reason='Re-approved manually for demo preflight' WHERE id=?""", (now_iso(), job_id))
        else:
            cur = db.execute("INSERT INTO execution_jobs(signal_id,source,status,created_at,reason) VALUES(?,?,?,?,?)", (signal_id, "MANUAL", "QUEUED", now_iso(), "Waiting for MT5 demo bridge"))
            job_id = cur.lastrowid
        db.execute("UPDATE signals SET status='QUEUED_FOR_DEMO',reason=?,approved_at=? WHERE signal_id=?", ("Manually approved; pending broker-side preflight on demo account", now_iso(), signal_id))
        add_event(db, "WARN", "Signal approved for demo execution", "Manual approval recorded; broker preflight still has final veto", signal_id)
        return {"approved": True, "job_id": job_id, "signal_id": signal_id, "status": "QUEUED_FOR_DEMO", "live_trading": False}


@app.post("/api/v1/signals/{signal_id}/reject", dependencies=[Depends(require_admin)])
def reject_signal(signal_id: str):
    with db_conn() as db:
        row = db.execute("SELECT status FROM signals WHERE signal_id=?", (signal_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Signal not found")
        if row["status"] != "AWAITING_CONFIRMATION":
            raise HTTPException(status_code=409, detail="Only pending signals can be rejected")
        db.execute("UPDATE signals SET status='REJECTED',reason='Rejected by operator',completed_at=? WHERE signal_id=?", (now_iso(), signal_id))
        add_event(db, "INFO", "Signal rejected by operator", "Manual review rejected signal", signal_id)
    return {"rejected": True, "signal_id": signal_id, "status": "REJECTED"}


@app.get("/api/v1/events", dependencies=[Depends(require_user)])
def list_events(limit: int = Query(default=50, ge=1, le=200)):
    with db_conn() as db:
        return [dict(r) for r in db.execute("SELECT id,created_at,level,title,detail,signal_id FROM events ORDER BY id DESC LIMIT ?", (limit,))]


@app.get("/api/v1/notifications")
def list_notifications(
    limit: int = Query(default=50, ge=1, le=100),
    unread_only: bool = False,
    user: dict = Depends(require_user),
):
    with db_conn() as db:
        rows = db.execute(
            """SELECT e.id,e.created_at,e.level,e.title,e.detail,e.signal_id,
                      (r.event_id IS NOT NULL) AS is_read
               FROM events e
               LEFT JOIN event_reads r ON r.event_id=e.id AND r.user_id=?
               WHERE (?=0 OR r.event_id IS NULL)
               ORDER BY e.id DESC LIMIT ?""",
            (user["id"], int(unread_only), limit),
        ).fetchall()
        unread_count = db.execute(
            """SELECT COUNT(*) FROM events e
               LEFT JOIN event_reads r ON r.event_id=e.id AND r.user_id=?
               WHERE r.event_id IS NULL""",
            (user["id"],),
        ).fetchone()[0]
    return {
        "items": [{**dict(row), "is_read": bool(row["is_read"])} for row in rows],
        "unread_count": unread_count,
    }


@app.post("/api/v1/notifications/{event_id}/read")
def mark_notification_read(event_id: int, user: dict = Depends(require_user)):
    with db_conn() as db:
        if not db.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Notification not found")
        db.execute(
            "INSERT OR IGNORE INTO event_reads(user_id,event_id,read_at) VALUES(?,?,?)",
            (user["id"], event_id, now_iso()),
        )
    return {"ok": True, "event_id": event_id}


@app.post("/api/v1/notifications/read-all")
def mark_all_notifications_read(user: dict = Depends(require_user)):
    with db_conn() as db:
        db.execute(
            """INSERT OR IGNORE INTO event_reads(user_id,event_id,read_at)
               SELECT ?,e.id,? FROM events e
               LEFT JOIN event_reads r ON r.event_id=e.id AND r.user_id=?
               WHERE r.event_id IS NULL""",
            (user["id"], now_iso(), user["id"]),
        )
    return {"ok": True}


def save_simulation(kind: str, body: SimulationRequest, user: dict) -> dict:
    with db_conn() as db:
        risk = load_risk(db)
        if body.symbol not in risk.allowed_symbols:
            raise HTTPException(status_code=422, detail="Symbol is not on the configured allowlist")
        result = run_simulation(
            body.model_dump(mode="json"),
            risk.model_dump(),
            signal_validation_reasons,
            SignalIn,
            RiskSettings.model_validate,
        )
        result["kind"] = kind
        with db:
            cursor = db.execute(
                """INSERT INTO simulations(user_id,kind,symbol,timeframe,created_at,request_json,result_json)
                   VALUES(?,?,?,?,?,?,?)""",
                (user["id"], kind, body.symbol, body.timeframe, now_iso(),
                 body.model_dump_json(), json.dumps(result)),
            )
            result["simulation_id"] = cursor.lastrowid
            db.execute(
                "UPDATE simulations SET result_json=? WHERE id=?",
                (json.dumps(result), cursor.lastrowid),
            )
            add_event(
                db,
                "INFO",
                "Backtest completed" if kind == "BACKTEST" else "Paper replay completed",
                f"{body.symbol} {body.timeframe}: {result['trade_count']} simulated trades; net P/L {result['net_pnl']:.2f}",
            )
    return result


@app.post("/api/v1/simulations/backtest")
def run_backtest(body: SimulationRequest, user: dict = Depends(require_user)):
    return save_simulation("BACKTEST", body, user)


@app.post("/api/v1/simulations/paper-replay")
def run_paper_replay(body: SimulationRequest, user: dict = Depends(require_user)):
    result = save_simulation("PAPER_REPLAY", body, user)
    result["disclaimer"] = "Virtual replay only. No broker or exchange orders were sent."
    return result


@app.get("/api/v1/simulations")
def list_simulations(user: dict = Depends(require_user)):
    with db_conn() as db:
        rows = db.execute(
            "SELECT id,kind,symbol,timeframe,created_at,result_json FROM simulations WHERE user_id=? ORDER BY id DESC LIMIT 50",
            (user["id"],),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "kind": row["kind"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "created_at": row["created_at"],
            "result": json.loads(row["result_json"]),
        }
        for row in rows
    ]


@app.get("/api/v1/simulations/{simulation_id}")
def get_simulation(simulation_id: int, user: dict = Depends(require_user)):
    with db_conn() as db:
        row = db.execute(
            "SELECT result_json FROM simulations WHERE id=? AND user_id=?",
            (simulation_id, user["id"]),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Simulation not found")
    return json.loads(row["result_json"])


@app.post("/api/v1/bridge/heartbeat", dependencies=[Depends(check_bridge_token)])
def bridge_heartbeat(body: BridgeHeartbeat):
    if body.bridge_id == MT4_BRIDGE_ID or body.bridge_id.startswith("personal-"):
        raise HTTPException(status_code=403, detail="Use the MT4 connection endpoint")
    return store_heartbeat(body)


def store_heartbeat(body: BridgeHeartbeat, *, personal=False):
    seen = now_iso()
    with db_conn() as db:
        db.execute("""INSERT INTO bridge_status(bridge_id,seen_at,connected,terminal_name,terminal_build,account_server,account_company,account_currency,account_trade_mode,account_balance,account_equity,account_margin,account_free_margin,account_leverage,open_positions,daily_trade_count,daily_realized_pnl,floating_pnl,closed_trade_count,winning_trade_count,profit_factor,max_drawdown_pct,trade_allowed,message)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bridge_id) DO UPDATE SET
        seen_at=excluded.seen_at,connected=excluded.connected,terminal_name=excluded.terminal_name,terminal_build=excluded.terminal_build,
        account_server=excluded.account_server,account_company=excluded.account_company,account_currency=excluded.account_currency,
        account_trade_mode=excluded.account_trade_mode,account_balance=excluded.account_balance,account_equity=excluded.account_equity,
        account_margin=excluded.account_margin,account_free_margin=excluded.account_free_margin,account_leverage=excluded.account_leverage,
        open_positions=excluded.open_positions,daily_trade_count=excluded.daily_trade_count,daily_realized_pnl=excluded.daily_realized_pnl,
        floating_pnl=excluded.floating_pnl,closed_trade_count=excluded.closed_trade_count,winning_trade_count=excluded.winning_trade_count,
        profit_factor=excluded.profit_factor,max_drawdown_pct=excluded.max_drawdown_pct,
        trade_allowed=excluded.trade_allowed,message=excluded.message""", (
            body.bridge_id, seen, int(body.connected), body.terminal_name, body.terminal_build, body.account_server,
            body.account_company, body.account_currency, body.account_trade_mode, body.account_balance, body.account_equity,
            body.account_margin, body.account_free_margin, body.account_leverage, body.open_positions,
            body.daily_trade_count, body.daily_realized_pnl, body.floating_pnl, body.closed_trade_count,
            body.winning_trade_count, body.profit_factor, body.max_drawdown_pct,
            int(body.trade_allowed), body.message,
        ))
        if personal:
            return {"ok": True, "server_time": seen, "demo_only": True}
        if not body.connected or body.account_trade_mode != "DEMO":
            if body.bridge_id != MT4_BRIDGE_ID:
                add_event(db, "WARN", "MT5 bridge safety state", body.message or "Bridge disconnected or non-demo account; execution must stay blocked")
        elif body.account_balance is not None and body.account_equity is not None and body.daily_realized_pnl is not None:
            day_start_balance = max(0.0, body.account_balance - body.daily_realized_pnl)
            max_daily_loss_pct = load_risk(db).max_daily_loss_pct
            if day_start_balance > 0 and body.account_equity <= day_start_balance * (1 - max_daily_loss_pct / 100):
                lock_daily_loss(db, datetime.fromisoformat(seen).date().isoformat())
    return {"ok": True, "server_time": seen, "demo_only": True}


@app.post("/api/v1/bridge/positions", dependencies=[Depends(check_bridge_token)])
def update_bridge_positions(body: BridgePositions):
    observed = body.observed_at.astimezone(timezone.utc)
    age = (now_dt() - observed).total_seconds()
    if age < -30 or age > 60:
        raise HTTPException(status_code=422, detail="Position snapshot is stale or future-dated")
    with db_conn() as db:
        bridge = bridge_snapshot(db, "MT5")
        if not bridge or not bridge["online"] or bridge["bridge_id"] != body.bridge_id or bridge.get("account_trade_mode") != "DEMO":
            raise HTTPException(status_code=409, detail="A fresh heartbeat from this demo bridge is required")
        old_rows = db.execute("SELECT * FROM bridge_positions WHERE bridge_id=?", (body.bridge_id,)).fetchall()
        old_positions = {row["ticket"]: dict(row) for row in old_rows}
        new_positions = {position.ticket: position for position in body.positions}
        for ticket, previous in old_positions.items():
            if ticket not in new_positions:
                add_event(db, "INFO", "Broker position closed or removed", f"{previous['symbol']} {previous['action']} position {ticket} is no longer open")
        for ticket, position in new_positions.items():
            previous = old_positions.get(ticket)
            if previous and any((
                previous["action"] != position.action,
                previous["symbol"] != position.symbol,
                previous["volume"] != position.volume,
                previous["entry_price"] != position.entry_price,
                previous["stop_loss"] != position.stop_loss,
                previous["take_profit"] != position.take_profit,
            )):
                add_event(db, "INFO", "Broker position modified", f"{position.symbol} position {ticket} volume or stop/target changed")
            db.execute(
                """INSERT INTO bridge_positions(ticket,bridge_id,symbol,action,volume,entry_price,current_price,stop_loss,take_profit,floating_pnl,swap,opened_at,seen_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ticket) DO UPDATE SET
                   bridge_id=excluded.bridge_id,symbol=excluded.symbol,action=excluded.action,volume=excluded.volume,
                   entry_price=excluded.entry_price,current_price=excluded.current_price,stop_loss=excluded.stop_loss,
                   take_profit=excluded.take_profit,floating_pnl=excluded.floating_pnl,swap=excluded.swap,
                   opened_at=excluded.opened_at,seen_at=excluded.seen_at""",
                (ticket, body.bridge_id, position.symbol, position.action, position.volume, position.entry_price,
                 position.current_price, position.stop_loss, position.take_profit, position.floating_pnl,
                 position.swap, position.opened_at.astimezone(timezone.utc).isoformat(), observed.isoformat()),
            )
        removed = set(old_positions) - set(new_positions)
        if removed:
            db.executemany("DELETE FROM bridge_positions WHERE ticket=?", ((ticket,) for ticket in removed))
        db.execute(
            "INSERT INTO bridge_position_status(bridge_id,seen_at) VALUES(?,?) "
            "ON CONFLICT(bridge_id) DO UPDATE SET seen_at=excluded.seen_at",
            (body.bridge_id, observed.isoformat()),
        )
    return {"ok": True, "position_count": len(body.positions), "observed_at": observed.isoformat()}


@app.get("/api/v1/bridge/jobs", dependencies=[Depends(check_bridge_token)])
def bridge_jobs(bridge_id: str = Query(min_length=3, max_length=80)):
    now = now_dt()
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        mode = get_runtime(db, "mode", "MANUAL")
        stopped = get_runtime(db, "emergency_stop", "0") == "1"
        daily_lock = get_runtime(db, "daily_loss_lock_utc", "") == now.date().isoformat()
        bridge = bridge_snapshot(db)
        if mode not in ("MANUAL", "AUTO_DEMO") or stopped or daily_lock or not DEMO_EXECUTION_ENABLED:
            return {"jobs": [], "blocked": True, "reason": "API safety gate is closed"}
        if not bridge or not bridge["online"] or bridge["bridge_id"] != bridge_id or bridge.get("account_trade_mode") != "DEMO" or not bridge.get("trade_allowed"):
            return {"jobs": [], "blocked": True, "reason": "Registered demo bridge heartbeat is missing or unsafe"}
        # Never automatically requeue an expired CLAIMED job: an MT5 send may have
        # reached the broker even if the bridge lost its response. Such jobs require
        # broker-history inspection and an explicit operator decision.
        rows = db.execute("SELECT j.*,s.symbol,s.action,s.timeframe,s.signal_timestamp,s.entry,s.stop_loss,s.take_profit FROM execution_jobs j JOIN signals s ON s.signal_id=j.signal_id WHERE j.status='QUEUED' AND j.source=? ORDER BY j.id LIMIT 1", (mode,)).fetchall()
        jobs = []
        for row in rows:
            db.execute("UPDATE execution_jobs SET status='CLAIMED',claimed_at=?,claimed_by=? WHERE id=? AND status='QUEUED'", (now.isoformat(), bridge_id, row["id"]))
            jobs.append({k: row[k] for k in ("id", "signal_id", "source", "symbol", "action", "timeframe", "signal_timestamp", "entry", "stop_loss", "take_profit")})
        return {"jobs": jobs, "blocked": False, "demo_only": True}


@app.post("/api/v1/bridge/jobs/{job_id}/result", dependencies=[Depends(check_bridge_token)])
def bridge_job_result(job_id: int, body: BridgeResult):
    with db_conn() as db:
        row = db.execute("SELECT * FROM execution_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Execution job not found")
        if row["status"] in ("EXECUTED", "REJECTED", "CANCELLED"):
            return {"ok": True, "duplicate_report": True, "status": row["status"]}
        if row["status"] == "UNKNOWN" and not (body.reconciled and body.outcome == "EXECUTED"):
            return {"ok": True, "duplicate_report": True, "status": row["status"], "message": "Unknown outcomes may only be resolved by broker-history evidence"}
        if row["claimed_by"] != body.bridge_id:
            raise HTTPException(status_code=409, detail="Job is not claimed by this bridge")
        completed = now_iso()
        db.execute("""UPDATE execution_jobs SET status=?,completed_at=?,broker_order_id=?,broker_deal_id=?,volume=?,executed_price=?,broker_retcode=?,reason=? WHERE id=?""", (
            body.outcome, completed, body.broker_order_id, body.broker_deal_id, body.volume,
            body.executed_price, body.broker_retcode, body.reason, job_id,
        ))
        signal_status = "EXECUTED_DEMO" if body.outcome == "EXECUTED" else ("EXECUTION_UNKNOWN" if body.outcome == "UNKNOWN" else "REJECTED_BY_BROKER")
        db.execute("UPDATE signals SET status=?,reason=?,completed_at=? WHERE signal_id=?", (signal_status, body.reason or body.outcome, completed, row["signal_id"]))
        add_event(db, "WARN" if body.outcome != "EXECUTED" else "INFO", f"MT5 demo result: {body.outcome}", body.reason or "Bridge reported order result", row["signal_id"])
    return {"ok": True, "status": body.outcome, "signal_status": signal_status}


@app.get("/api/v1/bridge/config", dependencies=[Depends(check_bridge_token)])
def bridge_config():
    with db_conn() as db:
        daily_lock = get_runtime(db, "daily_loss_lock_utc", "")
        return {
            "demo_execution_enabled": DEMO_EXECUTION_ENABLED,
            "mode": get_runtime(db, "mode", "MANUAL"),
            "emergency_stop": get_runtime(db, "emergency_stop", "0") == "1",
            "daily_loss_lock": daily_lock == now_dt().date().isoformat(),
            "risk_settings": load_risk(db).model_dump(),
            "max_signal_age_seconds": MAX_SIGNAL_AGE_SECONDS,
        }


def lock_daily_loss(db: sqlite3.Connection, today: str) -> str:
    if get_runtime(db, "daily_loss_lock_utc", "") != today:
        db.execute(
            "INSERT INTO runtime(key,value) VALUES('daily_loss_lock_utc',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (today,),
        )
        if get_runtime(db, "mode", "PAUSED") != "STOPPED":
            db.execute("UPDATE runtime SET value='PAUSED' WHERE key='mode'")
        add_event(db, "ERROR", "Daily loss circuit breaker activated", "New trades locked until the next UTC trading day")
    return get_runtime(db, "mode", "PAUSED")


@app.post("/api/v1/bridge/circuit-breaker", dependencies=[Depends(check_bridge_token)])
def activate_daily_loss_circuit_breaker():
    today = now_dt().date()
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        mode = lock_daily_loss(db, today.isoformat())
    return {"ok": True, "mode": mode, "daily_loss_lock": True, "unlock_day_utc": (today + timedelta(days=1)).isoformat()}


@app.get("/api/v1/bridge/reconciliation", dependencies=[Depends(check_bridge_token)])
def bridge_reconciliation(bridge_id: str = Query(min_length=3, max_length=80)):
    """Return unresolved claims old enough to inspect against broker history."""
    stale_before = (now_dt() - timedelta(seconds=60)).isoformat()
    with db_conn() as db:
        bridge = bridge_snapshot(db)
        if not bridge or not bridge["online"] or bridge["bridge_id"] != bridge_id or bridge.get("account_trade_mode") != "DEMO":
            raise HTTPException(status_code=409, detail="An online demo bridge heartbeat is required")
        rows = db.execute("""SELECT j.id,j.signal_id,j.status,j.created_at,j.claimed_at,s.symbol,s.action
          FROM execution_jobs j JOIN signals s ON s.signal_id=j.signal_id
          WHERE j.status='UNKNOWN' OR (j.status='CLAIMED' AND j.claimed_at<?)
          ORDER BY j.id LIMIT 50""", (stale_before,)).fetchall()
    return {"jobs": [dict(r) for r in rows], "instruction": "Match the unique MyfxTA:<job_id> comment in broker order/deal history. Never retry an unresolved order."}


app.get("/api/v1/market-preview")(public_market_preview)
app.include_router(crypto_router, dependencies=[Depends(require_user)])
if os.getenv("VERCEL") != "1":
    app.mount("/", StaticFiles(directory=str(APP_DIR.parent / "frontend"), html=True), name="frontend")
