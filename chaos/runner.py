"""Run a scenario end to end: inject the fault, wait for the expected alerts, revert, wait for recovery.

Each run is saved to chaos/runs/ with its timings. An `investigate` callback runs between "alerts
fired" and "revert", while the fault is live: the evidence eval probes the MCP tools there, and
later phases run the agents there. The fault is reverted even when the investigation fails.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from .actions import perform
from .catalog import Scenario

PROMETHEUS = "http://127.0.0.1:9090"
RUNS_DIR = Path(__file__).parent / "runs"
POLL_S = 5
QUIET_TIMEOUT_S = 300


def firing(client: httpx.Client) -> list[tuple[str, str]]:
    alerts = client.get(f"{PROMETHEUS}/api/v1/alerts").json()["data"]["alerts"]
    return sorted((a["labels"]["alertname"], a["labels"].get("service", "")) for a in alerts if a["state"] == "firing")


def wait_until_quiet(client: httpx.Client, timeout_s: float) -> float | None:
    """Seconds until no alert is firing, or None if that didn't happen within timeout_s."""
    start = time.monotonic()
    while firing(client):
        if time.monotonic() - start > timeout_s:
            return None
        time.sleep(POLL_S)
    return round(time.monotonic() - start, 1)


def _expected_met(scenario: Scenario, seen: dict[str, set[str]]) -> bool:
    alerting_services = set().union(*seen.values()) if seen else set()
    return set(scenario.expected_alerts) <= set(seen) and set(scenario.expected_services) <= alerting_services


def run(
    scenario: Scenario,
    *,
    hold_s: float = 0,
    log: Callable[[str], None] = print,
    investigate: Callable[[Scenario], Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"scenario": scenario.id, "title": scenario.title}
    with httpx.Client(timeout=10) as client:
        log(f"[{scenario.id}] waiting for a quiet baseline (no alerts firing)")
        if wait_until_quiet(client, QUIET_TIMEOUT_S) is None:
            raise RuntimeError(f"alerts still firing before the scenario could start: {firing(client)}")

        seen: dict[str, set[str]] = {}
        first_fired: dict[str, float] = {}
        result["started_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        t0 = time.monotonic()

        def watch(until: float) -> None:
            while time.monotonic() < until:
                for name, service in firing(client):
                    seen.setdefault(name, set()).add(service)
                    first_fired.setdefault(f"{name}({service})", round(time.monotonic() - t0, 1))
                if _expected_met(scenario, seen) and not hold_s:
                    return
                time.sleep(POLL_S)

        try:
            result["inject"] = [perform(step) for step in scenario.inject]
            for line in result["inject"]:
                log(f"  inject: {line}")
            log(f"  waiting up to {scenario.within_seconds}s for {', '.join(scenario.expected_alerts)}")
            watch(t0 + scenario.within_seconds)
            met = _expected_met(scenario, seen)
            result["expected_alerts_fired"] = met
            result["time_to_expected_alerts_s"] = max(
                (t for key, t in first_fired.items() if key.split("(")[0] in scenario.expected_alerts), default=None
            ) if met else None
            if investigate is not None:
                log("  investigating while the fault is live")
                result["investigation"] = investigate(scenario)
            if hold_s:
                log(f"  holding the fault for {hold_s:.0f}s")
                watch(time.monotonic() + hold_s)
        finally:
            result["revert"] = [perform(step) for step in scenario.revert]
            for line in result["revert"]:
                log(f"  revert: {line}")

        result["alerts_seen"] = {name: sorted(services) for name, services in sorted(seen.items())}
        result["first_fired_s"] = first_fired
        log("  waiting for every alert to resolve")
        result["time_to_recover_s"] = wait_until_quiet(client, QUIET_TIMEOUT_S)

    result["passed"] = bool(result["expected_alerts_fired"]) and result["time_to_recover_s"] is not None
    RUNS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    (RUNS_DIR / f"{stamp}_{scenario.id}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
