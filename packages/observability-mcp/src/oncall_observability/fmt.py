"""One compact style for times, durations and numbers, shared by every tool's text."""

from __future__ import annotations

from datetime import UTC, datetime

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel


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


def secs(value: float | None) -> str:
    """A duration given in seconds: 120 ms, 2.05 s."""
    if value is None:
        return "n/a"
    return f"{value * 1000:.0f} ms" if value < 1 else f"{value:.2f} s"


def millis(value: float) -> str:
    """A duration given in milliseconds: 0.4 ms, 2001 ms."""
    return f"{value:.1f} ms" if value < 10 else f"{value:.0f} ms"


def pct(ratio: float | None) -> str:
    return "n/a" if ratio is None else f"{ratio * 100:.1f}%"


def rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}/s"


def num(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value == int(value) or abs(value) >= 999.5:  # .3g would round 999.5 up to 1e+03
        return f"{value:.0f}"
    return f"{value:.3g}"


def mib(value: float | None) -> str:
    return "n/a" if value is None else f"{value / 2**20:.0f} MiB"


def series(metric: dict[str, str], drop: tuple[str, ...] = ()) -> str:
    """name{a="1",b="2"}, leaving out the dropped labels."""
    name = metric.get("__name__", "")
    rest = ",".join(f'{k}="{v}"' for k, v in sorted(metric.items()) if k != "__name__" and k not in drop)
    if not rest:
        return name or "{}"
    return f"{name}{{{rest}}}"


def result(text: str, data: BaseModel) -> CallToolResult:
    """Compact text for the model, and the same facts as structured content for programs."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=data.model_dump(mode="json"),
    )
