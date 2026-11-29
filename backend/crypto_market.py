"""Read-only Coinbase Exchange market data for the dashboard."""

import json
from typing import Literal
import socket
import ssl
from datetime import datetime, timezone
from functools import lru_cache
from http.client import HTTPException as HTTPClientError, HTTPSConnection
from ipaddress import IPv4Address
from threading import Event
from time import monotonic
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import APIRouter, HTTPException, Query, Response

router = APIRouter(prefix="/api/v1/crypto")
INTERVALS = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600}
EXCHANGE_URL = "https://api.exchange.coinbase.com"
EXCHANGE_HOST = "api.exchange.coinbase.com"
REQUEST_HEADERS = {"Accept": "application/json", "User-Agent": "MyfxTradeassistant"}
use_secure_dns = Event()


@lru_cache(maxsize=2)
def exchange_addresses(cache_window: int):
    with urlopen(f"https://dns.google/resolve?name={EXCHANGE_HOST}&type=A", timeout=5) as response:
        answer = json.load(response)
    addresses = [IPv4Address(row["data"]) for row in answer.get("Answer", []) if row["type"] == 1]
    return [str(address) for address in addresses if address.is_global]


class ResolvedCoinbaseConnection(HTTPSConnection):
    def __init__(self, address: str):
        super().__init__(EXCHANGE_HOST, timeout=5)
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, self.port), self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def exchange_data_via_secure_dns(path: str):
    for address in exchange_addresses(int(monotonic() // 60))[:2]:
        connection = ResolvedCoinbaseConnection(address)
        try:
            connection.request("GET", path, headers=REQUEST_HEADERS)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ValueError("Coinbase returned an error")
                return json.load(response)
        except (OSError, HTTPClientError):
            continue
        finally:
            connection.close()
    raise OSError("No Coinbase address responded")


@lru_cache(maxsize=128)
def exchange_data(path: str, cache_window: int):
    try:
        if not use_secure_dns.is_set():
            try:
                with urlopen(Request(EXCHANGE_URL + path, headers=REQUEST_HEADERS), timeout=5) as response:
                    return json.load(response)
            except URLError as error:
                if not isinstance(error.reason, socket.gaierror):
                    raise
                use_secure_dns.set()
        return exchange_data_via_secure_dns(path)
    except (OSError, ValueError, HTTPClientError):
        raise HTTPException(status_code=503, detail="Coinbase Exchange prices are unavailable. Try Refresh now.") from None


@router.get("/symbols")
def symbols():
    products = exchange_data("/products", int(monotonic() // 300))
    return [
        {"symbol": product["id"], "description": product["display_name"], "folder": "Coinbase Exchange"}
        for product in products if product["status"] == "online" and not product["trading_disabled"]
    ]


@router.get("/chart")
def chart(symbol: str = Query(pattern=r"^[A-Z0-9]{1,16}-[A-Z0-9]{1,16}$"), timeframe: str = "M1"):
    if timeframe not in INTERVALS:
        raise HTTPException(status_code=400, detail="Choose a supported chart interval")
    product = "/products/" + quote(symbol, safe="")
    window = int(monotonic() // 5)
    bars = exchange_data(f"{product}/candles?granularity={INTERVALS[timeframe]}", window)
    ticker = exchange_data(f"{product}/ticker", window)
    return {
        "last_price": ticker.get("price"), "bid": ticker["bid"], "ask": ticker["ask"], "quote_at": ticker["time"],
        "observed_at": datetime.now(timezone.utc).isoformat(), "freshness_seconds": 0,
        "price_digits": min(12, len(str(ticker["bid"]).partition(".")[2])),
        "candles": [
            {"time": datetime.fromtimestamp(ts, timezone.utc).isoformat(), "low": low,
             "high": high, "open": opened, "close": closed}
            for ts, low, high, opened, closed, *_ in sorted(bars)[-100:]
        ],
    }


def public_market_preview(
    response: Response, symbol: Literal["BTC-USD", "ETH-USD"] = "BTC-USD",
    timeframe: Literal["M1", "M5", "H1"] = "M1",
):
    data = chart(symbol, timeframe)
    data["candles"] = data["candles"][-48:]
    response.headers["Cache-Control"] = "public, max-age=0, s-maxage=15, stale-while-revalidate=30"
    return data
