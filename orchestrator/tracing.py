"""Tracing for investigations: every agent run, model call and tool call becomes a span.

Spans go to the incident's events.jsonl as they end, and, when an OTLP endpoint is set, to the
stack's OpenTelemetry collector, so an investigation shows up in Jaeger next to the shop's own
traces (service "oncall-agents"). The OTLP export is plain JSON over HTTP: no SDK needed.

The current span lives in a context variable, so agents running in parallel (asyncio tasks) each
get their own branch of the trace.
"""

from __future__ import annotations

import contextvars
import json
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

_current: contextvars.ContextVar[Span | None] = contextvars.ContextVar("oncall_span", default=None)


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start_ns: int
    attributes: dict[str, Any] = field(default_factory=dict)
    end_ns: int | None = None
    error: str | None = None

    def set(self, **attributes: Any) -> None:
        self.attributes.update({k: v for k, v in attributes.items() if v is not None})

    @property
    def seconds(self) -> float:
        return round(((self.end_ns or time.time_ns()) - self.start_ns) / 1e9, 3)

    def record(self) -> dict[str, Any]:
        return {
            "type": "span",
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_id": self.parent_id,
            "start": self.start_ns / 1e9,
            "seconds": self.seconds,
            "attributes": self.attributes,
            "error": self.error,
        }


def _otlp_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value[:4000]}
    return {"stringValue": json.dumps(value, default=str)[:4000]}


class Tracer:
    def __init__(self, events_path: Path | None = None, *, otlp_endpoint: str | None = None, trace_id: str | None = None):
        self.events_path = events_path
        self.otlp_endpoint = otlp_endpoint.rstrip("/") if otlp_endpoint else None
        self.trace_id = trace_id or secrets.token_hex(16)
        self.finished: list[Span] = []
        self._lock = threading.Lock()

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        parent = _current.get()
        span = Span(
            name=name,
            trace_id=self.trace_id,
            span_id=secrets.token_hex(8),
            parent_id=parent.span_id if parent else None,
            start_ns=time.time_ns(),
        )
        span.set(**attributes)
        token = _current.set(span)
        try:
            yield span
        except BaseException as exc:
            span.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            _current.reset(token)
            span.end_ns = time.time_ns()
            self._write(span.record())
            with self._lock:
                self.finished.append(span)

    def event(self, kind: str, **data: Any) -> None:
        """A point-in-time record (an approval, a checkpoint) in events.jsonl."""
        parent = _current.get()
        self._write({"type": kind, "time": time.time(), "span_id": parent.span_id if parent else None, **data})

    def _write(self, record: dict[str, Any]) -> None:
        if self.events_path is None:
            return
        line = json.dumps(record, default=str)
        with self._lock:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def otlp_payload(self) -> dict[str, Any]:
        spans = []
        for s in self.finished:
            item: dict[str, Any] = {
                "traceId": s.trace_id,
                "spanId": s.span_id,
                "name": s.name,
                "kind": 1,
                "startTimeUnixNano": str(s.start_ns),
                "endTimeUnixNano": str(s.end_ns or s.start_ns),
                "attributes": [{"key": k, "value": _otlp_value(v)} for k, v in s.attributes.items()],
                "status": {"code": 2, "message": s.error} if s.error else {"code": 1},
            }
            if s.parent_id:
                item["parentSpanId"] = s.parent_id
            spans.append(item)
        return {
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "oncall-agents"}}]},
                    "scopeSpans": [{"scope": {"name": "orchestrator"}, "spans": spans}],
                }
            ]
        }

    def export(self) -> str | None:
        """Send the finished spans to the collector. Returns an error message, or None."""
        if not self.otlp_endpoint or not self.finished:
            return None
        try:
            r = httpx.post(f"{self.otlp_endpoint}/v1/traces", json=self.otlp_payload(), timeout=5)
            r.raise_for_status()
        except httpx.HTTPError as exc:
            return f"trace export failed: {exc}"
        return None
