"""Telemetry shared by every shop service.

Traces and logs go to the OpenTelemetry collector (OTLP over HTTP; the endpoint comes from
OTEL_EXPORTER_OTLP_ENDPOINT). Metrics are served on /metrics for Prometheus to scrape.
Requests to /metrics, /healthz and /__chaos are left out of all three, so test machinery
never shows up in what the agents can see.
"""

import asyncio
import json
import logging
import sys
import time
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, Info, generate_latest
from starlette.routing import Match

from . import settings

QUIET_PATHS = ("/metrics", "/healthz", "/__chaos")

REQUESTS = Counter("http_requests_total", "HTTP requests handled", ["method", "route", "status"])
LATENCY = Histogram(
    "http_request_duration_seconds",
    "Time to handle an HTTP request",
    ["method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 5, 10),
)
IN_FLIGHT = Gauge("http_requests_in_flight", "HTTP requests being handled right now")
BUILD = Info("app_build", "Version of the running service")

log = logging.getLogger("shop.http")


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the trace ID when the log happens inside a request."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": settings.SERVICE_NAME,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            entry["trace_id"] = format(span_context.trace_id, "032x")
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def _setup_otel() -> logging.Handler:
    """Send traces and logs to the collector. Returns the handler that forwards Python logs."""
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.logs import set_logger_provider
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create(
        {
            "service.name": settings.SERVICE_NAME,
            "service.version": settings.APP_VERSION,
            "deployment.environment.name": "demo",
        }
    )
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)

    HTTPXClientInstrumentor().instrument()
    RedisInstrumentor().instrument()
    return LoggingHandler(level=logging.INFO, logger_provider=logger_provider)


def setup_logging(otel_handler: logging.Handler | None = None) -> None:
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(JsonFormatter())
    root.addHandler(stdout)
    if otel_handler is not None:
        root.addHandler(otel_handler)
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # The exporter's own errors must not loop back into the exporter.
    otel_logger = logging.getLogger("opentelemetry")
    otel_logger.propagate = False
    if not otel_logger.handlers:
        otel_logger.addHandler(logging.StreamHandler(sys.stderr))


def _route_of(app: FastAPI, request: Request) -> str:
    """The route template (/products/{sku}), so metrics don't get one series per product."""
    route = request.scope.get("route")
    if route is not None and hasattr(route, "path"):
        return route.path
    for candidate in app.router.routes:
        match, _ = candidate.matches(request.scope)
        if match == Match.FULL:
            return getattr(candidate, "path", "unknown")
    return "unmatched"


class Deadline:
    """Cancel a request still running after REQUEST_DEADLINE_S and answer 504.

    Plain ASGI on purpose: a timeout around call_next in an @app.middleware only stops
    waiting, while the endpoint keeps running in its own task.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(QUIET_PATHS):
            await self.app(scope, receive, send)
            return
        started = False

        async def send_and_note(message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            async with asyncio.timeout(settings.REQUEST_DEADLINE_S):
                await self.app(scope, receive, send_and_note)
        except TimeoutError:
            log.error("gave up on %s %s after %.0fs", scope["method"], scope["path"], settings.REQUEST_DEADLINE_S)
            if not started:
                await JSONResponse({"error": "request took too long"}, status_code=504)(scope, receive, send)


def instrument(app: FastAPI) -> None:
    """Add telemetry, /healthz and /metrics to a service. Call once, right after creating the app."""
    otel_handler = _setup_otel() if settings.TELEMETRY else None
    setup_logging(otel_handler)
    # Prometheus adds the `service` label per scrape target, so only the version goes here.
    BUILD.info({"version": settings.APP_VERSION})

    @app.middleware("http")
    async def observe(request: Request, call_next):
        path = request.url.path
        if path.startswith(QUIET_PATHS):
            return await call_next(request)
        start = time.perf_counter()
        IN_FLIGHT.inc()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        except asyncio.CancelledError:
            status = 504  # cancelled by the deadline below, which sends the 504 itself
            raise
        except Exception as exc:
            span = trace.get_current_span()
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            # The message goes in the log line itself so a text search finds it; the full
            # stack trace travels with the record as structured metadata.
            log.exception("unhandled %s on %s %s: %.300s", type(exc).__name__, request.method, path, exc)
            return JSONResponse({"error": "internal server error"}, status_code=500)
        finally:
            IN_FLIGHT.dec()
            elapsed = time.perf_counter() - start
            route = _route_of(app, request)
            REQUESTS.labels(request.method, route, str(status)).inc()
            LATENCY.labels(request.method, route).observe(elapsed)
            level = logging.WARNING if status >= 500 else logging.INFO
            log.log(level, "%s %s %d %.0fms", request.method, path, status, elapsed * 1000)

    # Added last, so it wraps everything above and cancelling it stops the endpoint too.
    app.add_middleware(Deadline)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": settings.SERVICE_NAME, "version": settings.APP_VERSION}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    if settings.TELEMETRY:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls="/healthz,/metrics,/__chaos")
