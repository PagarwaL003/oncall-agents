"""Stand-in for an external payment provider (a bank's API).

It is outside our system, so it runs with TELEMETRY=off and Prometheus doesn't scrape it:
no traces, logs or metrics reach our monitoring, just like a real third party. Agents can
only see it from the payments side.
"""

import asyncio
import random
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from . import chaos
from .telemetry import instrument

app = FastAPI(title="payment-provider")
instrument(app)
app.include_router(chaos.router)
chaos.register(extra_latency_ms=0, error_rate=0.0)

# The bank accepts ISO 4217 currency codes only, in capitals, as its API documents.
CURRENCIES = {"USD", "EUR", "GBP", "INR"}


class Authorization(BaseModel):
    reference: str
    amount: float
    currency: str


@app.post("/v1/authorize")
async def authorize(req: Authorization) -> dict[str, Any]:
    delay_s = random.uniform(0.06, 0.15) + chaos.get("extra_latency_ms") / 1000
    await asyncio.sleep(delay_s)
    if random.random() < chaos.get("error_rate"):
        raise HTTPException(status_code=503, detail="authorization service temporarily unavailable")
    if req.currency not in CURRENCIES:
        raise HTTPException(status_code=400, detail=f"unsupported currency {req.currency!r}")
    return {"approved": True, "auth_code": uuid.uuid4().hex[:10].upper(), "reference": req.reference}
