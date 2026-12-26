"""Small helpers shared by the infra and runbooks servers."""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel

F = TypeVar("F", bound=Callable[..., Any])

_EXTRA_FRACTION = re.compile(r"(\.\d{6})\d+")


def clock(ts: float) -> str:
    """14:02:15Z"""
    return datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%SZ")


def age(seconds: float) -> str:
    """45s, 3m12s, 2h05m"""
    total = max(int(round(seconds)), 0)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def when(ts: float, now: float) -> str:
    """14:02:15Z (3m12s ago)"""
    return f"{clock(ts)} ({age(now - ts)} ago)"


def parse_time(text: str | None) -> float | None:
    """An ISO 8601 time as epoch seconds. Accepts nanoseconds and a trailing Z; returns None for
    nothing, for garbage, and for Docker's zero time (0001-01-01...)."""
    if not text or text.startswith("0001-01-01"):
        return None
    try:
        return datetime.fromisoformat(_EXTRA_FRACTION.sub(r"\1", text.strip()).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def result(text: str, data: BaseModel) -> CallToolResult:
    """Compact text for the model, and the same facts as structured content for programs."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=data.model_dump(mode="json"),
    )


def tool(server: MCPServer, **options: Any) -> Callable[[F], F]:
    """server.tool(), with the docstring as the description minus its source indentation (which
    Python 3.13 strips by itself and 3.12 keeps), so every client sees the same clean text."""

    def register(fn: F) -> F:
        server.tool(description=inspect.cleandoc(fn.__doc__ or ""), **options)(fn)
        return fn

    return register
