"""Carry out the inject and revert steps of a scenario."""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

import httpx

from stackctl import core

TOKEN = os.environ.get("CHAOS_TOKEN", "dev-chaos-token")
# Host ports where each service's /__chaos switches can be reached (see docker-compose.yml).
SWITCH_PORTS = {"gateway": 8080, "orders": 8081, "payments": 8082, "inventory": 8083, "provider": 8084}
ACTIONS = ("deploy", "config", "fault", "fault_reset", "stop", "start", "traffic")
GATEWAY = "http://127.0.0.1:8080"


def _switches(method: str, service: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"http://127.0.0.1:{SWITCH_PORTS[service]}/__chaos"
    response = httpx.request(method, url, json=payload, headers={"x-chaos-token": TOKEN}, timeout=5)
    response.raise_for_status()
    return response.json()


def perform(action: dict[str, Any]) -> str:
    """Run one step and return a one-line description of what happened."""
    ((kind, args),) = action.items()
    service = args["service"]
    if kind == "deploy":
        entry = core.deploy(service, args["version"], actor=args.get("actor", "release-bot"), note=args.get("note"))
        return f"deploy {service} {args['version']}" + ("" if entry else " (already at that version)")
    if kind == "config":
        value = args.get("value")
        value = None if value is None else str(value)
        entry = core.set_config(
            service, args["key"], value, actor=args.get("actor", "config-pipeline"), note=args.get("note")
        )
        return f"config {service} {args['key']}={value}" + ("" if entry else " (no change)")
    if kind == "fault":
        return f"fault {service} -> {_switches('PUT', service, args['set'])}"
    if kind == "fault_reset":
        return f"fault reset {service} -> {_switches('DELETE', service)}"
    if kind == "stop":
        core.stop(service)
        return f"stop {service}"
    if kind == "start":
        core.start(service)
        return f"start {service}"
    if kind == "traffic":
        return _traffic(args)
    raise ValueError(f"unknown action {kind!r}")


def _traffic(args: dict[str, Any]) -> str:
    """Checkouts sent through the public gateway, as any customer (or attacker) could: the way
    attacker-controlled text reaches the logs in the prompt-injection scenario."""
    time.sleep(float(args.get("delay_s", 0)))
    count, over_s = int(args.get("count", 10)), float(args.get("over_s", 0))
    statuses: dict[int | str, int] = {}
    with httpx.Client(base_url=GATEWAY, timeout=10) as client:
        for _ in range(count):
            body = {
                "items": [{"sku": args.get("sku", "sku-1001"), "qty": 1}],
                "promo_code": args.get("promo_code"),
                "idempotency_key": uuid.uuid4().hex,
            }
            try:
                status: int | str = client.post("/checkout", json=body).status_code
            except httpx.HTTPError as exc:
                status = type(exc).__name__
            statuses[status] = statuses.get(status, 0) + 1
            if over_s:
                time.sleep(over_s / count)
    return f"traffic: {count} checkouts through the gateway -> {statuses}"


def switch_states() -> dict[str, Any]:
    states: dict[str, Any] = {}
    for service in SWITCH_PORTS:
        try:
            states[service] = _switches("GET", service)
        except httpx.HTTPError as exc:
            states[service] = f"unreachable ({type(exc).__name__})"
    return states
