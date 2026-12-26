"""Inventory service: the product catalogue and stock reservations, stored in Postgres."""

import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import RowMapping, text

from . import chaos, settings
from .db import Leak, make_engine
from .telemetry import instrument

log = logging.getLogger("inventory")

CATALOGUE = [
    ("sku-1001", "Mechanical keyboard", "79.00"),
    ("sku-1002", "Wireless mouse", "29.00"),
    ("sku-1003", "27-inch monitor", "249.00"),
    ("sku-1004", "USB-C dock", "119.00"),
    ("sku-1005", "Noise-cancelling headphones", "199.00"),
    ("sku-1006", "Webcam", "59.00"),
    ("sku-1007", "Laptop stand", "39.00"),
    ("sku-1008", "Desk lamp", "45.00"),
]
START_STOCK = 1_000_000

chaos.register(leak_db_connections=False)
leak = Leak(lambda: engine, lambda: chaos.get("leak_db_connections"))
chaos.on_reset(leak.release)

# Release 1.1.0 adds "sold in the last 24 hours" to the catalogue. Its query has no index to use
# and takes about a second (pg_sleep stands in for the slow scan): a performance regression that
# only a deploy explains. 1.0.0 never runs it.
SOLD_RECENTLY_SQL = "SELECT pg_sleep(1.1) /* sold_last_24h: full scan of order lines */"


def _create_schema() -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS products ("
                " sku TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " price NUMERIC(10, 2) NOT NULL, stock INTEGER NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO products (sku, name, price, stock) VALUES (:sku, :name, :price, :stock)"
                " ON CONFLICT (sku) DO NOTHING"
            ),
            [{"sku": s, "name": n, "price": Decimal(p), "stock": START_STOCK} for s, n, p in CATALOGUE],
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    _create_schema()
    log.info("inventory %s ready, database pool size %d", settings.APP_VERSION, engine.pool.size())
    yield
    leak.release()
    engine.dispose()


app = FastAPI(title="inventory", lifespan=lifespan)
instrument(app)
app.include_router(chaos.router)
engine = make_engine()

def _product(row: RowMapping) -> dict[str, Any]:
    return {"sku": row["sku"], "name": row["name"], "price": float(row["price"]), "stock": row["stock"]}


@app.get("/products")
def list_products() -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT sku, name, price, stock FROM products ORDER BY sku")).mappings().all()
        if settings.version_at_least("1.1.0"):
            conn.execute(text(SOLD_RECENTLY_SQL))
    return [_product(row) for row in rows]


@app.get("/products/{sku}")
def get_product(sku: str) -> dict[str, Any]:
    with engine.connect() as conn:
        row = (
            conn.execute(text("SELECT sku, name, price, stock FROM products WHERE sku = :sku"), {"sku": sku})
            .mappings()
            .first()
        )
    if row is None:
        raise HTTPException(status_code=404, detail=f"no product {sku}")
    return _product(row)


class Item(BaseModel):
    sku: str
    qty: int = Field(gt=0, le=10)


class Reservation(BaseModel):
    order_id: str
    items: list[Item] = Field(min_length=1, max_length=10)


@app.post("/reserve")
def reserve(req: Reservation) -> dict[str, Any]:
    if chaos.get("leak_db_connections"):
        leak.one()
    lines = []
    with engine.begin() as conn:
        # Lock rows in one global order (by SKU): two orders that touch the same
        # products in different orders would otherwise deadlock each other.
        for item in sorted(req.items, key=lambda i: i.sku):
            row = (
                conn.execute(
                    text(
                        "UPDATE products SET stock = stock - :qty"
                        " WHERE sku = :sku AND stock >= :qty RETURNING name, price"
                    ),
                    {"sku": item.sku, "qty": item.qty},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise HTTPException(status_code=409, detail=f"unknown product or not enough stock: {item.sku}")
            lines.append({"sku": item.sku, "name": row["name"], "qty": item.qty, "unit_price": float(row["price"])})
    total = sum(Decimal(str(line["unit_price"])) * line["qty"] for line in lines)
    return {"order_id": req.order_id, "lines": lines, "total": float(total)}
