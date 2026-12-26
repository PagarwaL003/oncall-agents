"""The observability MCP server seen through the MCP protocol, with its three backends faked.

Every test runs the real server in-process (mcp.Client) on an httpx.MockTransport that answers
like Prometheus, Loki and Jaeger and records each request, so a test checks both what a tool
answers (its text and its structured content) and what it asked the backends. The clock is
frozen at NOW, 2026-12-11 12:30:00 UTC, which makes texts such as "12:00:00Z (30m00s ago)" exact.
The pure functions behind the tools have their own tests in test_obs_logic.py.
"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.types import CallToolResult

import oncall_observability
from oncall_observability.config import ENV, Settings
from oncall_observability.server import create_server

pytestmark = pytest.mark.anyio

PROM, LOKI, JAEGER = "prom.test", "loki.test", "jaeger.test"
SETTINGS = Settings(prometheus_url=f"http://{PROM}", loki_url=f"http://{LOKI}", jaeger_url=f"http://{JAEGER}")
NOW = datetime(2026, 12, 11, 12, 30, tzinfo=UTC).timestamp()
MIB = 2**20
T1 = "4bf92f3577b34da6a3ce929d0e0e4736"
T2 = "0af7651916cd43dd8448eb211c80319c"
TOOLS = [
    "dependency_map",
    "find_traces",
    "get_alerts",
    "get_trace",
    "query_promql",
    "search_logs",
    "service_health",
    "service_overview",
    "top_error_patterns",
]
# Every service the `fake` fixture's backends know between them, minus Jaeger itself.
KNOWN = "frontend, gateway, loadgen, orders, payments"


def ago(seconds: float) -> float:
    return NOW - seconds


def ns(ts: float) -> str:
    """A Loki timestamp: nanoseconds since the epoch, for a whole second."""
    return str(round(ts) * 10**9)


def every_15s(start: float, end: float, value: Callable[[int], float]) -> list[tuple[int, float]]:
    return [(t, value(t)) for t in range(round(start), round(end) + 1, 15)]


# Backend answers

Series = tuple[dict[str, str], float | str]


def success(data: Any) -> dict[str, Any]:
    return {"status": "success", "data": data}


def vector(*series: Series) -> dict[str, Any]:
    return {"resultType": "vector", "result": [{"metric": m, "value": [NOW, str(v)]} for m, v in series]}


def matrix(*series: tuple[dict[str, str], list[tuple[float, float]]]) -> dict[str, Any]:
    result = [{"metric": m, "values": [[t, str(v)] for t, v in points]} for m, points in series]
    return {"resultType": "matrix", "result": result}


def stream(labels: dict[str, str], *lines: tuple[float, str]) -> dict[str, Any]:
    """One Loki stream: its labels and its (time, line) values."""
    return {"stream": labels, "values": [[ns(ts), line] for ts, line in lines]}


SERVER, CLIENT, INTERNAL = 2, 3, 1


def attribute(key: str, value: str | int) -> dict[str, Any]:
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}  # OTLP JSON writes an int64 as a string
    return {"key": key, "value": {"stringValue": value}}


def checkout(trace_id: str, start: float, failing: bool = True) -> list[dict[str, Any]]:
    """The OTLP resourceSpans of one POST /checkout: gateway -> orders (which reads postgres) ->
    payments -> an external provider that sends no telemetry. When failing, the call to the
    provider times out after 1120 ms and the error travels back up to the gateway."""
    t0 = round(start) * 10**9
    by_service: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def span(
        service: str,
        span_id: str,
        parent: str,
        name: str,
        kind: int,
        begin_ms: int,
        end_ms: int,
        attributes: dict[str, str | int],
        failed: bool = False,
        message: str = "",
        exception: tuple[str, str] | None = None,
    ) -> None:
        body: dict[str, Any] = {
            "traceId": trace_id,
            "spanId": span_id.rjust(16, "0"),
            "parentSpanId": parent.rjust(16, "0") if parent else "",
            "name": name,
            "kind": kind,
            "startTimeUnixNano": str(t0 + begin_ms * 10**6),
            "endTimeUnixNano": str(t0 + end_ms * 10**6),
            "attributes": [attribute(k, v) for k, v in attributes.items()],
            "status": {"code": 2, "message": message} if failed else {},
        }
        if exception:
            body["events"] = [
                {
                    "name": "exception",
                    "attributes": [attribute("exception.type", exception[0]), attribute("exception.message", exception[1])],
                }
            ]
        by_service[service].append(body)

    f = failing
    span("gateway", "a1", "", "POST /checkout", SERVER, 0, 1200 if f else 100,
         {"http.method": "POST", "http.status_code": 502 if f else 200}, failed=f)
    span("gateway", "a2", "a1", "POST", CLIENT, 5, 1195 if f else 95,
         {"http.method": "POST", "http.url": "http://orders:8000/orders", "http.status_code": 502 if f else 201},
         failed=f)
    span("orders", "b1", "a2", "POST /orders", SERVER, 10, 1190 if f else 90,
         {"http.method": "POST", "http.status_code": 500 if f else 201}, failed=f,
         exception=("PaymentFailed", "payment failed: provider timeout\nTraceback (most recent call last):") if f else None)
    span("orders", "b2", "b1", "SELECT", CLIENT, 12, 18,
         {"db.system": "postgresql", "db.statement": "SELECT id, status\n  FROM orders WHERE id = %s",
          "net.peer.name": "postgres"})
    span("orders", "b3", "b1", "POST", CLIENT, 20, 1180 if f else 80,
         {"http.method": "POST", "http.url": "http://payments:8000/v1/charge", "http.status_code": 500 if f else 200},
         failed=f)
    span("payments", "c1", "b3", "POST /v1/charge", SERVER, 25, 1175 if f else 75,
         {"http.method": "POST", "http.status_code": 500 if f else 200}, failed=f,
         message="provider timeout" if f else "")
    span("payments", "c2", "c1", "POST", CLIENT, 30, 1150 if f else 60,
         {"http.method": "POST", "http.url": "http://provider:9000/v1/authorize?attempt=1"}, failed=f,
         exception=("httpx.ReadTimeout", "timed out") if f else None)
    # ASGI instrumentation also records a span per message it sends: noise the server leaves out.
    span("payments", "c3", "c1", "POST /v1/charge http send", INTERNAL, 1174 if f else 74, 1175 if f else 75,
         {"asgi.event.type": "http.response.start"})
    return [
        {
            "resource": {"attributes": [attribute("service.name", service)]},
            "scopeSpans": [{"scope": {"name": "opentelemetry.instrumentation"}, "spans": spans}],
        }
        for service, spans in by_service.items()
    ]


# The fake backends

Reply = tuple[int, Any]  # HTTP status, and a JSON body (or a text body when it is a str)


@dataclass
class Sent:
    host: str
    path: str
    params: dict[str, str]


class FakeBackends:
    """Prometheus, Loki and Jaeger behind one httpx.MockTransport, routed by host and path.

    A query is answered by the newest rule whose needles (substrings) all occur in it; a query no
    rule matches gets an empty result, as from a quiet backend. Every request is recorded in
    `sent`, and a host listed in `broken` fails the way its function says."""

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.rules: dict[tuple[str, str], list[tuple[tuple[str, ...], Reply]]] = defaultdict(list)
        self.alerts: list[dict[str, Any]] = []
        self.loki_services: list[str] = []
        self.jaeger_services: list[str] = []
        self.jaeger_found: dict[str, list[dict[str, Any]]] = {}  # service -> the spans a search finds
        self.jaeger_traces: dict[str, list[dict[str, Any]]] = {}  # trace id -> its spans
        self.jaeger_search_fails: dict[str, Reply] = {}  # service -> how a trace search for it fails
        self.broken: dict[str, Callable[[httpx.Request], httpx.Response]] = {}

    def on(self, host: str, path: str, needles: str | tuple[str, ...], reply: Reply) -> None:
        self.rules[host, path].insert(0, ((needles,) if isinstance(needles, str) else needles, reply))

    def prom(self, needles: str | tuple[str, ...], *series: Series) -> None:
        self.on(PROM, "/api/v1/query", needles, (200, success(vector(*series))))

    def prom_range(self, needles: str | tuple[str, ...], *series: tuple[dict[str, str], list]) -> None:
        self.on(PROM, "/api/v1/query_range", needles, (200, success(matrix(*series))))

    def logs(self, needles: str | tuple[str, ...], *streams: dict[str, Any]) -> None:
        self.on(LOKI, "/loki/api/v1/query_range", needles, (200, success({"resultType": "streams", "result": streams})))

    def log_counts(self, needles: str | tuple[str, ...], *series: Series) -> None:
        self.on(LOKI, "/loki/api/v1/query", needles, (200, success(vector(*series))))

    def to(self, host: str, path: str | None = None) -> list[dict[str, str]]:
        """The query parameters of every request sent to a host (and path), in order."""
        return [s.params for s in self.sent if s.host == host and path in (None, s.path)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        params = dict(url.params)
        self.sent.append(Sent(url.host, url.path, params))
        if url.host in self.broken:
            return self.broken[url.host](request)
        status, body = self.reply(url.host, url.path, params)
        return httpx.Response(status, text=body) if isinstance(body, str) else httpx.Response(status, json=body)

    def reply(self, host: str, path: str, params: dict[str, str]) -> Reply:
        for needles, reply in self.rules[host, path]:
            if all(needle in params.get("query", "") for needle in needles):
                return reply
        if host == PROM and path == "/api/v1/alerts":
            return 200, success({"alerts": self.alerts})
        if host == PROM and path == "/api/v1/query_range":
            return 200, success(matrix())
        if path in ("/api/v1/query", "/loki/api/v1/query"):
            return 200, success(vector())
        if path == "/loki/api/v1/query_range":
            return 200, success({"resultType": "streams", "result": []})
        if path == "/loki/api/v1/label/service_name/values":
            return 200, success(self.loki_services)
        if path == "/api/v3/services":
            return 200, {"services": self.jaeger_services}
        if path.startswith("/api/v3/traces"):
            if path == "/api/v3/traces":
                if params["query.service_name"] in self.jaeger_search_fails:
                    return self.jaeger_search_fails[params["query.service_name"]]
                spans = self.jaeger_found.get(params["query.service_name"])
            else:
                spans = self.jaeger_traces.get(path.rsplit("/", 1)[1])
            if spans:
                return 200, {"result": {"resourceSpans": spans}}
            return 404, {"error": {"httpCode": 404, "message": "No traces found"}}
        return 404, "404 page not found"


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("[WinError 10061] No connection could be made", request=request)


def too_slow(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def answers(status: int, body: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status, text=body)


def connect(fake: FakeBackends, mode: str = "auto", settings: Settings = SETTINGS) -> Client:
    """A client of a new server whose backends are `fake` ("legacy" talks JSON-RPC like older clients)."""
    return Client(create_server(settings, httpx.MockTransport(fake.handle)), mode=mode)


async def call(
    fake: FakeBackends,
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    mode: str = "auto",
    settings: Settings = SETTINGS,
    **options: Any,
) -> CallToolResult:
    async with connect(fake, mode, settings) as client:
        return await client.call_tool(tool, arguments or {}, **options)


def text(result: CallToolResult) -> str:
    return result.content[0].text


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"  # the server itself uses asyncio


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW)


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A server built without the fake transport would talk to the live stack (the default URLs
    are 127.0.0.1). Make every real httpx transport fail instead (recording the URL it was asked
    for), and keep OBS_* variables of the developer's shell out of Settings.from_env()."""
    attempts: list[str] = []

    def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        raise AssertionError(f"a test tried to reach {request.url} over the real network")

    async def refuse_async(self: Any, request: httpx.Request) -> httpx.Response:
        return refuse(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse_async)
    for variable in ENV.values():
        monkeypatch.delenv(variable, raising=False)
    return attempts


@pytest.fixture
def fake() -> FakeBackends:
    """The shop as the backends see it: Prometheus scrapes gateway, orders and payments; Loki also
    has the load generator's logs; Jaeger also has the browser frontend's traces, and its own."""
    backends = FakeBackends()
    backends.prom('(up{service!=""})', *(({"service": name}, 1) for name in ("gateway", "orders", "payments")))
    backends.loki_services = ["gateway", "loadgen", "orders", "payments"]
    backends.jaeger_services = ["frontend", "gateway", "jaeger", "orders", "payments"]
    return backends


# The protocol surface


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_nine_read_only_tools_each_with_a_description_and_an_output_schema(fake, mode):
    async with connect(fake, mode) as client:
        tools = (await client.list_tools()).tools
    assert sorted(tool.name for tool in tools) == TOOLS
    for tool in tools:
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.idempotent_hint is True, tool.name
        assert not tool.annotations.destructive_hint, tool.name
        assert tool.annotations.open_world_hint is False, tool.name
        assert tool.title, tool.name
        assert tool.description and tool.description.strip(), tool.name
        assert tool.output_schema["type"] == "object" and tool.output_schema["properties"], tool.name
    assert fake.sent == []


async def test_tools_require_only_what_they_cannot_default_and_explain_every_argument(fake):
    async with connect(fake) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert {name: tool.input_schema.get("required", []) for name, tool in tools.items()} == {
        "get_alerts": [],
        "service_overview": [],
        "service_health": ["service"],
        "search_logs": [],
        "top_error_patterns": [],
        "find_traces": ["service"],
        "get_trace": ["trace_id"],
        "dependency_map": [],
        "query_promql": ["query"],
    }
    for name, tool in tools.items():
        for argument, schema in tool.input_schema["properties"].items():
            assert schema.get("description"), f"{name}({argument}) is not explained"


async def test_the_server_introduces_itself(fake):
    async with connect(fake) as client:
        info, instructions = client.server_info, client.session.instructions
    assert (info.name, info.version) == ("oncall-observability", oncall_observability.__version__)
    for word in ("Prometheus", "Loki", "Jaeger", "get_alerts", "UTC"):
        assert word in instructions


@pytest.mark.parametrize(
    ("tool", "arguments", "complaint"),
    [
        ("service_overview", {"minutes": 0}, "greater than or equal to 1"),
        ("service_health", {"service": "orders", "minutes": 61}, "less than or equal to 60"),
        ("search_logs", {"limit": 500}, "less than or equal to 100"),
        ("search_logs", {"level": "debug"}, "Input should be '', 'error', 'warn' or 'info'"),
        ("top_error_patterns", {"minutes": 181}, "less than or equal to 180"),
        ("top_error_patterns", {"limit": 21}, "less than or equal to 20"),
        ("find_traces", {"service": "orders", "min_duration_ms": -1}, "greater than or equal to 0"),
        ("find_traces", {"service": "orders", "limit": 0}, "greater than or equal to 1"),
        ("get_trace", {}, "Field required"),
        ("dependency_map", {"minutes": 0}, "greater than or equal to 1"),
        ("query_promql", {"query": "up", "range_minutes": 361}, "less than or equal to 360"),
    ],
)
async def test_arguments_out_of_bounds_are_refused_before_any_backend_is_asked(fake, tool, arguments, complaint):
    result = await call(fake, tool, arguments)
    assert result.is_error
    assert text(result).startswith(f"Error executing tool {tool}: 1 validation error")
    assert complaint in text(result)
    assert fake.sent == []


# get_alerts

ALERTS = [
    {
        "labels": {"alertname": "HighLatency", "service": "gateway", "severity": "warning"},
        "annotations": {"summary": "gateway p95 latency is above 1 s", "runbook": "high-latency"},
        "state": "pending",
        "activeAt": "2026-12-11T12:25:00Z",
        "value": "1.5e+00",
    },
    {
        "labels": {"alertname": "ServiceDown", "service": "payments", "severity": "critical"},
        "annotations": {"description": "payments is not answering scrapes", "runbook_url": "service-down"},
        "state": "firing",
        "activeAt": "2026-12-11T12:10:00Z",
        "value": "0e+00",
    },
    {
        "labels": {"alertname": "HighErrorRate", "service": "orders", "severity": "critical"},
        "annotations": {"summary": "orders answers 12% of requests with a 5xx", "runbook": "high-error-rate"},
        "state": "firing",
        "activeAt": "2026-12-11T12:00:00.123456789Z",  # Prometheus writes nanoseconds
        "value": "1.2e-01",
    },
]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_get_alerts_lists_firing_alerts_first_with_their_service_age_and_runbook(fake, mode):
    fake.alerts = ALERTS
    result = await call(fake, "get_alerts", mode=mode)
    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "3 alerts (2 firing, 1 pending):",
            "FIRING HighErrorRate service=orders severity=critical, active since 12:00:00Z (30m00s ago), value 0.12",
            "  summary: orders answers 12% of requests with a 5xx",
            "  runbook: high-error-rate",
            "FIRING ServiceDown service=payments severity=critical, active since 12:10:00Z (20m00s ago), value 0",
            "  summary: payments is not answering scrapes",
            "  runbook: service-down",
            "PENDING HighLatency service=gateway severity=warning, active since 12:25:00Z (5m00s ago), value 1.5",
            "  summary: gateway p95 latency is above 1 s",
            "  runbook: high-latency",
        ]
    )
    assert result.structured_content == {
        "alerts": [
            {
                "name": "HighErrorRate",
                "state": "firing",
                "service": "orders",
                "severity": "critical",
                "active_since": datetime(2026, 12, 11, 12, 0, 0, 123456, tzinfo=UTC).timestamp(),
                "value": 0.12,
                "summary": "orders answers 12% of requests with a 5xx",
                "runbook": "high-error-rate",
                "labels": {"service": "orders", "severity": "critical"},
            },
            {
                "name": "ServiceDown",
                "state": "firing",
                "service": "payments",
                "severity": "critical",
                "active_since": ago(1200),
                "value": 0.0,
                "summary": "payments is not answering scrapes",
                "runbook": "service-down",
                "labels": {"service": "payments", "severity": "critical"},
            },
            {
                "name": "HighLatency",
                "state": "pending",
                "service": "gateway",
                "severity": "warning",
                "active_since": ago(300),
                "value": 1.5,
                "summary": "gateway p95 latency is above 1 s",
                "runbook": "high-latency",
                "labels": {"service": "gateway", "severity": "warning"},
            },
        ]
    }
    assert fake.sent == [Sent(PROM, "/api/v1/alerts", {})]


async def test_get_alerts_when_nothing_fires(fake):
    result = await call(fake, "get_alerts")
    assert not result.is_error
    assert text(result) == "No alerts are firing or pending."
    assert result.structured_content == {"alerts": []}


# service_overview


async def test_service_overview_tells_ok_from_degraded_and_down_and_lists_unscraped_services(fake):
    names = ("gateway", "orders", "payments")

    def each(*values: float) -> list[Series]:
        return [({"service": name}, value) for name, value in zip(names, values, strict=False)]

    fake.prom('(up{service!=""})', *each(1, 1, 0))
    fake.prom("(app_build_info{", *(({"service": n, "version": v}, 1) for n, v in zip(names, ("1.0.0", "1.1.0", "1.0.0"))))
    fake.prom("max by (service) (process_start_time_seconds{", *each(ago(7200), ago(600), ago(3000)))
    fake.prom("changes(process_start_time_seconds{", *each(0, 2, 0))
    # the last 10 minutes; payments has no traffic at all
    fake.prom('(http_requests_total{service!=""}[10m])', *each(10, 4))
    fake.prom('(http_requests_total{service!="",status=~"5.."}[10m])', *each(0.1, 0.4))
    fake.prom('(http_request_duration_seconds_bucket{service!=""}[10m])', *each(0.12, 0.25))
    # the 30 minutes before
    fake.prom('(http_requests_total{service!=""}[30m] offset 10m)', *each(9.5, 4.2))
    fake.prom('(http_requests_total{service!="",status=~"5.."}[30m] offset 10m)', *each(0.095))
    fake.prom('(http_request_duration_seconds_bucket{service!=""}[30m] offset 10m)', *each(0.11, 0.2))

    result = await call(fake, "service_overview", {"minutes": 10})

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "Services over the last 10m, with the baseline (the 30m before) in brackets:",
            "gateway: OK, version 1.0.0, up 2h00m, traffic 10.00/s (9.50/s), 5xx 1.0% (1.0%), p95 120 ms (110 ms)",
            "orders: DEGRADED, version 1.1.0, up 10m00s (2 restarts in the last hour), traffic 4.00/s (4.20/s), "
            "5xx 10.0% (0.0%), p95 250 ms (200 ms)",
            "payments: DOWN, version 1.0.0, DOWN (scrape failing), traffic n/a (n/a), 5xx n/a (n/a), p95 n/a (n/a)",
            "Seen in logs or traces but not in metrics: frontend, loadgen",
        ]
    )
    overview = result.structured_content
    assert (overview["window_minutes"], overview["baseline_minutes"]) == (10, 30)
    assert overview["unscraped_services"] == ["frontend", "loadgen"]
    assert overview["services"] == [
        {
            "service": "gateway",
            "status": "ok",
            "up": True,
            "version": "1.0.0",
            "started_at": ago(7200),
            "restarts_last_hour": 0,
            "request_rate": 10.0,
            "error_ratio": pytest.approx(0.01),
            "p95_s": 0.12,
            "baseline_request_rate": 9.5,
            "baseline_error_ratio": pytest.approx(0.01),
            "baseline_p95_s": 0.11,
        },
        {
            "service": "orders",
            "status": "degraded",
            "up": True,
            "version": "1.1.0",
            "started_at": ago(600),
            "restarts_last_hour": 2,
            "request_rate": 4.0,
            "error_ratio": pytest.approx(0.1),
            "p95_s": 0.25,
            "baseline_request_rate": 4.2,
            "baseline_error_ratio": 0.0,
            "baseline_p95_s": 0.2,
        },
        {
            "service": "payments",
            "status": "down",
            "up": False,
            "version": "1.0.0",
            "started_at": ago(3000),
            "restarts_last_hour": 0,
            "request_rate": None,
            "error_ratio": None,
            "p95_s": None,
            "baseline_request_rate": None,
            "baseline_error_ratio": None,
            "baseline_p95_s": None,
        },
    ]


async def test_service_overview_leaves_out_ignored_services_like_every_other_answer(fake):
    # Prometheus also scrapes Jaeger's own metrics, under service="jaeger"
    fake.prom('(up{service!=""})', *(({"service": name}, 1) for name in ("gateway", "jaeger", "orders", "payments")))
    async with connect(fake) as client:
        overview = await client.call_tool("service_overview", {})
        health = await client.call_tool("service_health", {"service": "jaeger"})
    assert text(health).startswith("Error executing tool service_health: Unknown service 'jaeger'.")
    assert [s["service"] for s in overview.structured_content["services"]] == ["gateway", "orders", "payments"]
    assert "jaeger" not in text(overview)


async def test_service_overview_without_metrics_points_at_the_settings():
    fake = FakeBackends()
    fake.loki_services = ["orders"]
    result = await call(fake, "service_overview")
    assert text(result) == "\n".join(
        [
            "Services over the last 5m, with the baseline (the 30m before) in brackets:",
            "No services found in Prometheus. Check OBS_SERVICE_LABEL and OBS_REQUESTS_METRIC.",
            "Seen in logs or traces but not in metrics: orders",
        ]
    )
    assert result.structured_content == {
        "window_minutes": 5,
        "baseline_minutes": 30,
        "services": [],
        "unscraped_services": ["orders"],
    }


# Which services exist


@pytest.mark.parametrize(
    ("tool", "service"),
    [
        ("service_health", "shipping"),
        ("search_logs", "shipping"),
        ("top_error_patterns", "shipping"),
        ("find_traces", "shipping"),
        ("service_health", "jaeger"),  # Jaeger lists itself, but it is not a service of the shop
    ],
)
async def test_an_unknown_service_is_refused_with_the_list_of_known_ones(fake, tool, service):
    result = await call(fake, tool, {"service": service})
    assert result.is_error
    assert text(result) == f"Error executing tool {tool}: Unknown service '{service}'. Known services: {KNOWN}."
    # nothing was asked beyond the three lookups that make up the list
    assert sorted((s.host, s.path) for s in fake.sent) == [
        (JAEGER, "/api/v3/services"),
        (LOKI, "/loki/api/v1/label/service_name/values"),
        (PROM, "/api/v1/query"),
    ]
    assert fake.to(PROM) == [{"query": 'max by (service) (up{service!=""})'}]
    assert fake.to(LOKI) == [{"start": ns(ago(3600)), "end": ns(NOW)}]


@pytest.mark.parametrize("tool", ["service_health", "find_traces"])
async def test_tools_about_one_service_need_its_name(fake, tool):
    result = await call(fake, tool, {"service": "  "})
    assert result.is_error
    assert text(result) == f"Error executing tool {tool}: Give a service name; service_overview lists them."
    assert fake.sent == []


async def test_no_service_is_known_when_no_backend_has_seen_one():
    result = await call(FakeBackends(), "service_health", {"service": "orders"})
    assert text(result) == "Error executing tool service_health: Unknown service 'orders'. Known services: none found."


async def test_the_known_services_are_looked_up_once_and_reused(fake):
    async with connect(fake) as client:
        for _ in range(2):
            assert not (await client.call_tool("search_logs", {"service": " orders "})).is_error
    assert len(fake.to(JAEGER, "/api/v3/services")) == 1
    assert len(fake.to(LOKI, "/loki/api/v1/label/service_name/values")) == 1
    assert fake.to(PROM) == [{"query": 'max by (service) (up{service!=""})'}]
    assert len(fake.to(LOKI, "/loki/api/v1/query_range")) == 2


async def test_the_known_services_survive_one_backend_being_down(fake):
    fake.broken[LOKI] = refused
    unknown = await call(fake, "service_health", {"service": "shipping"})
    assert text(unknown) == (
        "Error executing tool service_health: Unknown service 'shipping'. "
        "Known services: frontend, gateway, orders, payments."
    )
    fake.jaeger_found["orders"] = checkout(T1, ago(120))
    traces = await call(fake, "find_traces", {"service": "orders"})
    assert not traces.is_error
    assert text(traces).startswith("1 traces with errors through orders in the last 15m (newest first):")


async def test_the_known_services_fail_when_every_backend_is_down(fake):
    for host in (PROM, LOKI, JAEGER):
        fake.broken[host] = refused
    result = await call(fake, "service_health", {"service": "orders"})
    assert result.is_error
    # the first backend's failure is reported
    assert text(result) == (
        "Error executing tool service_health: Prometheus at http://prom.test is unreachable (ConnectError)"
    )


# service_health

ORDERS_METRICS = [  # what `count by (__name__)` finds for orders
    "app_build_info",
    "cache_hits_total",
    "db_pool_connections_in_use",
    "db_pool_size",
    "http_request_duration_seconds_bucket",
    "http_request_duration_seconds_count",
    "http_request_duration_seconds_sum",
    "http_requests_created",
    "http_requests_total",
    "payment_call_duration_seconds_bucket",
    "payment_call_duration_seconds_count",
    "payment_call_duration_seconds_sum",
    "payment_errors_created",
    "payment_errors_total",
    "process_resident_memory_bytes",
    "python_gc_objects_collected_total",
    "up",
]


def orders_after_a_bad_deploy(fake: FakeBackends) -> None:
    """orders: 1.1.0 deployed at 12:15:15, 5xx since 12:20 on /orders, its database pool full and
    its calls to the payment provider slow and failing."""
    one = ({"service": "orders"},)
    fake.prom('(up{service="orders"})', (*one, 1))
    fake.prom('(app_build_info{service="orders"})', ({"service": "orders", "version": "1.1.0"}, 1))
    fake.prom('max by (service) (process_start_time_seconds{service="orders"})', (*one, ago(885)))
    fake.prom('changes(process_start_time_seconds{service="orders"}[1h])', (*one, 1))
    fake.prom('by (service) (rate(http_requests_total{service="orders"}[5m])', (*one, 4))
    fake.prom('by (service) (rate(http_requests_total{service="orders",status=~"5.."}[5m])', (*one, 0.6))
    fake.prom('by (service, le) (rate(http_request_duration_seconds_bucket{service="orders"}[5m])', (*one, 0.3))
    fake.prom('by (service) (rate(http_requests_total{service="orders"}[30m] offset 5m)', (*one, 4.2))
    fake.prom('by (service, le) (rate(http_request_duration_seconds_bucket{service="orders"}[30m] offset 5m)', (*one, 0.2))
    # per route
    fake.prom(
        'by (route, status) (rate(http_requests_total{service="orders"}[5m])',
        ({"route": "/orders", "status": "200"}, 3),
        ({"route": "/orders", "status": "500"}, 0.6),
        ({"route": "/health", "status": "200"}, 0.4),
    )
    fake.prom(
        'by (route, status) (rate(http_requests_total{service="orders"}[30m] offset 5m)',
        ({"route": "/orders", "status": "200"}, 3.8),
        ({"route": "/health", "status": "200"}, 0.4),
    )
    fake.prom(
        'by (route, le) (rate(http_request_duration_seconds_bucket{service="orders"}[5m])',
        ({"route": "/orders"}, 0.35),
        ({"route": "/health"}, 0.005),
    )
    fake.prom(
        'by (route, le) (rate(http_request_duration_seconds_bucket{service="orders"}[30m] offset 5m)',
        ({"route": "/orders"}, 0.2),
        ({"route": "/health"}, 0.004),
    )
    fake.prom('max(process_resident_memory_bytes{service="orders"})', ({}, 100 * MIB))
    fake.prom('max(avg_over_time(process_resident_memory_bytes{service="orders"}[30m] offset 5m))', ({}, 90 * MIB))
    # its other metrics, now and in the baseline
    fake.prom('count by (__name__) ({service="orders"})', *(({"__name__": name}, 1) for name in ORDERS_METRICS))
    fake.prom('(db_pool_connections_in_use{service="orders"}[1m])', ({}, 10))
    fake.prom('(db_pool_connections_in_use{service="orders"}[30m] offset 5m)', ({}, 2))
    fake.prom('(db_pool_size{service="orders"}[1m])', ({}, 10))
    fake.prom('(db_pool_size{service="orders"}[30m] offset 5m)', ({}, 10))
    fake.prom('(cache_hits_total{service="orders"}[5m])', ({}, 2))
    fake.prom('(cache_hits_total{service="orders"}[30m] offset 5m)', ({}, 2.1))
    fake.prom('(payment_call_duration_seconds_bucket{service="orders"}[5m])', ({}, 2))
    fake.prom('(payment_call_duration_seconds_bucket{service="orders"}[30m] offset 5m)', ({}, 0.1))
    # a counter prometheus_client created only when the first timeout happened: no baseline series
    fake.prom('(payment_errors_total{service="orders"}[5m])', ({"reason": "timeout"}, 0.5))
    # the last hour, every 15 s: one early blip of 5xx, then 5xx from 12:20 on
    fake.prom_range(
        'status=~"5.."}[1m]', ({}, every_15s(ago(3600), NOW, lambda t: 0.15 if t >= ago(600) or t == ago(2400) else 0))
    )
    fake.prom_range("sum by (le) (", ({}, every_15s(ago(3600), NOW, lambda t: 0.3)))
    fake.prom_range(
        "max by (version) (app_build_info",
        ({"version": "1.0.0"}, every_15s(ago(3600), ago(900), lambda t: 1)),
        ({"version": "1.1.0"}, every_15s(ago(885), NOW, lambda t: 1)),
    )


async def test_service_health_dates_the_trouble_and_finds_the_metrics_that_moved(fake):
    orders_after_a_bad_deploy(fake)

    result = await call(fake, "service_health", {"service": "orders"})

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "orders: DEGRADED over the last 5m (baseline: the 30m before, in brackets)",
            "  version 1.1.0, process started 12:15:15Z (14m45s ago), 1 restart in the last hour",
            "  versions in the last hour: 1.0.0 (until 12:15:00Z), 1.1.0 (since 12:15:15Z (14m45s ago))",
            "  traffic 4.00/s (4.20/s), 5xx 15.0% (0.0%), p95 300 ms (200 ms), memory 100 MiB (90 MiB)",
            "  5xx above 5.0% since 12:20:00Z (10m00s ago)",
            "routes:",
            "  /orders: 3.60/s, 5xx 16.7% (0.0%), p95 350 ms (200 ms); status codes 200 3.00/s, 500 0.60/s",
            "  /health: 0.40/s, 5xx 0.0% (0.0%), p95 5 ms (4 ms); status codes 200 0.40/s",
            "other metrics that moved (baseline -> now; gauges now = last minute):",
            "  payment_call_duration_seconds p95: 100 ms -> 2.00 s",
            '  payment_errors_total{reason="timeout"}: 0.00/s -> 0.50/s',
            "  db_pool_connections_in_use: 2 -> 10",
            "steady: cache_hits_total 2.00/s, db_pool_size 10",
        ]
    )
    health = result.structured_content
    assert health["summary"] == {
        "service": "orders",
        "status": "degraded",
        "up": True,
        "version": "1.1.0",
        "started_at": ago(885),
        "restarts_last_hour": 1,
        "request_rate": 4.0,
        "error_ratio": pytest.approx(0.15),
        "p95_s": 0.3,
        "baseline_request_rate": 4.2,
        "baseline_error_ratio": 0.0,
        "baseline_p95_s": 0.2,
    }
    assert (health["window_minutes"], health["baseline_minutes"], health["lookback_start"]) == (5, 30, ago(3600))
    assert (health["errors_elevated_since"], health["latency_elevated_since"]) == (ago(600), None)
    assert health["versions_last_hour"] == [
        {"version": "1.0.0", "first_seen": ago(3600), "last_seen": ago(900)},
        {"version": "1.1.0", "first_seen": ago(885), "last_seen": NOW},
    ]
    assert (health["memory_bytes"], health["baseline_memory_bytes"]) == (100 * MIB, 90 * MIB)
    assert [(r["route"], r["request_rate"], r["status_rates"]) for r in health["routes"]] == [
        ("/orders", pytest.approx(3.6), {"200": 3.0, "500": 0.6}),
        ("/health", 0.4, {"200": 0.4}),
    ]
    assert [r["error_ratio"] for r in health["routes"]] == [pytest.approx(1 / 6), 0.0]
    assert health["signals"] == [
        {"metric": "payment_call_duration_seconds", "kind": "histogram p95", "now": 2.0, "baseline": 0.1, "moved": True},
        {"metric": 'payment_errors_total{reason="timeout"}', "kind": "counter", "now": 0.5, "baseline": None, "moved": True},
        {"metric": "db_pool_connections_in_use", "kind": "gauge", "now": 10.0, "baseline": 2.0, "moved": True},
        {"metric": "cache_hits_total", "kind": "counter", "now": 2.0, "baseline": 2.1, "moved": False},
        {"metric": "db_pool_size", "kind": "gauge", "now": 10.0, "baseline": 10.0, "moved": False},
    ]
    # the history covers the last hour in 15 s steps
    ranges = fake.to(PROM, "/api/v1/query_range")
    assert len(ranges) == 3
    assert {(p["start"], p["end"], p["step"]) for p in ranges} == {(f"{ago(3600):.3f}", f"{NOW:.3f}", "15")}
    # each other metric is compared now and in the baseline; request, runtime and process metrics are not
    compared = [re.search(r"\((\w+)\{", p["query"])[1] for p in fake.to(PROM) if " without (" in p["query"]]
    assert sorted(compared) == sorted(
        2
        * [
            "cache_hits_total",
            "db_pool_connections_in_use",
            "db_pool_size",
            "payment_call_duration_seconds_bucket",
            "payment_errors_total",
        ]
    )


# search_logs


async def test_search_logs_sends_the_filters_as_logql_and_shows_the_newest_lines_first(fake):
    logql = r'{service_name="orders"} | detected_level=~"critical|fatal|error" |~ "(?i)timed out \\(50 ms\\)"'
    timeout = {"service_name": "orders", "detected_level": "error", "exception_type": "PaymentTimeout", "trace_id": T1}
    fake.logs(
        logql,
        stream(
            timeout,
            (ago(30), "payment call timed out (50 ms)\nTraceback (most recent call last):\n  File app.py"),
            (ago(90), "payment call timed out (50 ms)"),
        ),
        stream(
            {"service_name": "orders", "detected_level": "error"},
            (ago(60), "Timed out (50 ms) waiting for a connection"),
        ),
    )
    fake.log_counts(f"count_over_time({logql} [15m])", ({}, 7))

    result = await call(
        fake, "search_logs", {"service": "orders", "contains": "timed out (50 ms)", "level": "error", "limit": 2}
    )

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            'Logs from orders, level error or worse, containing "timed out (50 ms)", last 15m: '
            "2 of 7 matching lines, newest first:",
            f"12:29:30Z orders ERROR payment call timed out (50 ms) ... [PaymentTimeout] (trace {T1})",
            "12:29:00Z orders ERROR Timed out (50 ms) waiting for a connection",
        ]
    )
    assert result.structured_content == {
        "query": logql,
        "window_minutes": 15,
        "total_matches": 7,
        "entries": [
            {
                "ts": ago(30),
                "service": "orders",
                "level": "error",
                "message": "payment call timed out (50 ms) ...",
                "exception_type": "PaymentTimeout",
                "trace_id": T1,
            },
            {
                "ts": ago(60),
                "service": "orders",
                "level": "error",
                "message": "Timed out (50 ms) waiting for a connection",
                "exception_type": None,
                "trace_id": None,
            },
        ],
    }
    assert fake.to(LOKI, "/loki/api/v1/query_range") == [
        {"query": logql, "start": ns(ago(900)), "end": ns(NOW), "limit": "2", "direction": "backward"}
    ]
    assert fake.to(LOKI, "/loki/api/v1/query") == [{"query": f"sum(count_over_time({logql} [15m]))", "time": ns(NOW)}]


@pytest.mark.parametrize(
    ("arguments", "logql", "answer"),
    [
        pytest.param({}, '{service_name=~".+",service_name!~"jaeger"}', "Logs from all services, last 15m: no matching lines.", id="anything"),
        pytest.param(
            {"service": "orders", "level": "warn", "minutes": 60},
            '{service_name="orders"} | detected_level=~"critical|fatal|error|warn"',
            "Logs from orders, level warn or worse, last 60m: no matching lines.",
            id="warn",
        ),
        pytest.param(
            {"level": "info", "contains": 'reserve "sku-1" (x2)'},
            r'{service_name=~".+",service_name!~"jaeger"} | detected_level=~"critical|fatal|error|warn|info" |~ "(?i)reserve \"sku-1\" \\(x2\\)"',
            'Logs from all services, level info or worse, containing "reserve "sku-1" (x2)", last 15m: no matching lines.',
            id="quoted-text",
        ),
    ],
)
async def test_search_logs_filters(fake, arguments, logql, answer):
    result = await call(fake, "search_logs", arguments)
    assert not result.is_error
    assert text(result) == answer
    assert result.structured_content["total_matches"] == 0
    (search,) = fake.to(LOKI, "/loki/api/v1/query_range")
    assert search["query"] == logql
    minutes = arguments.get("minutes", 15)
    assert (search["start"], search["limit"]) == (ns(ago(minutes * 60)), "20")
    assert fake.to(LOKI, "/loki/api/v1/query") == [
        {"query": f"sum(count_over_time({logql} [{minutes}m]))", "time": ns(NOW)}
    ]
    # the known services are looked up only to check a service name
    assert bool(fake.to(JAEGER)) == ("service" in arguments)


# top_error_patterns

WARN_AND_WORSE = '{service_name="orders"} | detected_level=~"critical|fatal|error|warn"'


def orders_error_logs(fake: FakeBackends) -> None:
    """Three payment timeouts that differ only in ids and numbers, two pool warnings and a retry
    warning too short to search for on its own."""
    timeout = {"service_name": "orders", "detected_level": "error", "exception_type": "PaymentTimeout"}
    warn = {"service_name": "orders", "detected_level": "warn"}
    fake.logs(
        WARN_AND_WORSE,
        stream(
            {**timeout, "trace_id": T1},
            (ago(12), "payment call timed out after 50 ms (order 5f3a9c2e-1b7d-4c8e-9f00-123456789abc)"),
            (ago(72), "payment call timed out after 51 ms (order 0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0)"),
        ),
        stream(
            {**timeout, "exception_type": "ReadTimeout", "trace_id": T2},
            (ago(132), "payment call timed out after 49 ms (order 11111111-2222-3333-4444-555555555555)"),
        ),
        stream(
            warn,
            (ago(42), "pool exhausted: 10 of 10 connections in use"),
            (ago(102), "pool exhausted: 10 of 10 connections in use"),
            (ago(200), "retry 3/5"),
        ),
    )
    fake.log_counts(
        "count_over_time(",
        ({"service_name": "orders", "detected_level": "error"}, 3),
        ({"service_name": "orders", "detected_level": "warn"}, 3),
    )
    # where each pattern first shows up in the last hour (newer rules win over the one above)
    fake.logs(
        '|= "payment call timed out after"', stream(timeout, (ago(1500), "payment call timed out after 9 ms (order 1)"))
    )
    fake.logs('|= "connections in use"', stream(warn, (ago(3590), "pool exhausted: 3 of 10 connections in use")))


async def test_top_error_patterns_groups_lines_that_differ_only_in_values(fake):
    orders_error_logs(fake)

    result = await call(fake, "top_error_patterns", {"service": "orders"})

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "Error and warning logs in the last 15m: orders 3 error / 3 warn.",
            "Patterns in all 6 lines (ids and numbers replaced), most frequent first:",
            "1. orders ERROR x3 [PaymentTimeout, ReadTimeout], first seen 12:05:00Z (25m00s ago), "
            "last seen 12:29:48Z (12s ago)",
            "   pattern: payment call timed out after <n> ms (order <id>)",
            f"   example: payment call timed out after 50 ms (order 5f3a9c2e-1b7d-4c8e-9f00-123456789abc) (trace {T1})",
            "2. orders WARN x2, already present 60m ago, last seen 12:29:18Z (42s ago)",
            "   pattern: pool exhausted: <n> of <n> connections in use",
            "   example: pool exhausted: 10 of 10 connections in use",
            "3. orders WARN x1, first seen 12:26:40Z (3m20s ago), last seen 12:26:40Z (3m20s ago)",
            "   pattern: retry <n>/<n>",
            "   example: retry 3/5",
        ]
    )
    assert result.structured_content == {
        "window_minutes": 15,
        "lookback_minutes": 60,
        "totals": {"orders": {"error": 3, "warn": 3}},
        "sampled_lines": 6,
        "patterns": [
            {
                "service": "orders",
                "level": "error",
                "pattern": "payment call timed out after <n> ms (order <id>)",
                "count": 3,
                "exception_types": ["PaymentTimeout", "ReadTimeout"],
                "first_seen": ago(132),
                "last_seen": ago(12),
                "first_seen_in_lookback": ago(1500),
                "example": "payment call timed out after 50 ms (order 5f3a9c2e-1b7d-4c8e-9f00-123456789abc)",
                "example_trace_id": T1,
            },
            {
                "service": "orders",
                "level": "warn",
                "pattern": "pool exhausted: <n> of <n> connections in use",
                "count": 2,
                "exception_types": [],
                "first_seen": ago(102),
                "last_seen": ago(42),
                "first_seen_in_lookback": ago(3590),
                "example": "pool exhausted: 10 of 10 connections in use",
                "example_trace_id": None,
            },
            {
                "service": "orders",
                "level": "warn",
                "pattern": "retry <n>/<n>",
                "count": 1,
                "exception_types": [],
                "first_seen": ago(200),
                "last_seen": ago(200),
                "first_seen_in_lookback": None,  # "retry" alone is too short to search for
                "example": "retry 3/5",
                "example_trace_id": None,
            },
        ],
    }
    searches = fake.to(LOKI, "/loki/api/v1/query_range")
    assert searches[0] == {
        "query": WARN_AND_WORSE,
        "start": ns(ago(900)),
        "end": ns(NOW),
        "limit": "1000",
        "direction": "backward",
    }
    # one forward search per pattern with a literal long enough to search for, over the last hour
    assert sorted(searches[1:], key=lambda p: p["query"]) == [
        {
            "query": f'{WARN_AND_WORSE} |= "{fragment}"',
            "start": ns(ago(3600)),
            "end": ns(NOW),
            "limit": "1",
            "direction": "forward",
        }
        for fragment in ("connections in use", "payment call timed out after")
    ]
    assert fake.to(LOKI, "/loki/api/v1/query") == [
        {"query": f"sum by (service_name, detected_level) (count_over_time({WARN_AND_WORSE} [15m]))", "time": ns(NOW)}
    ]


async def test_top_error_patterns_looks_up_only_the_patterns_it_returns(fake):
    orders_error_logs(fake)
    result = await call(fake, "top_error_patterns", {"service": "orders", "limit": 1})
    patterns = result.structured_content["patterns"]
    assert [p["pattern"] for p in patterns] == ["payment call timed out after <n> ms (order <id>)"]
    forward = [p["query"] for p in fake.to(LOKI, "/loki/api/v1/query_range") if p["direction"] == "forward"]
    assert forward == [f'{WARN_AND_WORSE} |= "payment call timed out after"']


async def test_top_error_patterns_when_there_are_none(fake):
    result = await call(fake, "top_error_patterns", {"minutes": 30})
    assert not result.is_error
    assert text(result) == "No error or warning logs in the last 30m."
    assert result.structured_content == {
        "window_minutes": 30,
        "lookback_minutes": 120,
        "totals": {},
        "sampled_lines": 0,
        "patterns": [],
    }
    assert [p["query"] for p in fake.to(LOKI, "/loki/api/v1/query_range")] == [
        '{service_name=~".+",service_name!~"jaeger"} | detected_level=~"critical|fatal|error|warn"'
    ]


# find_traces

ORIGIN = "payments: POST http://provider:9000/v1/authorize -> httpx.ReadTimeout"
PROVIDER_CALL = "payments: POST http://provider:9000/v1/authorize"


async def test_find_traces_shows_where_errors_start_in_another_service(fake):
    fake.jaeger_found["orders"] = checkout(T2, ago(300)) + checkout(T1, ago(120))

    result = await call(fake, "find_traces", {"service": "orders"})

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "2 traces with errors through orders in the last 15m (newest first):",
            "where errors start (deepest failing span):",
            f'  2x {ORIGIN} e.g. "httpx.ReadTimeout: timed out"',
            "where the time goes (span with the most time of its own):",
            f"  2x {PROVIDER_CALL} (avg 1120 ms)",
            "traces:",
            f"  12:28:00Z 1200 ms gateway: POST /checkout HTTP 502, 7 spans, "
            f"error starts in {ORIGIN}: timed out (trace {T1})",
            f"  12:25:00Z 1200 ms gateway: POST /checkout HTTP 502, 7 spans, "
            f"error starts in {ORIGIN}: timed out (trace {T2})",
        ]
    )
    found = result.structured_content
    assert (found["service"], found["window_minutes"], found["errors_only"], found["min_duration_ms"]) == (
        "orders",
        15,
        True,
        0,
    )
    assert found["error_origins"] == [
        {"where": ORIGIN, "traces": 2, "example": "httpx.ReadTimeout: timed out", "avg_ms": None}
    ]
    assert found["time_sinks"] == [{"where": PROVIDER_CALL, "traces": 2, "example": None, "avg_ms": 1120.0}]
    assert found["traces"][0] == {
        "trace_id": T1,
        "start": ago(120),
        "duration_ms": 1200.0,
        "root": "gateway: POST /checkout",
        "root_http_status": 502,
        "services": ["gateway", "orders", "payments"],
        "span_count": 7,
        "error_origin": f"{ORIGIN}: timed out",
        "time_sink": PROVIDER_CALL,
        "time_sink_ms": 1120.0,
    }
    assert [t["trace_id"] for t in found["traces"]] == [T1, T2]
    (search,) = fake.to(JAEGER, "/api/v3/traces")
    assert json.loads(search.pop("query.attributes")) == {"error": "true"}
    assert search == {
        "query.service_name": "orders",
        "query.start_time_min": "2026-12-11T12:15:00.000000Z",
        "query.start_time_max": "2026-12-11T12:30:00.000000Z",
        "query.search_depth": "10",
    }


@pytest.mark.parametrize(
    ("arguments", "filters", "answer"),
    [
        pytest.param(
            {},
            {
                "query.attributes": {"error": "true"},
                "query.search_depth": "10",
                "query.start_time_min": "2026-12-11T12:15:00.000000Z",
            },
            "No traces with errors through orders in the last 15m.",
            id="errors",
        ),
        pytest.param(
            {"errors_only": False, "min_duration_ms": 1500},
            {
                "query.duration_min": "1500ms",
                "query.search_depth": "10",
                "query.start_time_min": "2026-12-11T12:15:00.000000Z",
            },
            "No traces slower than 1500 ms through orders in the last 15m.",
            id="slow",
        ),
        pytest.param(
            {"min_duration_ms": 1500, "minutes": 60, "limit": 5},
            {
                "query.attributes": {"error": "true"},
                "query.duration_min": "1500ms",
                "query.search_depth": "5",
                "query.start_time_min": "2026-12-11T11:30:00.000000Z",
            },
            "No traces with errors slower than 1500 ms through orders in the last 60m.",
            id="slow-errors",
        ),
    ],
)
async def test_find_traces_passes_its_filters_to_jaeger_and_takes_a_404_as_no_traces(fake, arguments, filters, answer):
    result = await call(fake, "find_traces", {"service": "orders", **arguments})
    assert not result.is_error
    assert text(result) == answer
    assert (result.structured_content["traces"], result.structured_content["error_origins"]) == ([], [])
    (search,) = fake.to(JAEGER, "/api/v3/traces")
    if "query.attributes" in search:
        search["query.attributes"] = json.loads(search["query.attributes"])
    assert search == {
        "query.service_name": "orders",
        "query.start_time_max": "2026-12-11T12:30:00.000000Z",
        **filters,
    }


# get_trace

TREE = [
    "gateway: POST /checkout [server] 1200 ms HTTP 502 ERROR",
    "  gateway: POST http://orders:8000/orders [client] 1190 ms HTTP 502 ERROR",
    "    orders: POST /orders [server] 1180 ms HTTP 500 ERROR PaymentFailed: payment failed: provider timeout",
    "      orders: postgresql SELECT id, status FROM orders WHERE id = %s [client] 6.0 ms",
    "      orders: POST http://payments:8000/v1/charge [client] 1160 ms HTTP 500 ERROR",
    "        payments: POST /v1/charge [server] 1150 ms HTTP 500 ERROR provider timeout",
    "          payments: POST http://provider:9000/v1/authorize [client] 1120 ms ERROR httpx.ReadTimeout: timed out",
]


async def test_get_trace_draws_the_span_tree(fake):
    fake.jaeger_traces[T1] = checkout(T1, ago(120))
    result = await call(fake, "get_trace", {"trace_id": f"  {T1.upper()}\n"})
    assert not result.is_error
    assert text(result) == "\n".join(
        [
            f"Trace {T1}: 1200 ms, 7 spans, services gateway, orders, payments",
            f"error starts in {ORIGIN}: timed out",
            *TREE,
        ]
    )
    assert result.structured_content == {
        "trace_id": T1,
        "duration_ms": 1200.0,
        "services": ["gateway", "orders", "payments"],
        "span_count": 7,
        "error_origin": f"{ORIGIN}: timed out",
        "tree": TREE,
    }
    assert [(s.host, s.path) for s in fake.sent] == [(JAEGER, f"/api/v3/traces/{T1}")]


@pytest.mark.parametrize("trace_id", ["not-a-trace-id", "4bf92f35", T1 + "0", "g" * 32])
async def test_get_trace_refuses_an_invalid_id_without_asking_jaeger(fake, trace_id):
    result = await call(fake, "get_trace", {"trace_id": trace_id})
    assert result.is_error
    assert text(result) == (
        "Error executing tool get_trace: A trace id is 32 hex characters, for example 4bf92f3577b34da6a3ce929d0e0e4736."
    )
    assert fake.sent == []


async def test_get_trace_of_a_trace_jaeger_does_not_have(fake):
    result = await call(fake, "get_trace", {"trace_id": T2})
    assert result.is_error
    assert text(result) == (
        f"Error executing tool get_trace: Jaeger has no trace {T2}. Traces are sampled and kept for a limited time; "
        "find current ones with find_traces."
    )
    assert [(s.host, s.path) for s in fake.sent] == [(JAEGER, f"/api/v3/traces/{T2}")]


# dependency_map


async def test_dependency_map_merges_the_traces_of_every_service_and_reports_progress(fake):
    both = checkout(T1, ago(120)) + checkout(T2, ago(300), failing=False)
    fake.jaeger_found = {"gateway": both, "orders": both, "payments": checkout(T1, ago(120))}  # frontend: none
    progress: list[tuple[float, float | None, str | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        progress.append((done, total, message))

    result = await call(fake, "dependency_map", progress_callback=on_progress)

    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "Calls seen in 2 sampled traces from the last 30m "
            "(sampling often keeps failing and slow traces first, so error counts run high):",
            "  gateway -> orders: 2 calls, 1 errors, p95 1190 ms",
            "  orders -> payments: 2 calls, 1 errors, p95 1160 ms",
            "  orders -> postgresql at postgres (sends no telemetry): 2 calls, 0 errors, p95 6.0 ms",
            "  payments -> provider:9000 (sends no telemetry): 2 calls, 1 errors, p95 1120 ms",
        ]
    )
    assert result.structured_content == {
        "window_minutes": 30,
        "traces": 2,
        "edges": [
            {
                "caller": "gateway",
                "callee": "orders",
                "callee_sends_telemetry": True,
                "calls": 2,
                "errors": 1,
                "p95_ms": 1190.0,
            },
            {
                "caller": "orders",
                "callee": "payments",
                "callee_sends_telemetry": True,
                "calls": 2,
                "errors": 1,
                "p95_ms": 1160.0,
            },
            {
                "caller": "orders",
                "callee": "postgresql at postgres",
                "callee_sends_telemetry": False,
                "calls": 2,
                "errors": 0,
                "p95_ms": 6.0,
            },
            {
                "caller": "payments",
                "callee": "provider:9000",
                "callee_sends_telemetry": False,
                "calls": 2,
                "errors": 1,
                "p95_ms": 1120.0,
            },
        ],
    }
    assert progress == [(n, 4, f"searched {n} of 4 services") for n in (1, 2, 3, 4)]
    searches = fake.to(JAEGER, "/api/v3/traces")
    assert sorted(s["query.service_name"] for s in searches) == ["frontend", "gateway", "orders", "payments"]
    for search in searches:  # every trace, failing or not
        assert search == {
            "query.service_name": search["query.service_name"],
            "query.start_time_min": "2026-12-11T12:00:00.000000Z",
            "query.start_time_max": "2026-12-11T12:30:00.000000Z",
            "query.search_depth": "20",
        }


async def test_dependency_map_without_traces(fake):
    result = await call(fake, "dependency_map", {"minutes": 60})
    assert not result.is_error
    assert text(result) == "No calls between services found in traces from the last 60m."
    assert result.structured_content == {"window_minutes": 60, "traces": 0, "edges": []}


# query_promql


async def test_query_promql_returns_the_current_value_of_each_series_largest_first(fake):
    query = "sum by (service) (rate(http_requests_total[5m]))"
    fake.prom(query, ({"service": "orders"}, 4), ({"service": "payments"}, "NaN"), ({"service": "gateway"}, 10))
    result = await call(fake, "query_promql", {"query": f"  {query}\n"})
    assert not result.is_error
    assert text(result) == '3 series:\n{service="gateway"} 10\n{service="orders"} 4\n{service="payments"} n/a'
    assert result.structured_content == {
        "query": query,
        "result_type": "vector",
        "range_minutes": 0,
        "series_total": 3,
        "series": [
            {"series": '{service="gateway"}', "value": 10.0, "min": None, "max": None, "last": None},
            {"series": '{service="orders"}', "value": 4.0, "min": None, "max": None, "last": None},
            {"series": '{service="payments"}', "value": None, "min": None, "max": None, "last": None},
        ],
    }
    assert fake.sent == [Sent(PROM, "/api/v1/query", {"query": query})]


async def test_query_promql_scalar(fake):
    fake.on(PROM, "/api/v1/query", "scalar(", (200, success({"resultType": "scalar", "result": [NOW, "3"]})))
    result = await call(fake, "query_promql", {"query": "scalar(count(up == 1))"})
    assert text(result) == "1 series:\nscalar 3"
    assert result.structured_content == {
        "query": "scalar(count(up == 1))",
        "result_type": "scalar",
        "range_minutes": 0,
        "series_total": 1,
        "series": [{"series": "scalar", "value": 3.0, "min": None, "max": None, "last": None}],
    }


async def test_query_promql_over_a_range_gives_min_max_and_last(fake):
    query = 'db_pool_connections_in_use{service="orders"}'
    pool = {"__name__": "db_pool_connections_in_use", "service": "orders"}
    fake.prom_range(
        "db_pool_connections_in_use",
        ({**pool, "instance": "orders-1:8000"}, [(ago(3600), 2), (ago(1800), 10), (NOW, 9)]),
        ({**pool, "instance": "orders-2:8000"}, [(ago(3600), 1), (NOW, 12)]),
    )
    result = await call(fake, "query_promql", {"query": query, "range_minutes": 60})
    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "2 series over the last 60m (min / max / last):",
            'db_pool_connections_in_use{instance="orders-2:8000",service="orders"} 1 / 12 / 12',
            'db_pool_connections_in_use{instance="orders-1:8000",service="orders"} 2 / 10 / 9',
        ]
    )
    assert result.structured_content["result_type"] == "matrix"
    assert result.structured_content["series"] == [
        {
            "series": 'db_pool_connections_in_use{instance="orders-2:8000",service="orders"}',
            "value": None,
            "min": 1.0,
            "max": 12.0,
            "last": 12.0,
        },
        {
            "series": 'db_pool_connections_in_use{instance="orders-1:8000",service="orders"}',
            "value": None,
            "min": 2.0,
            "max": 10.0,
            "last": 9.0,
        },
    ]
    assert fake.to(PROM, "/api/v1/query_range") == [
        {"query": query, "start": f"{ago(3600):.3f}", "end": f"{NOW:.3f}", "step": "60"}
    ]


async def test_query_promql_keeps_the_25_largest_of_more_series(fake):
    fake.prom("by (pod)", *(({"pod": f"web-{n:02d}"}, n) for n in range(1, 31)))
    result = await call(fake, "query_promql", {"query": "sum by (pod) (rate(http_requests_total[5m]))"})
    lines = text(result).splitlines()
    assert lines[0] == "30 series, showing the 25 largest:"
    assert lines[1:] == [f'{{pod="web-{n:02d}"}} {n}' for n in range(30, 5, -1)]
    data = result.structured_content
    assert (data["series_total"], len(data["series"])) == (30, 25)
    assert [row["value"] for row in data["series"]] == list(range(30, 5, -1))


async def test_query_promql_reports_a_query_prometheus_rejects(fake):
    rejection = {"status": "error", "errorType": "bad_data", "error": "1:10: parse error: unclosed left parenthesis"}
    fake.on(PROM, "/api/v1/query", "sum(rate(", (400, rejection))
    result = await call(fake, "query_promql", {"query": "sum(rate("})
    assert result.is_error
    assert text(result) == (
        "Error executing tool query_promql: Prometheus rejected the query: 1:10: parse error: unclosed left parenthesis"
    )


async def test_query_promql_needs_a_query_and_says_when_there_is_no_data(fake):
    blank = await call(fake, "query_promql", {"query": "   "})
    assert blank.is_error
    assert text(blank) == (
        "Error executing tool query_promql: Give a PromQL expression, for example: "
        "sum by (service) (rate(http_requests_total[5m]))"
    )
    assert fake.sent == []
    empty = await call(fake, "query_promql", {"query": 'up{service="shipping"}'})
    assert not empty.is_error
    assert text(empty) == 'No data for: up{service="shipping"}'
    assert empty.structured_content["series"] == []


# Backend failures


@pytest.mark.parametrize(
    ("tool", "arguments", "host", "failure", "message"),
    [
        pytest.param(
            "get_alerts", {}, PROM, refused, "Prometheus at http://prom.test is unreachable (ConnectError)", id="prom-down"
        ),
        pytest.param(
            "get_alerts", {}, PROM, too_slow, "Prometheus at http://prom.test did not answer within 10 s", id="prom-slow"
        ),
        pytest.param(
            "query_promql",
            {"query": "up"},
            PROM,
            answers(502, "<html><body>502 Bad Gateway</body></html>"),
            "Prometheus answered HTTP 502 with a body that is not JSON",
            id="prom-html",
        ),
        pytest.param(
            "search_logs",
            {},
            LOKI,
            answers(400, "parse error at line 1, col 21: syntax error: unexpected IDENTIFIER\n"),
            "Loki rejected the request (HTTP 400): parse error at line 1, col 21: syntax error: unexpected IDENTIFIER",
            id="loki-400",
        ),
        pytest.param(
            "search_logs",
            {},
            LOKI,
            answers(200, "ok"),
            "Loki answered HTTP 200 with a body that is not JSON",
            id="loki-text",
        ),
        pytest.param(
            "top_error_patterns", {}, LOKI, too_slow, "Loki at http://loki.test did not answer within 10 s", id="loki-slow"
        ),
        pytest.param(
            "find_traces",
            {"service": "orders"},
            JAEGER,
            refused,
            "Jaeger at http://jaeger.test is unreachable (ConnectError)",
            id="jaeger-down",
        ),
        pytest.param(
            "get_trace",
            {"trace_id": T1},
            JAEGER,
            answers(500, "internal error"),
            "Jaeger rejected the request (HTTP 500): internal error",
            id="jaeger-500",
        ),
        pytest.param(
            "dependency_map",
            {},
            JAEGER,
            answers(200, "<html></html>"),
            "Jaeger answered HTTP 200 with a body that is not JSON",
            id="jaeger-html",
        ),
    ],
)
async def test_backend_failures_become_readable_errors(fake, tool, arguments, host, failure, message):
    fake.broken[host] = failure
    result = await call(fake, tool, arguments)
    assert result.is_error
    assert text(result) == f"Error executing tool {tool}: {message}"


# Second review: safety net, settings, and paths the first pass left out


async def test_a_server_built_without_the_fake_transport_cannot_reach_the_live_stack(no_real_network):
    # create_server() with no arguments reads OBS_* (cleared above) and would call 127.0.0.1
    async with Client(create_server()) as client:
        result = await client.call_tool("get_alerts", {})
    assert result.is_error
    assert text(result) == "Error executing tool get_alerts"  # the SDK hides unexpected exceptions
    assert no_real_network == ["http://127.0.0.1:9090/api/v1/alerts"]


async def test_service_health_of_a_service_seen_only_in_logs(fake):
    result = await call(fake, "service_health", {"service": "loadgen"})
    assert not result.is_error
    assert text(result) == "\n".join(
        [
            "loadgen: NO TRAFFIC over the last 5m (baseline: the 30m before, in brackets)",
            "  version n/a",
            "  traffic n/a (n/a), 5xx n/a (n/a), p95 n/a (n/a), memory n/a (n/a)",
            "  5xx below 5.0% and p95 below 1.00 s in the last minute",
            "no other metric of this service moved compared with the baseline",
        ]
    )
    health = result.structured_content
    assert health["summary"] == {
        "service": "loadgen",
        "status": "no traffic",
        "up": None,
        "version": None,
        "started_at": None,
        "restarts_last_hour": None,
        "request_rate": None,
        "error_ratio": None,
        "p95_s": None,
        "baseline_request_rate": None,
        "baseline_error_ratio": None,
        "baseline_p95_s": None,
    }
    assert (health["routes"], health["signals"], health["versions_last_hour"]) == ([], [], [])
    assert (health["errors_elevated_since"], health["latency_elevated_since"]) == (None, None)


async def test_service_health_dates_latency_back_past_the_hour_and_errors_to_after_a_long_dip(fake):
    one = ({"service": "payments"},)
    fake.prom('(up{service="payments"})', (*one, 1))
    fake.prom('by (service) (rate(http_requests_total{service="payments"}[5m])', (*one, 2))
    fake.prom('by (service) (rate(http_requests_total{service="payments",status=~"5.."}[5m])', (*one, 0.2))
    fake.prom('by (service, le) (rate(http_request_duration_seconds_bucket{service="payments"}[5m])', (*one, 1.5))
    # p95 above 1 s all hour, with two short dips that do not end the stretch
    fake.prom_range(
        "sum by (le) (", ({}, every_15s(ago(3600), NOW, lambda t: 0.2 if t in (ago(1800), ago(1785)) else 1.5))
    )
    # 5xx above 5% all hour except three samples in a row at 11:50, which do end it
    fake.prom_range(
        'status=~"5.."}[1m]', ({}, every_15s(ago(3600), NOW, lambda t: 0 if ago(2400) <= t <= ago(2370) else 0.1))
    )

    result = await call(fake, "service_health", {"service": "payments"})

    assert not result.is_error
    lines = text(result).splitlines()
    assert lines[0] == "payments: DEGRADED over the last 5m (baseline: the 30m before, in brackets)"
    assert lines[3] == (
        "  5xx above 5.0% since 11:50:45Z (39m15s ago); "
        "p95 above 1.00 s since before 11:30:00Z (the whole last hour)"
    )
    health = result.structured_content
    assert (health["errors_elevated_since"], health["latency_elevated_since"]) == (ago(2355), ago(3600))
    assert health["summary"]["status"] == "degraded"
    assert health["summary"]["p95_s"] == 1.5


async def test_custom_label_names_and_ignored_services_reach_every_query(fake):
    settings = Settings(
        prometheus_url=f"http://{PROM}",
        loki_url=f"http://{LOKI}",
        jaeger_url=f"http://{JAEGER}",
        service_label="job",
        loki_service_label="app",
        ignored_services=frozenset({"loadgen"}),
    )
    fake = FakeBackends()
    fake.prom('max by (job) (up{job!=""})', ({"job": "orders"}, 1))
    fake.on(LOKI, "/loki/api/v1/label/app/values", (), (200, success(["loadgen", "orders"])))
    fake.jaeger_services = ["jaeger", "orders"]  # Jaeger is not ignored any more
    async with connect(fake, settings=settings) as client:
        unknown = await client.call_tool("search_logs", {"service": "loadgen"})
        found = await client.call_tool("search_logs", {"service": "orders", "level": "error"})
    assert text(unknown) == "Error executing tool search_logs: Unknown service 'loadgen'. Known services: jaeger, orders."
    assert not found.is_error
    logql = '{app="orders"} | detected_level=~"critical|fatal|error"'
    assert found.structured_content["query"] == logql
    assert fake.to(PROM) == [{"query": 'max by (job) (up{job!=""})'}]
    assert fake.to(LOKI, "/loki/api/v1/label/app/values") == [{"start": ns(ago(3600)), "end": ns(NOW)}]
    assert fake.to(LOKI, "/loki/api/v1/label/service_name/values") == []
    assert [p["query"] for p in fake.to(LOKI, "/loki/api/v1/query_range")] == [logql]


async def test_dependency_map_fails_readably_when_one_of_the_searches_fails(fake):
    fake.jaeger_found = {"gateway": checkout(T1, ago(120))}
    fake.jaeger_search_fails["payments"] = (500, "storage backend unavailable")
    result = await call(fake, "dependency_map")
    assert result.is_error
    assert text(result) == (
        "Error executing tool dependency_map: Jaeger rejected the request (HTTP 500): storage backend unavailable"
    )


async def test_search_logs_over_all_services_leaves_out_ignored_services(fake):
    # OBS_IGNORED_SERVICES=jaeger,loadgen: the load generator's logs are noise to an investigation
    settings = Settings(
        prometheus_url=f"http://{PROM}",
        loki_url=f"http://{LOKI}",
        jaeger_url=f"http://{JAEGER}",
        ignored_services=frozenset({"jaeger", "loadgen"}),
    )
    fake.logs(
        '{service_name=~".+",service_name!~"jaeger|loadgen"}',
        stream({"service_name": "loadgen", "detected_level": "error"}, (ago(10), "checkout returned 502")),
        stream({"service_name": "orders", "detected_level": "error"}, (ago(20), "payment failed")),
    )
    result = await call(fake, "search_logs", {"level": "error"}, settings=settings)
    assert not result.is_error
    assert [e["service"] for e in result.structured_content["entries"]] == ["orders"]
    assert "loadgen" not in text(result)
