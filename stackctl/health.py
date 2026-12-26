"""Check that the shop works and that metrics, logs and traces all reach the monitoring stack."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from .core import APP_SERVICES

GATEWAY = "http://127.0.0.1:8080"
PROMETHEUS = "http://127.0.0.1:9090"
ALERTMANAGER = "http://127.0.0.1:9093"
LOKI = "http://127.0.0.1:3100"
JAEGER = "http://127.0.0.1:16686"
GRAFANA = "http://127.0.0.1:3000"
ALERT_NAMES = {"HighErrorRate", "HighLatency", "ServiceDown"}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def _missing(found: set[str]) -> str:
    missing = sorted(set(APP_SERVICES) - found)
    return f"missing: {', '.join(missing)}" if missing else "all 4 services"


def _gateway(client: httpx.Client) -> tuple[bool, str]:
    response = client.get(f"{GATEWAY}/products")
    return response.status_code == 200 and len(response.json()) > 0, f"HTTP {response.status_code}"


def _scrape_targets(client: httpx.Client) -> tuple[bool, str]:
    targets = client.get(f"{PROMETHEUS}/api/v1/targets").json()["data"]["activeTargets"]
    up = {t["labels"]["service"] for t in targets if t["labels"].get("job") == "shop" and t["health"] == "up"}
    return up == set(APP_SERVICES), _missing(up)


def _rules(client: httpx.Client) -> tuple[bool, str]:
    groups = client.get(f"{PROMETHEUS}/api/v1/rules").json()["data"]["groups"]
    names = {rule["name"] for group in groups for rule in group["rules"]}
    return ALERT_NAMES <= names, ", ".join(sorted(names)) or "none loaded"


def _alertmanager(client: httpx.Client) -> tuple[bool, str]:
    response = client.get(f"{ALERTMANAGER}/-/ready")
    return response.status_code == 200, f"HTTP {response.status_code}"


def _logs(client: httpx.Client) -> tuple[bool, str]:
    response = client.get(f"{LOKI}/loki/api/v1/label/service_name/values", params={"since": "15m"})
    found = set(response.json().get("data") or [])
    return set(APP_SERVICES) <= found, _missing(found)


def _traces(client: httpx.Client) -> tuple[bool, str]:
    # Jaeger 2.x serves query API v3; the old /api/services endpoint is gone.
    found = set(client.get(f"{JAEGER}/api/v3/services").json().get("services") or [])
    return set(APP_SERVICES) <= found, _missing(found)


def _grafana(client: httpx.Client) -> tuple[bool, str]:
    health = client.get(f"{GRAFANA}/api/health")
    dashboard = client.get(f"{GRAFANA}/api/dashboards/uid/shop-overview")
    return health.status_code == 200 and dashboard.status_code == 200, f"health {health.status_code}, dashboard {dashboard.status_code}"


def _quiet(client: httpx.Client) -> tuple[bool, str]:
    alerts = client.get(f"{PROMETHEUS}/api/v1/alerts").json()["data"]["alerts"]
    firing = sorted(f"{a['labels']['alertname']}({a['labels'].get('service', '?')})" for a in alerts if a["state"] == "firing")
    return not firing, "none firing" if not firing else "firing: " + ", ".join(firing)


CHECKS: list[tuple[str, Callable[[httpx.Client], tuple[bool, str]]]] = [
    ("gateway serves the catalogue", _gateway),
    ("prometheus scrapes every service", _scrape_targets),
    ("alert rules are loaded", _rules),
    ("alertmanager is ready", _alertmanager),
    ("loki has logs from every service", _logs),
    ("jaeger has traces from every service", _traces),
    ("grafana is up with the dashboard", _grafana),
    ("no alerts are firing", _quiet),
]


def run_checks() -> list[Check]:
    results = []
    with httpx.Client(timeout=5.0) as client:
        for name, fn in CHECKS:
            try:
                ok, detail = fn(client)
            except Exception as exc:  # a check that crashes is a failed check, with the reason
                ok, detail = False, f"{type(exc).__name__}: {exc}"
            results.append(Check(name, ok, detail))
    return results
