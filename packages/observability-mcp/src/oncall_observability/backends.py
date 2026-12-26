"""Async clients for Prometheus, Loki and Jaeger.

Every failure becomes a BackendError. It subclasses ToolError, so when a tool lets it escape,
the model reads a useful message ("Loki at ... is unreachable") instead of a bare
"Error executing tool".
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .config import Settings

Vector = list[tuple[dict[str, str], float]]
Matrix = list[tuple[dict[str, str], list[tuple[float, float]]]]

SERVICE_CACHE_S = 30.0


class BackendError(ToolError):
    """A backend did not answer, or rejected the request."""


@dataclass(frozen=True)
class LogLine:
    ts: float  # seconds since the epoch
    line: str
    labels: dict[str, str]  # stream labels plus structured metadata (trace_id, exception_type, ...)


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _ns(ts: float) -> str:
    return str(int(ts * 1e9))


def parse_number(raw: str) -> float | None:
    """A sample value, or None for NaN and infinities (no data, or not representable in JSON)."""
    value = float(raw)
    return None if math.isnan(value) or math.isinf(value) else value


class Backends:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client
        self._services: list[str] = []
        self._services_at = 0.0

    async def _get(self, backend: str, base: str, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        try:
            return await self.client.get(base + path, params=params)
        except httpx.TimeoutException:
            raise BackendError(f"{backend} at {base} did not answer within {self.settings.timeout_s:g} s") from None
        except httpx.HTTPError as exc:
            raise BackendError(f"{backend} at {base} is unreachable ({type(exc).__name__})") from None

    @staticmethod
    def _json(backend: str, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            raise BackendError(f"{backend} answered HTTP {response.status_code} with a body that is not JSON") from None

    # Prometheus

    async def _prom(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = await self._get("Prometheus", self.settings.prometheus_url, path, params)
        body = self._json("Prometheus", response)
        if body.get("status") != "success":
            raise BackendError(f"Prometheus rejected the query: {body.get('error') or f'HTTP {response.status_code}'}")
        return body["data"]

    async def prom_raw(self, query: str) -> dict[str, Any]:
        """The raw result of an instant query: resultType plus result."""
        return await self._prom("/api/v1/query", {"query": query})

    async def prom_vector(self, query: str) -> Vector:
        data = await self.prom_raw(query)
        out: Vector = []
        if data.get("resultType") == "vector":
            for item in data["result"]:
                value = parse_number(item["value"][1])
                if value is not None:
                    out.append((item["metric"], value))
        return out

    async def prom_range(self, query: str, start: float, end: float, step: float) -> Matrix:
        params = {"query": query, "start": f"{start:.3f}", "end": f"{end:.3f}", "step": f"{step:g}"}
        data = await self._prom("/api/v1/query_range", params)
        out: Matrix = []
        for item in data.get("result", []):
            points = [(float(t), v) for t, raw in item["values"] if (v := parse_number(raw)) is not None]
            out.append((item["metric"], points))
        return out

    async def prom_alerts(self) -> list[dict[str, Any]]:
        return (await self._prom("/api/v1/alerts"))["alerts"]

    # Loki

    async def _loki(self, path: str, params: dict[str, Any]) -> Any:
        response = await self._get("Loki", self.settings.loki_url, path, params)
        if response.status_code >= 400:
            raise BackendError(f"Loki rejected the request (HTTP {response.status_code}): {response.text.strip()[:300]}")
        return self._json("Loki", response).get("data")

    async def loki_lines(
        self, query: str, start: float, end: float, limit: int, direction: str = "backward"
    ) -> list[LogLine]:
        params = {"query": query, "start": _ns(start), "end": _ns(end), "limit": limit, "direction": direction}
        data = await self._loki("/loki/api/v1/query_range", params)
        lines = [
            LogLine(int(ts) / 1e9, line, stream.get("stream", {}))
            for stream in (data or {}).get("result", [])
            for ts, line in stream.get("values", [])
        ]
        lines.sort(key=lambda entry: entry.ts, reverse=direction == "backward")
        return lines[:limit]

    async def loki_vector(self, query: str, at: float) -> Vector:
        data = await self._loki("/loki/api/v1/query", {"query": query, "time": _ns(at)})
        out: Vector = []
        for item in (data or {}).get("result", []):
            value = parse_number(item["value"][1])
            if value is not None:
                out.append((item["metric"], value))
        return out

    async def loki_label_values(self, label: str, start: float, end: float) -> list[str]:
        data = await self._loki(f"/loki/api/v1/label/{label}/values", {"start": _ns(start), "end": _ns(end)})
        return sorted(data or [])

    # Jaeger (API v3, which answers in OTLP JSON)

    async def _jaeger(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        response = await self._get("Jaeger", self.settings.jaeger_url, path, params)
        if response.status_code == 404:
            return None  # Jaeger answers an empty search with 404 "No traces found"
        if response.status_code >= 400:
            raise BackendError(f"Jaeger rejected the request (HTTP {response.status_code}): {response.text.strip()[:300]}")
        return self._json("Jaeger", response)

    async def jaeger_services(self) -> list[str]:
        body = await self._jaeger("/api/v3/services") or {}
        return sorted(s for s in body.get("services", []) if s not in self.settings.ignored_services)

    async def jaeger_find(
        self,
        service: str,
        start: float,
        end: float,
        limit: int,
        errors_only: bool = False,
        min_duration_ms: int = 0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "query.service_name": service,
            "query.start_time_min": rfc3339(start),
            "query.start_time_max": rfc3339(end),
            "query.search_depth": limit,
        }
        if errors_only:
            params["query.attributes"] = json.dumps({"error": "true"})
        if min_duration_ms > 0:
            params["query.duration_min"] = f"{int(min_duration_ms)}ms"
        body = await self._jaeger("/api/v3/traces", params) or {}
        return body.get("result", {})

    async def jaeger_trace(self, trace_id: str) -> dict[str, Any]:
        body = await self._jaeger(f"/api/v3/traces/{trace_id}") or {}
        return body.get("result", {})

    # All three

    async def known_services(self) -> list[str]:
        """Services seen by any backend in the last hour, cached for a short while."""
        if self._services and time.monotonic() - self._services_at < SERVICE_CACHE_S:
            return self._services
        s = self.settings
        now = time.time()
        answers = await asyncio.gather(
            self.prom_vector(f'max by ({s.service_label}) (up{{{s.service_label}!=""}})'),
            self.loki_label_values(s.loki_service_label, now - 3600, now),
            self.jaeger_services(),
            return_exceptions=True,
        )
        names: set[str] = set()
        failures: list[BaseException] = []
        for answer in answers:
            if isinstance(answer, BaseException):
                failures.append(answer)
            elif answer and isinstance(answer[0], tuple):
                names.update(metric.get(s.service_label, "") for metric, _ in answer)
            else:
                names.update(answer)
        names.discard("")
        if not names and failures:
            first = failures[0]
            raise first if isinstance(first, BackendError) else BackendError(str(first))
        self._services = sorted(names - s.ignored_services)
        self._services_at = time.monotonic()
        return self._services
