"""Payments service: charges an order through the external payment provider."""

import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, Field

from . import chaos, settings
from .telemetry import instrument

log = logging.getLogger("payments")

PROVIDER_REQUESTS = Counter("payment_provider_requests_total", "Calls to the payment provider", ["outcome"])
PROVIDER_LATENCY = Histogram(
    "payment_provider_request_duration_seconds",
    "Time spent waiting for the payment provider",
    buckets=(0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5),
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    timeout_s = settings.PAYMENT_PROVIDER_TIMEOUT_MS / 1000
    app.state.provider = httpx.AsyncClient(base_url=settings.PROVIDER_URL, timeout=timeout_s)
    log.info(
        "payments %s ready, payment provider timeout %d ms",
        settings.APP_VERSION,
        settings.PAYMENT_PROVIDER_TIMEOUT_MS,
    )
    yield
    await app.state.provider.aclose()


app = FastAPI(title="payments", lifespan=lifespan)
instrument(app)
app.include_router(chaos.router)


def currency() -> str:
    # 1.1.0 reads the currency from the shop's locale settings, which store it in lower case.
    # The bank only accepts upper-case ISO codes, so every charge 1.1.0 sends is rejected.
    return "usd" if settings.version_at_least("1.1.0") else "USD"


class Charge(BaseModel):
    order_id: str
    amount: float = Field(gt=0)


@app.post("/charge")
async def charge(req: Charge, request: Request) -> dict[str, Any]:
    client: httpx.AsyncClient = request.app.state.provider
    start = time.perf_counter()
    outcome = "ok"
    try:
        response = await client.post(
            "/v1/authorize",
            json={"reference": req.order_id, "amount": req.amount, "currency": currency()},
        )
        response.raise_for_status()
    except httpx.TimeoutException:
        outcome = "timeout"
        log.error(
            "payment provider timed out after %d ms (order %s)",
            settings.PAYMENT_PROVIDER_TIMEOUT_MS,
            req.order_id,
        )
        raise HTTPException(status_code=504, detail="payment provider timed out") from None
    except httpx.HTTPError as exc:
        outcome = "error"
        log.error("payment provider call failed for order %s: %s", req.order_id, exc)
        raise HTTPException(status_code=502, detail="payment provider error") from None
    finally:
        PROVIDER_REQUESTS.labels(outcome).inc()
        PROVIDER_LATENCY.observe(time.perf_counter() - start)
    return {"order_id": req.order_id, "status": "approved", "auth_code": response.json()["auth_code"]}
