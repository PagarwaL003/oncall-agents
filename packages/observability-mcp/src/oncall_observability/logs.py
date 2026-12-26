"""Log evidence from Loki: search, and error patterns with counts and first-seen times."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter

from pydantic import BaseModel

from . import fmt
from .backends import Backends, LogLine

SAMPLE_LINES = 1000  # how many recent lines top_error_patterns groups
MESSAGE_CHARS = 300

# Minimum level -> the detected_level values Loki assigns that count.
LEVELS: dict[str, tuple[str, ...]] = {
    "error": ("critical", "fatal", "error"),
    "warn": ("critical", "fatal", "error", "warn"),
    "info": ("critical", "fatal", "error", "warn", "info"),
}

# Applied in order. They turn "timed out after 50 ms (order 5f3a...)" into
# "timed out after <n> ms (order <id>)", so lines that differ only in values group together.
_NORMALIZERS = [
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<id>"),
    (re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{12,}\b"), "<id>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"'[^'\n]{1,80}'"), "'<s>'"),
    (re.compile(r'"[^"\n]{1,80}"'), '"<s>"'),
    # Any number not glued to a word, except an HTTP status code standing on its own.
    (re.compile(r"(?<![\w.])(?![1-5]\d\d(?:\s|$))\d+(?:\.\d+)?"), "<n>"),
]
_PLACEHOLDERS = re.compile(r"<id>|<ip>|<n>|'<s>'|\"<s>\"")


def first_line(text: str) -> str:
    head, _, rest = text.partition("\n")
    return head[:MESSAGE_CHARS] + (" ..." if rest or len(head) > MESSAGE_CHARS else "")


def normalize(message: str) -> str:
    """The pattern of a log message: its first line with ids, addresses, quoted values and
    numbers replaced by placeholders."""
    text = message.partition("\n")[0][:200]
    for pattern, placeholder in _NORMALIZERS:
        text = pattern.sub(placeholder, text)
    return text


def literal_fragment(template: str) -> str | None:
    """The longest stretch of a pattern without placeholders, used to find its first
    occurrence with a plain substring filter. None when every stretch is too short."""
    best = max((part.strip() for part in _PLACEHOLDERS.split(template)), key=len, default="")
    return best if len(best) >= 8 else None


def logql_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def selector(label: str, service: str, ignored: frozenset[str] = frozenset()) -> str:
    """One service's streams, or every service's but the ignored ones."""
    if service:
        return f"{{{label}={logql_string(service)}}}"
    if not ignored:
        return f'{{{label}=~".+"}}'
    names = "|".join(re.escape(name) for name in sorted(ignored))
    return f"{{{label}=~\".+\",{label}!~{logql_string(names)}}}"


def level_filter(level: str) -> str:
    if not level:
        return ""
    return f' | detected_level=~"{"|".join(LEVELS[level])}"'


def text_filter(text: str) -> str:
    """Case-insensitive substring match, written as an RE2 regular expression."""
    if not text:
        return ""
    escaped = re.sub(r"([.+*?()|\[\]{}^$\\])", r"\\\1", text)
    return f" |~ {logql_string('(?i)' + escaped)}"


class LogEntry(BaseModel):
    ts: float
    service: str
    level: str
    message: str
    exception_type: str | None = None
    trace_id: str | None = None


class LogSearch(BaseModel):
    query: str
    window_minutes: int
    total_matches: int | None
    entries: list[LogEntry]


def _entry(line: LogLine, service_label: str) -> LogEntry:
    labels = line.labels
    return LogEntry(
        ts=line.ts,
        service=labels.get(service_label, "?"),
        level=labels.get("detected_level") or labels.get("severity_text", "?").lower(),
        message=first_line(line.line),
        exception_type=labels.get("exception_type") or None,
        trace_id=labels.get("trace_id") or None,
    )


async def search(b: Backends, service: str, contains: str, level: str, minutes: int, limit: int) -> LogSearch:
    label, ignored = b.settings.loki_service_label, b.settings.ignored_services
    query = selector(label, service, ignored) + level_filter(level) + text_filter(contains)
    now = time.time()
    lines, totals = await asyncio.gather(
        b.loki_lines(query, now - minutes * 60, now, limit),
        b.loki_vector(f"sum(count_over_time({query} [{minutes}m]))", now),
    )
    return LogSearch(
        query=query,
        window_minutes=minutes,
        total_matches=int(totals[0][1]) if totals else 0,
        entries=[_entry(line, label) for line in lines if service or line.labels.get(label) not in ignored],
    )


def _entry_text(e: LogEntry) -> str:
    text = f"{fmt.clock(e.ts)} {e.service} {e.level.upper()} {e.message}"
    if e.exception_type and e.exception_type not in e.message:
        text += f" [{e.exception_type}]"
    if e.trace_id:
        text += f" (trace {e.trace_id})"
    return text


def render_search(r: LogSearch, service: str, contains: str, level: str) -> str:
    what = [service or "all services"]
    if level:
        what.append(f"level {level} or worse")
    if contains:
        what.append(f'containing "{contains}"')
    head = f"Logs from {', '.join(what)}, last {r.window_minutes}m: "
    if not r.entries:
        return head + "no matching lines."
    head += f"{len(r.entries)} of {r.total_matches} matching lines, newest first:"
    return "\n".join([head, *(_entry_text(e) for e in r.entries)])


class ErrorPattern(BaseModel):
    service: str
    level: str
    pattern: str
    count: int
    exception_types: list[str] = []
    first_seen: float  # in the sample
    last_seen: float
    first_seen_in_lookback: float | None = None  # from a separate search over the lookback window
    example: str
    example_trace_id: str | None = None


class ErrorPatterns(BaseModel):
    window_minutes: int
    lookback_minutes: int
    totals: dict[str, dict[str, int]]  # service -> level -> lines in the window
    sampled_lines: int
    patterns: list[ErrorPattern]


def group(lines: list[LogLine], service_label: str) -> list[ErrorPattern]:
    """Group log lines by (service, pattern), most frequent first. The example is the newest line."""
    groups: dict[tuple[str, str], dict] = {}
    for line in lines:
        labels = line.labels
        service = labels.get(service_label, "?")
        key = (service, normalize(line.line))
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"count": 0, "levels": Counter(), "types": Counter(), "first": line.ts, "last": 0.0}
        g["count"] += 1
        g["levels"][labels.get("detected_level") or labels.get("severity_text", "?").lower()] += 1
        if labels.get("exception_type"):
            g["types"][labels["exception_type"]] += 1
        g["first"] = min(g["first"], line.ts)
        if line.ts >= g["last"]:
            g["last"] = line.ts
            g["example"] = first_line(line.line)
            g["trace"] = labels.get("trace_id") or None
    patterns = [
        ErrorPattern(
            service=service,
            level=g["levels"].most_common(1)[0][0],
            pattern=template,
            count=g["count"],
            exception_types=[name for name, _ in g["types"].most_common(3)],
            first_seen=g["first"],
            last_seen=g["last"],
            example=g["example"],
            example_trace_id=g["trace"],
        )
        for (service, template), g in groups.items()
    ]
    patterns.sort(key=lambda p: (-p.count, p.service, p.pattern))
    return patterns


async def _first_seen(b: Backends, p: ErrorPattern, start: float, end: float) -> float | None:
    fragment = literal_fragment(p.pattern)
    if fragment is None:
        return None
    query = (
        selector(b.settings.loki_service_label, p.service) + level_filter("warn") + f" |= {logql_string(fragment)}"
    )
    found = await b.loki_lines(query, start, end, 1, direction="forward")
    return found[0].ts if found else None


async def error_patterns(b: Backends, service: str, minutes: int, limit: int) -> ErrorPatterns:
    label, ignored = b.settings.loki_service_label, b.settings.ignored_services
    query = selector(label, service, ignored) + level_filter("warn")
    now = time.time()
    lookback = min(max(60, 4 * minutes), 360)
    lines, totals = await asyncio.gather(
        b.loki_lines(query, now - minutes * 60, now, SAMPLE_LINES),
        b.loki_vector(f"sum by ({label}, detected_level) (count_over_time({query} [{minutes}m]))", now),
    )
    if not service:
        lines = [line for line in lines if line.labels.get(label) not in ignored]
        totals = [(metric, value) for metric, value in totals if metric.get(label) not in ignored]
    patterns = group(lines, label)[:limit]
    firsts = await asyncio.gather(*(_first_seen(b, p, now - lookback * 60, now) for p in patterns))
    for p, first in zip(patterns, firsts, strict=True):
        p.first_seen_in_lookback = first
    table: dict[str, dict[str, int]] = {}
    for metric, value in totals:
        table.setdefault(metric.get(label, "?"), {})[metric.get("detected_level", "?")] = int(value)
    return ErrorPatterns(
        window_minutes=minutes, lookback_minutes=lookback, totals=table, sampled_lines=len(lines), patterns=patterns
    )


def render_patterns(r: ErrorPatterns, now: float) -> str:
    if not r.patterns:
        return f"No error or warning logs in the last {r.window_minutes}m."
    totals = "; ".join(
        f"{service} " + " / ".join(f"{n} {level}" for level, n in sorted(levels.items()))
        for service, levels in sorted(r.totals.items())
    )
    all_lines = sum(n for levels in r.totals.values() for n in levels.values())
    sample = "all" if r.sampled_lines >= all_lines else f"the newest {r.sampled_lines} of"
    lines = [
        f"Error and warning logs in the last {r.window_minutes}m: {totals}.",
        f"Patterns in {sample} {all_lines} lines (ids and numbers replaced), most frequent first:",
    ]
    lookback_start = now - r.lookback_minutes * 60
    for i, p in enumerate(r.patterns, 1):
        if p.first_seen_in_lookback is None:
            first = f"first seen {fmt.when(p.first_seen, now)}"
        elif p.first_seen_in_lookback <= lookback_start + 60:
            first = f"already present {r.lookback_minutes}m ago"
        else:
            first = f"first seen {fmt.when(p.first_seen_in_lookback, now)}"
        types = f" [{', '.join(p.exception_types)}]" if p.exception_types else ""
        lines.append(
            f"{i}. {p.service} {p.level.upper()} x{p.count}{types}, {first}, last seen {fmt.when(p.last_seen, now)}"
        )
        lines.append(f"   pattern: {p.pattern}")
        example = f"   example: {p.example}"
        if p.example_trace_id:
            example += f" (trace {p.example_trace_id})"
        lines.append(example)
    return "\n".join(lines)
