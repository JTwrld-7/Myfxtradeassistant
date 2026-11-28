"""Loopback listener for local MT4 terminals that use HTTP port 80."""

from fastapi import Depends, FastAPI
from fastapi.responses import PlainTextResponse

from main import check_mt4_key, mt4_heartbeat, mt4_market, mt4_symbols, mt4_watch

app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, dependencies=[Depends(check_mt4_key)])
app.add_api_route("/api/v1/mt4/heartbeat", mt4_heartbeat, methods=["POST"])
app.add_api_route("/api/v1/mt4/symbols", mt4_symbols, methods=["POST"])
app.add_api_route("/api/v1/mt4/market", mt4_market, methods=["POST"])
app.add_api_route("/api/v1/mt4/watch", mt4_watch, methods=["GET"], response_class=PlainTextResponse)
