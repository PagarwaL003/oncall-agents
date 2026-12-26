"""Steady fake customer traffic, so there is always something to monitor.

Run with: python -m shop.loadgen  (GATEWAY_URL and LOADGEN_RPS set the target and the rate)
"""

import asyncio
import logging
import os
import random
import uuid
from collections import Counter

import httpx

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8080")
RATE = float(os.environ.get("LOADGEN_RPS", "8"))
MAX_IN_FLIGHT = 64
REPORT_EVERY_S = 30
VALID_PROMOS = ["WELCOME10", "SPRING5"]
EXPIRED_PROMOS = ["BLACKFRIDAY", "SUMMER25"]

log = logging.getLogger("loadgen")
results: Counter[str] = Counter()


def promo_code() -> str | None:
    roll = random.random()
    if roll < 0.5:
        return None
    if roll < 0.75:
        return random.choice(VALID_PROMOS)
    return random.choice(EXPIRED_PROMOS)


async def visit(client: httpx.AsyncClient, skus: list[str]) -> None:
    roll = random.random()
    kind = "browse" if roll < 0.5 else "view" if roll < 0.7 else "checkout"
    try:
        if kind == "browse":
            response = await client.get("/products")
        elif kind == "view":
            response = await client.get(f"/products/{random.choice(skus)}")
        else:
            picked = random.sample(skus, k=random.randint(1, 3))
            items = [{"sku": sku, "qty": random.randint(1, 3)} for sku in picked]
            body = {"items": items, "promo_code": promo_code(), "idempotency_key": uuid.uuid4().hex}
            response = await client.post("/checkout", json=body)
        results[f"{kind} {response.status_code}"] += 1
    except httpx.HTTPError as exc:
        results[f"{kind} {type(exc).__name__}"] += 1


async def wait_for_catalogue(client: httpx.AsyncClient) -> list[str]:
    while True:
        try:
            response = await client.get("/products")
            if response.status_code == 200 and response.json():
                return [product["sku"] for product in response.json()]
        except httpx.HTTPError:
            pass
        log.info("waiting for the gateway at %s", GATEWAY_URL)
        await asyncio.sleep(2)


async def report() -> None:
    while True:
        await asyncio.sleep(REPORT_EVERY_S)
        log.info("last %ds: %s", REPORT_EVERY_S, dict(sorted(results.items())))
        results.clear()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    slots = asyncio.Semaphore(MAX_IN_FLIGHT)
    running: set[asyncio.Task] = set()

    def finished(task: asyncio.Task) -> None:
        running.discard(task)
        slots.release()

    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=15) as client:
        skus = await wait_for_catalogue(client)
        log.info("sending about %.0f requests per second to %s", RATE, GATEWAY_URL)
        reporter = asyncio.create_task(report())
        try:
            while True:
                await slots.acquire()
                task = asyncio.create_task(visit(client, skus))
                running.add(task)
                task.add_done_callback(finished)
                await asyncio.sleep(random.expovariate(RATE))
        finally:
            reporter.cancel()


if __name__ == "__main__":
    asyncio.run(main())
