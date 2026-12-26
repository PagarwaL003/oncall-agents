"""Orders service: checkout. Reserves stock, charges the customer and stores the order."""

import json
import logging
import uuid
from contextlib import asynccontextmanager, suppress
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from prometheus_client import Counter
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text

from . import chaos, settings
from .db import Leak, make_engine
from .telemetry import instrument

log = logging.getLogger("orders")

PROMOTIONS = {"WELCOME10": Decimal("0.10"), "SPRING5": Decimal("0.05")}
REDIS_HOST = urlsplit(settings.REDIS_URL).netloc
CENTS = Decimal("0.01")
ORDERS_CREATED = Counter("orders_created_total", "Orders stored successfully")


class Item(BaseModel):
    sku: str
    qty: int = Field(gt=0, le=10)


class Checkout(BaseModel):
    items: list[Item] = Field(min_length=1, max_length=10)
    promo_code: str | None = None
    idempotency_key: str = Field(min_length=8, max_length=64)


def apply_promotion(total: Decimal, code: str) -> Decimal:
    rate = PROMOTIONS[code.upper()]
    return (total * (1 - rate)).quantize(CENTS, rounding=ROUND_HALF_UP)


def _create_schema() -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS orders ("
                " id TEXT PRIMARY KEY, total NUMERIC(10, 2) NOT NULL, promo_code TEXT,"
                " items JSONB NOT NULL, auth_code TEXT NOT NULL,"
                " created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        )


def _save_order(order_id: str, total: Decimal, promo_code: str | None, lines: list, auth_code: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO orders (id, total, promo_code, items, auth_code)"
                " VALUES (:id, :total, :promo, CAST(:items AS JSONB), :auth)"
            ),
            {"id": order_id, "total": total, "promo": promo_code, "items": json.dumps(lines), "auth": auth_code},
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _create_schema()
    app.state.http = httpx.AsyncClient(timeout=5.0)
    app.state.redis = Redis.from_url(settings.REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5)
    log.info("orders %s ready", settings.APP_VERSION)
    yield
    leak.release()
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="orders", lifespan=lifespan)
instrument(app)
app.include_router(chaos.router)
engine = make_engine()

chaos.register(leak_db_connections=False)
leak = Leak(lambda: engine, lambda: chaos.get("leak_db_connections"))
chaos.on_reset(leak.release)


@app.post("/orders", status_code=201)
async def create_order(req: Checkout, request: Request) -> dict[str, Any]:
    redis: Redis = request.app.state.redis
    key = f"orders:idempotency:{req.idempotency_key}"
    try:
        first_attempt = await redis.set(key, "pending", nx=True, ex=600)
    except RedisError as exc:
        # Without the idempotency store a retried checkout could charge twice, so refuse.
        log.error("idempotency store unavailable (redis at %s): %s", REDIS_HOST, exc)
        raise HTTPException(status_code=503, detail="checkout temporarily unavailable") from None
    if not first_attempt:
        raise HTTPException(status_code=409, detail="duplicate checkout request")
    if chaos.get("leak_db_connections"):
        await run_in_threadpool(leak.one)
    try:
        order = await _checkout(req, request.app.state.http)
    except Exception:
        with suppress(RedisError):
            await redis.delete(key)
        raise
    with suppress(RedisError):
        await redis.set(key, order["order_id"], ex=600)
    return order


async def _post(http: httpx.AsyncClient, service: str, url: str, payload: dict) -> httpx.Response:
    try:
        return await http.post(url, json=payload)
    except httpx.TransportError as exc:
        log.error("could not reach %s at %s: %s", service, url, exc)
        raise HTTPException(status_code=502, detail=f"{service} unavailable") from None


async def _checkout(req: Checkout, http: httpx.AsyncClient) -> dict[str, Any]:
    order_id = "ord_" + uuid.uuid4().hex[:12]
    items = [item.model_dump() for item in req.items]

    reserved = await _post(http, "inventory", f"{settings.INVENTORY_URL}/reserve", {"order_id": order_id, "items": items})
    if reserved.status_code == 409:
        raise HTTPException(status_code=409, detail=reserved.json().get("detail", "out of stock"))
    if reserved.is_error:
        log.error("inventory /reserve failed with %d for order %s", reserved.status_code, order_id)
        raise HTTPException(status_code=502, detail="inventory unavailable")
    reservation = reserved.json()
    total = Decimal(str(reservation["total"])).quantize(CENTS)

    if req.promo_code and settings.version_at_least("1.1.0"):
        total = apply_promotion(total, req.promo_code)

    charged = await _post(http, "payments", f"{settings.PAYMENTS_URL}/charge", {"order_id": order_id, "amount": float(total)})
    if charged.is_error:
        log.error("payments /charge failed with %d for order %s", charged.status_code, order_id)
        raise HTTPException(status_code=502, detail="payment failed")
    auth_code = charged.json()["auth_code"]

    await run_in_threadpool(_save_order, order_id, total, req.promo_code, reservation["lines"], auth_code)
    ORDERS_CREATED.inc()
    log.info("order %s created, total %s", order_id, total)
    return {"order_id": order_id, "total": float(total), "status": "confirmed"}
