"""Expose just the authenticated TradingView webhook through a public tunnel."""

from asyncio import timeout

from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from main import SignalIn, tradingview_webhook

app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
MAX_ALERT_BYTES = 8192


@app.post("/api/v1/webhooks/tradingview")
async def receive_alert(request: Request):
    body = bytearray()
    try:
        async with timeout(2):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_ALERT_BYTES:
                    raise HTTPException(status_code=413, detail="Alert is too large")
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="Alert body timed out") from None

    try:
        signal = SignalIn.model_validate_json(body)
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid TradingView alert") from None

    return await run_in_threadpool(
        tradingview_webhook, signal, request.headers.get("X-Webhook-Secret")
    )
