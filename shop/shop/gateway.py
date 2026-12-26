"""Gateway: the public API that the shop's website and apps call."""

import json
import logging
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

from . import chaos, settings
from .telemetry import instrument

log = logging.getLogger("gateway")

CATALOGUE_KEY = "gateway:catalogue"
CATALOGUE_TTL_S = 10


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=10.0)
    app.state.redis = Redis.from_url(settings.REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5)
    log.info("gateway %s ready", settings.APP_VERSION)
    yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="gateway", lifespan=lifespan)
instrument(app)
app.include_router(chaos.router)


async def _inventory(request: Request, path: str) -> Any:
    try:
        response = await request.app.state.http.get(f"{settings.INVENTORY_URL}{path}")
    except httpx.TransportError as exc:
        log.error("could not reach inventory for %s: %s", path, exc)
        raise HTTPException(status_code=502, detail="inventory unavailable") from None
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="product not found")
    if response.is_error:
        log.error("inventory returned %d for %s", response.status_code, path)
        raise HTTPException(status_code=502, detail="inventory unavailable")
    return response.json()


@app.get("/products")
async def products(request: Request) -> Any:
    redis: Redis = request.app.state.redis
    try:
        cached = await redis.get(CATALOGUE_KEY)
        if cached:
            return json.loads(cached)
    except RedisError as exc:
        log.warning("catalogue cache unavailable, reading from inventory: %s", exc)
    catalogue = await _inventory(request, "/products")
    with suppress(RedisError):
        await redis.set(CATALOGUE_KEY, json.dumps(catalogue), ex=CATALOGUE_TTL_S)
    return catalogue


@app.get("/products/{sku}")
async def product(sku: str, request: Request) -> Any:
    return await _inventory(request, f"/products/{sku}")


@app.post("/checkout")
async def checkout(body: dict[str, Any], request: Request) -> JSONResponse:
    try:
        response = await request.app.state.http.post(f"{settings.ORDERS_URL}/orders", json=body)
    except httpx.TransportError as exc:
        log.error("could not reach orders: %s", exc)
        raise HTTPException(status_code=502, detail="checkout unavailable") from None
    if response.status_code >= 500:
        log.error("checkout failed: orders returned %d", response.status_code)
        raise HTTPException(status_code=502, detail="checkout failed")
    return JSONResponse(response.json(), status_code=response.status_code)
