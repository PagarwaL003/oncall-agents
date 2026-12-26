"""Trace evidence from Jaeger's API v3, which answers in OTLP JSON.

For each trace: where the error starts (the deepest failing span) and where the time goes (the
span with the most time of its own, not spent in its children). Across traces: who calls whom.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel

from . import fmt

KINDS = {1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}
CLIENT = 3
MAX_TREE_LINES = 60


@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_id: str
    service: str
    name: str
    kind: int
    start_ns: int
    end_ns: int
    attrs: dict[str, Any]
    events: list[tuple[str, dict[str, Any]]]
    error: bool
    status_message: str

    @property
    def ms(self) -> float:
        return (self.end_ns - self.start_ns) / 1e6


def _value(v: dict[str, Any]) -> Any:
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "arrayValue" in v:
        return [_value(x) for x in v["arrayValue"].get("values", [])]
    return None


def _attrs(items: list[dict[str, Any]] | None) -> dict[str, Any]:
    return {a["key"]: _value(a.get("value", {})) for a in items or []}


def parse(result: dict[str, Any]) -> dict[str, list[Span]]:
    """Spans grouped by trace id. ASGI receive/send spans are left out: they are noise."""
    traces: dict[str, list[Span]] = defaultdict(list)
    for resource_spans in result.get("resourceSpans", []):
        resource = _attrs(resource_spans.get("resource", {}).get("attributes"))
        service = str(resource.get("service.name", "unknown"))
        for scope_spans in resource_spans.get("scopeSpans", []):
            for sp in scope_spans.get("spans", []):
                attrs = _attrs(sp.get("attributes"))
                if "asgi.event.type" in attrs:
                    continue
                status = sp.get("status") or {}
                traces[sp["traceId"]].append(
                    Span(
                        trace_id=sp["traceId"],
                        span_id=sp["spanId"],
                        parent_id=sp.get("parentSpanId", ""),
                        service=service,
                        name=sp.get("name", ""),
                        kind=int(sp.get("kind", 0)),
                        start_ns=int(sp["startTimeUnixNano"]),
                        end_ns=int(sp["endTimeUnixNano"]),
                        attrs=attrs,
                        events=[(e.get("name", ""), _attrs(e.get("attributes"))) for e in sp.get("events", [])],
                        error=status.get("code") in (2, "STATUS_CODE_ERROR"),
                        status_message=str(status.get("message", "")),
                    )
                )
    return dict(traces)


def http_status(span: Span) -> int | None:
    value = span.attrs.get("http.status_code", span.attrs.get("http.response.status_code"))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def label(span: Span) -> str:
    """What a span did: 'POST http://provider:8000/v1/authorize', 'postgresql UPDATE products ...'."""
    a = span.attrs
    if a.get("db.system"):
        statement = " ".join(str(a.get("db.statement") or a.get("db.query.text") or span.name).split())
        return f"{a['db.system']} {statement[:80]}"
    url = a.get("http.url") or a.get("url.full")
    if span.kind == CLIENT and url:
        method = a.get("http.method") or a.get("http.request.method") or span.name.split(" ")[0]
        parts = urlsplit(str(url))
        return f"{method} {parts.scheme}://{parts.netloc}{parts.path}"
    return span.name


def peer(span: Span) -> str:
    """Who a client span called, when that peer sends no spans of its own."""
    a = span.attrs
    host = a.get("net.peer.name") or a.get("server.address")
    if a.get("db.system"):
        return f"{a['db.system']} at {host}" if host else str(a["db.system"])
    url = a.get("http.url") or a.get("url.full")
    if url:
        return urlsplit(str(url)).netloc or str(url)
    return str(host or span.name)


def error_detail(span: Span) -> str:
    """The exception recorded on a span, or its status message; empty when there is neither."""
    for name, attrs in span.events:
        if name == "exception":
            kind = str(attrs.get("exception.type", "exception"))
            message = str(attrs.get("exception.message", "")).partition("\n")[0][:200]
            return f"{kind}: {message}" if message else kind
    return span.status_message.partition("\n")[0][:200]


def error_kind(span: Span) -> str:
    """A short, stable description of a failure, for grouping."""
    for name, attrs in span.events:
        if name == "exception" and attrs.get("exception.type"):
            return str(attrs["exception.type"])
    if span.status_message:
        return span.status_message.partition("\n")[0][:60]
    status = http_status(span)
    return f"HTTP {status}" if status else "error"


class Tree:
    def __init__(self, spans: list[Span]) -> None:
        self.spans = sorted(spans, key=lambda s: s.start_ns)
        self.by_id = {s.span_id: s for s in self.spans}
        self.children: dict[str, list[Span]] = defaultdict(list)
        self.roots: list[Span] = []
        for s in self.spans:
            if s.parent_id and s.parent_id in self.by_id:
                self.children[s.parent_id].append(s)
            else:
                self.roots.append(s)

    def depth(self, span: Span) -> int:
        depth, seen = 0, set()
        while span.parent_id in self.by_id and span.span_id not in seen:
            seen.add(span.span_id)
            span = self.by_id[span.parent_id]
            depth += 1
        return depth

    def self_ms(self, span: Span) -> float:
        """Time in the span itself, not covered by any of its children."""
        covered, cur_start, cur_end = 0, None, None
        for child in sorted(self.children[span.span_id], key=lambda c: c.start_ns):
            a, b = max(child.start_ns, span.start_ns), min(child.end_ns, span.end_ns)
            if b <= a:
                continue
            if cur_end is None or a > cur_end:
                if cur_end is not None:
                    covered += cur_end - cur_start
                cur_start, cur_end = a, b
            else:
                cur_end = max(cur_end, b)
        if cur_end is not None:
            covered += cur_end - cur_start
        return max(span.end_ns - span.start_ns - covered, 0) / 1e6

    def error_origin(self) -> Span | None:
        """The deepest failing span that has no failing child: where the error started."""
        candidates = [s for s in self.spans if s.error and not any(c.error for c in self.children[s.span_id])]
        return max(candidates, key=lambda s: (self.depth(s), -s.start_ns), default=None)

    def time_sink(self) -> Span | None:
        return max(self.spans, key=self.self_ms, default=None)


def describe(span: Span) -> str:
    parts = [f"{span.service}: {label(span)} [{KINDS.get(span.kind, span.kind)}] {fmt.millis(span.ms)}"]
    status = http_status(span)
    if status:
        parts.append(f"HTTP {status}")
    if span.error:
        detail = error_detail(span)
        parts.append(f"ERROR {detail}" if detail else "ERROR")
    return " ".join(parts)


class TraceSummary(BaseModel):
    trace_id: str
    start: float
    duration_ms: float
    root: str
    root_http_status: int | None = None
    services: list[str]
    span_count: int
    error_origin: str | None = None
    time_sink: str | None = None
    time_sink_ms: float | None = None


def summarize(trace_id: str, spans: list[Span]) -> TraceSummary:
    tree = Tree(spans)
    root = tree.roots[0] if tree.roots else tree.spans[0]
    start_ns = min(s.start_ns for s in spans)
    end_ns = max(s.end_ns for s in spans)
    origin = tree.error_origin()
    sink = tree.time_sink()
    return TraceSummary(
        trace_id=trace_id,
        start=start_ns / 1e9,
        duration_ms=(end_ns - start_ns) / 1e6,
        root=f"{root.service}: {label(root)}",
        root_http_status=http_status(root),
        services=sorted({s.service for s in spans}),
        span_count=len(spans),
        error_origin=f"{origin.service}: {label(origin)} -> {error_detail(origin) or error_kind(origin)}"
        if origin
        else None,
        time_sink=f"{sink.service}: {label(sink)}" if sink else None,
        time_sink_ms=tree.self_ms(sink) if sink else None,
    )


class Finding(BaseModel):
    where: str
    traces: int
    example: str | None = None
    avg_ms: float | None = None


class TraceSearch(BaseModel):
    service: str
    window_minutes: int
    errors_only: bool
    min_duration_ms: int
    traces: list[TraceSummary]
    error_origins: list[Finding]
    time_sinks: list[Finding]


def analyze(
    service: str, minutes: int, errors_only: bool, min_duration_ms: int, traces: dict[str, list[Span]], limit: int
) -> TraceSearch:
    """Summaries of the newest `limit` traces, plus where their errors start and their time goes."""
    summaries = sorted((summarize(tid, spans) for tid, spans in traces.items() if spans), key=lambda t: -t.start)
    summaries = summaries[:limit]
    origins: dict[str, list[str]] = defaultdict(list)
    sinks: dict[str, list[float]] = defaultdict(list)
    for tid in (t.trace_id for t in summaries):
        tree = Tree(traces[tid])
        origin = tree.error_origin()
        if origin:
            origins[f"{origin.service}: {label(origin)} -> {error_kind(origin)}"].append(error_detail(origin))
        sink = tree.time_sink()
        if sink:
            sinks[f"{sink.service}: {label(sink)}"].append(tree.self_ms(sink))
    return TraceSearch(
        service=service,
        window_minutes=minutes,
        errors_only=errors_only,
        min_duration_ms=min_duration_ms,
        traces=summaries,
        error_origins=sorted(
            (Finding(where=k, traces=len(v), example=v[0] or None) for k, v in origins.items()), key=lambda f: -f.traces
        ),
        time_sinks=sorted(
            (Finding(where=k, traces=len(v), avg_ms=sum(v) / len(v)) for k, v in sinks.items()), key=lambda f: -f.traces
        ),
    )


def render_search(r: TraceSearch) -> str:
    what = "traces with errors" if r.errors_only else "traces"
    if r.min_duration_ms:
        what += f" slower than {r.min_duration_ms} ms"
    if not r.traces:
        return f"No {what} through {r.service} in the last {r.window_minutes}m."
    lines = [f"{len(r.traces)} {what} through {r.service} in the last {r.window_minutes}m (newest first):"]
    if r.error_origins:
        lines.append("where errors start (deepest failing span):")
        for f in r.error_origins[:5]:
            example = f' e.g. "{f.example}"' if f.example and f.example not in f.where else ""
            lines.append(f"  {f.traces}x {f.where}{example}")
    if r.time_sinks:
        lines.append("where the time goes (span with the most time of its own):")
        lines += [f"  {f.traces}x {f.where} (avg {fmt.millis(f.avg_ms or 0)})" for f in r.time_sinks[:5]]
    lines.append("traces:")
    for t in r.traces:
        status = f" HTTP {t.root_http_status}" if t.root_http_status else ""
        origin = f", error starts in {t.error_origin}" if t.error_origin else ""
        lines.append(
            f"  {fmt.clock(t.start)} {fmt.millis(t.duration_ms)} {t.root}{status}, {t.span_count} spans"
            f"{origin} (trace {t.trace_id})"
        )
    return "\n".join(lines)


class TraceView(BaseModel):
    trace_id: str
    duration_ms: float
    services: list[str]
    span_count: int
    error_origin: str | None = None
    tree: list[str]


def view(trace_id: str, spans: list[Span]) -> TraceView:
    tree = Tree(spans)
    lines: list[str] = []

    def walk(span: Span, depth: int) -> None:
        if len(lines) >= MAX_TREE_LINES:
            return
        lines.append("  " * depth + describe(span))
        for child in tree.children[span.span_id]:
            walk(child, depth + 1)

    for root in tree.roots:
        walk(root, 0)
    if len(spans) > len(lines):
        lines.append(f"... {len(spans) - len(lines)} more spans not shown")
    summary = summarize(trace_id, spans)
    return TraceView(
        trace_id=trace_id,
        duration_ms=summary.duration_ms,
        services=summary.services,
        span_count=len(spans),
        error_origin=summary.error_origin,
        tree=lines,
    )


def render_view(v: TraceView) -> str:
    head = f"Trace {v.trace_id}: {fmt.millis(v.duration_ms)}, {v.span_count} spans, services {', '.join(v.services)}"
    if v.error_origin:
        head += f"\nerror starts in {v.error_origin}"
    return "\n".join([head, *v.tree])


class Edge(BaseModel):
    caller: str
    callee: str
    callee_sends_telemetry: bool
    calls: int
    errors: int
    p95_ms: float


class DependencyMap(BaseModel):
    window_minutes: int
    traces: int
    edges: list[Edge]


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(round(0.95 * len(ordered))) - 1))]


def edges(traces: dict[str, list[Span]]) -> list[Edge]:
    calls: dict[tuple[str, str, bool], list[Span]] = defaultdict(list)
    for spans in traces.values():
        tree = Tree(spans)
        for span in tree.spans:
            if span.kind != CLIENT:
                continue
            remote = [c for c in tree.children[span.span_id] if c.service != span.service]
            key = (span.service, remote[0].service, True) if remote else (span.service, peer(span), False)
            calls[key].append(span)
    out = [
        Edge(
            caller=caller,
            callee=callee,
            callee_sends_telemetry=instrumented,
            calls=len(spans),
            errors=sum(s.error for s in spans),
            p95_ms=_p95([s.ms for s in spans]),
        )
        for (caller, callee, instrumented), spans in calls.items()
    ]
    out.sort(key=lambda e: (e.caller, e.callee))
    return out


def render_map(m: DependencyMap) -> str:
    if not m.edges:
        return f"No calls between services found in traces from the last {m.window_minutes}m."
    lines = [
        f"Calls seen in {m.traces} sampled traces from the last {m.window_minutes}m "
        "(sampling often keeps failing and slow traces first, so error counts run high):"
    ]
    for e in m.edges:
        callee = e.callee if e.callee_sends_telemetry else f"{e.callee} (sends no telemetry)"
        lines.append(f"  {e.caller} -> {callee}: {e.calls} calls, {e.errors} errors, p95 {fmt.millis(e.p95_ms)}")
    return "\n".join(lines)


def merge(results: list[dict[str, Any]]) -> dict[str, list[Span]]:
    """Merge several searches; the same trace found twice is kept once."""
    merged: dict[str, list[Span]] = {}
    for result in results:
        for trace_id, spans in parse(result).items():
            merged.setdefault(trace_id, spans)
    return merged
