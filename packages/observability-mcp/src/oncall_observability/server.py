"""The MCP server: nine read-only tools that turn Prometheus, Loki and Jaeger data into evidence.

Each tool answers with compact text written for a model to read, and with the same facts as
structured content (described by the tool's output schema) for programs.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import logging
import re
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from . import __version__, fmt, logs, metrics, traces
from .backends import Backends
from .config import Settings

INSTRUCTIONS = (
    "Read-only evidence for investigating incidents, from Prometheus (metrics and alerts), Loki (logs) "
    "and Jaeger (traces). A good order: get_alerts, then service_overview, then service_health for a "
    "suspicious service, then top_error_patterns and find_traces to see where failures start, and "
    "get_trace for one example. All times are UTC."
)

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
TRACE_ID = re.compile(r"^[0-9a-fA-F]{16,32}$")
DEPENDENCY_TRACES_PER_SERVICE = 20

Service = Annotated[
    str,
    Field(
        description="Service name as service_overview lists it, for example 'orders'. Databases and caches "
        "that export no metrics of their own are not services here."
    ),
]
AnyService = Annotated[str, Field(description="Service name, or empty for all services.")]
RecentMinutes = Annotated[int, Field(ge=1, le=60, description="Minutes to look back, 1 to 60.")]
Minutes = Annotated[int, Field(ge=1, le=180, description="Minutes to look back, 1 to 180.")]


def create_server(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> MCPServer:
    """Build the server. Tests pass an httpx transport that fakes the backends."""
    settings = settings or Settings.from_env()
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per backend request is noise

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[Backends]:
        async with httpx.AsyncClient(timeout=settings.timeout_s, transport=transport) as client:
            yield Backends(settings, client)

    mcp = MCPServer("oncall-observability", version=__version__, instructions=INSTRUCTIONS, lifespan=lifespan)

    def tool(**options):
        """mcp.tool(), with the docstring as the description minus its source indentation
        (Python 3.13 strips it by itself, 3.12 keeps it), so every client sees the same text."""

        def register(fn):
            mcp.tool(description=inspect.cleandoc(fn.__doc__ or ""), **options)(fn)
            return fn

        return register

    def backends(ctx: Context) -> Backends:
        return ctx.request_context.lifespan_context

    async def checked(b: Backends, service: str) -> str:
        """The service name, stripped, after making sure some backend knows it."""
        name = service.strip()
        if name:
            known = await b.known_services()
            if name not in known:
                raise ToolError(f"Unknown service '{name}'. Known services: {', '.join(known) or 'none found'}.")
        return name

    @tool(title="Firing alerts", annotations=READ_ONLY)
    async def get_alerts(ctx: Context) -> Annotated[CallToolResult, metrics.AlertList]:
        """List the alerts that are firing or pending: the service each is about, how long it has
        been active, its summary and the name of its runbook. Start here when an incident begins."""
        report = await metrics.alerts(backends(ctx))
        return fmt.result(metrics.render_alerts(report, time.time()), report)

    @tool(title="Health of every service", annotations=READ_ONLY)
    async def service_overview(ctx: Context, minutes: RecentMinutes = 5) -> Annotated[CallToolResult, metrics.Overview]:
        """One line per service: status (ok, degraded, down), version, uptime and restarts, request
        rate, share of 5xx responses and p95 latency over the last `minutes`, each next to the 30
        minutes before. Use it to see which services are unhealthy and what they run, and as the
        first step when users report a problem and it is not yet clear which service is at fault."""
        report = await metrics.overview(backends(ctx), minutes)
        return fmt.result(metrics.render_overview(report, time.time()), report)

    @tool(title="Health of one service", annotations=READ_ONLY)
    async def service_health(
        ctx: Context, service: Service, minutes: RecentMinutes = 5
    ) -> Annotated[CallToolResult, metrics.ServiceHealth]:
        """Everything the metrics say about one service: when its errors or latency started rising,
        the versions it ran in the last hour, restarts, memory, errors and latency per route, and
        every other metric of the service that moved compared with the 30 minutes before (for
        example a connection pool filling up or calls to a dependency timing out)."""
        b = backends(ctx)
        name = await checked(b, service)
        if not name:
            raise ToolError("Give a service name; service_overview lists them.")
        report = await metrics.service_health(b, name, minutes)
        return fmt.result(metrics.render_health(report, time.time(), b.settings), report)

    @tool(title="Search logs", annotations=READ_ONLY)
    async def search_logs(
        ctx: Context,
        service: AnyService = "",
        contains: Annotated[str, Field(description="Text the line must contain (case-insensitive), such as an id or part of an error message; empty for any.")] = "",
        level: Annotated[
            Literal["", "error", "warn", "info"], Field(description="Minimum level; empty for every level.")
        ] = "",
        minutes: Minutes = 15,
        limit: Annotated[int, Field(ge=1, le=100, description="Most lines to return, 1 to 100.")] = 20,
    ) -> Annotated[CallToolResult, logs.LogSearch]:
        """Search log lines, newest first, by service, text and minimum level. Each line shows its
        time, service, level, message, exception type and trace id."""
        b = backends(ctx)
        name = await checked(b, service)
        report = await logs.search(b, name, contains, level, minutes, limit)
        return fmt.result(logs.render_search(report, name, contains, level), report)

    @tool(title="Error log patterns", annotations=READ_ONLY)
    async def top_error_patterns(
        ctx: Context,
        service: AnyService = "",
        minutes: Minutes = 15,
        limit: Annotated[int, Field(ge=1, le=20, description="Most patterns to return, 1 to 20.")] = 8,
    ) -> Annotated[CallToolResult, logs.ErrorPatterns]:
        """The most frequent errors and warnings: groups recent error and warning logs into patterns
        (ids and numbers replaced) and counts them, with when each pattern was first and last seen, its exception types and an example
        line. Use it to learn what is failing, and since when, without reading every line."""
        b = backends(ctx)
        name = await checked(b, service)
        report = await logs.error_patterns(b, name, minutes, limit)
        return fmt.result(logs.render_patterns(report, time.time()), report)

    @tool(title="Find traces", annotations=READ_ONLY)
    async def find_traces(
        ctx: Context,
        service: Service,
        minutes: Minutes = 15,
        errors_only: Annotated[bool, Field(description="Only traces with a failing span.")] = True,
        min_duration_ms: Annotated[
            int, Field(ge=0, le=600_000, description="Only traces at least this slow, in ms; 0 for any.")
        ] = 0,
        limit: Annotated[int, Field(ge=1, le=20, description="Most traces to return, 1 to 20.")] = 10,
    ) -> Annotated[CallToolResult, traces.TraceSearch]:
        """Find recent traces through a service (only failing ones by default, or only those slower
        than min_duration_ms) and summarize them: where each error starts (the deepest failing
        span, often in another service) and where the time goes. Use it to follow a failure or a
        slowdown across services to its source, and to see what slow requests spend their time on."""
        b = backends(ctx)
        name = await checked(b, service)
        if not name:
            raise ToolError("Give a service name; service_overview lists them.")
        now = time.time()
        result = await b.jaeger_find(name, now - minutes * 60, now, limit, errors_only, min_duration_ms)
        report = traces.analyze(name, minutes, errors_only, min_duration_ms, traces.parse(result), limit)
        return fmt.result(traces.render_search(report), report)

    @tool(title="Show one trace", annotations=READ_ONLY)
    async def get_trace(
        ctx: Context,
        trace_id: Annotated[str, Field(description="Trace id: 32 hex characters, from find_traces or the logs.")],
    ) -> Annotated[CallToolResult, traces.TraceView]:
        """Show one trace as an indented tree of spans, each with its service, operation, duration,
        HTTP status and error. Get trace ids from find_traces, search_logs or top_error_patterns."""
        trace_id = trace_id.strip().lower()
        if not TRACE_ID.match(trace_id):
            raise ToolError("A trace id is 32 hex characters, for example 4bf92f3577b34da6a3ce929d0e0e4736.")
        found = traces.parse(await backends(ctx).jaeger_trace(trace_id))
        spans = found.get(trace_id) or next(iter(found.values()), None)
        if not spans:
            raise ToolError(
                f"Jaeger has no trace {trace_id}. Traces are sampled and kept for a limited time; "
                "find current ones with find_traces."
            )
        report = traces.view(trace_id, spans)
        return fmt.result(traces.render_view(report), report)

    @tool(title="Who calls whom", annotations=READ_ONLY)
    async def dependency_map(ctx: Context, minutes: Minutes = 30) -> Annotated[CallToolResult, traces.DependencyMap]:
        """Who calls whom, from recent traces: calls, errors and p95 latency for each pair of caller
        and callee, including databases, caches and external services that send no telemetry of
        their own."""
        b = backends(ctx)
        now = time.time()
        services = await b.jaeger_services()
        searches = [
            b.jaeger_find(name, now - minutes * 60, now, DEPENDENCY_TRACES_PER_SERVICE) for name in services
        ]
        results = []
        for done, search in enumerate(asyncio.as_completed(searches), 1):
            results.append(await search)
            await ctx.report_progress(done, total=len(searches), message=f"searched {done} of {len(searches)} services")
        merged = traces.merge(results)
        report = traces.DependencyMap(window_minutes=minutes, traces=len(merged), edges=traces.edges(merged))
        return fmt.result(traces.render_map(report), report)

    @tool(title="Run PromQL", annotations=READ_ONLY)
    async def query_promql(
        ctx: Context,
        query: Annotated[str, Field(description="A PromQL expression.")],
        range_minutes: Annotated[
            int, Field(ge=0, le=360, description="0 for the current value; otherwise min, max and last over this many minutes.")
        ] = 0,
    ) -> Annotated[CallToolResult, metrics.PromResult]:
        """Run a PromQL query. With range_minutes 0 it returns the current value of each series;
        otherwise the min, max and last value over that many minutes. Returns at most 25 series.
        A last resort: the other tools already answer error rates, latency, error counts, slow
        requests and service health. Use it only for a metric they do not cover."""
        if not query.strip():
            raise ToolError("Give a PromQL expression, for example: sum by (service) (rate(http_requests_total[5m]))")
        report = await metrics.promql(backends(ctx), query.strip(), range_minutes)
        return fmt.result(metrics.render_promql(report), report)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="oncall-observability-mcp",
        description="MCP server with incident evidence from Prometheus, Loki and Jaeger.",
    )
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765, help="port for streamable-http (default 8765)")
    args = parser.parse_args(argv)
    # Logs go to stderr: on stdio, stdout carries the protocol.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = create_server()
    if args.transport == "stdio":
        server.run()
    else:
        server.run(transport="streamable-http", port=args.port)


if __name__ == "__main__":
    main()
