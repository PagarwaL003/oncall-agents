"""Metric evidence from Prometheus.

Alerts; the health of every service now versus a baseline; for one service, when its trouble
started, which versions ran, how each route behaves and which of its other metrics moved; and a
bounded PromQL escape hatch.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from . import fmt
from .backends import Backends, Matrix, Vector, parse_number
from .config import Settings

BASELINE_MINUTES = 30
LOOKBACK_S = 3600  # how far back to look for the start of a problem or a version change
STEP_S = 15
MAX_SIGNAL_METRICS = 24
MAX_SERIES = 25


def esc(value: str) -> str:
    """Escape a label value for a PromQL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


GAUGE_NOW = "[1m]"  # the "now" window of a gauge in service_health


def windows(minutes: int) -> tuple[str, str]:
    """Range selectors for now (the last `minutes`) and the baseline (the 30 minutes before)."""
    return f"[{minutes}m]", f"[{BASELINE_MINUTES}m] offset {minutes}m"


class Queries:
    """Label selectors for one service, or for every service when `service` is None."""

    def __init__(self, settings: Settings, service: str | None = None) -> None:
        self.s = settings
        self.service = service

    def sel(self, *extra: str) -> str:
        label = self.s.service_label
        first = f'{label}="{esc(self.service)}"' if self.service else f'{label}!=""'
        return "{" + ",".join((first, *extra)) + "}"

    def sel_5xx(self) -> str:
        return self.sel(f'{self.s.status_label}=~"5.."')


def _by(vector: Vector, label: str) -> dict[str, float]:
    return {metric.get(label, ""): value for metric, value in vector}


def _first(vector: Vector) -> float | None:
    return vector[0][1] if vector else None


def _ratio(errors: float | None, total: float | None) -> float | None:
    if not total:
        return None
    return (errors or 0.0) / total


# Alerts


class Alert(BaseModel):
    name: str
    state: str
    service: str | None = None
    severity: str | None = None
    active_since: float | None = None
    value: float | None = None
    summary: str | None = None
    runbook: str | None = None
    labels: dict[str, str] = {}


class AlertList(BaseModel):
    alerts: list[Alert]


_EXTRA_FRACTION = re.compile(r"(\.\d{6})\d+")


def _parse_time(raw: str | None) -> float | None:
    """Prometheus timestamps carry nanoseconds, which datetime does not accept."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(_EXTRA_FRACTION.sub(r"\1", raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def alerts(b: Backends) -> AlertList:
    out: list[Alert] = []
    for raw in await b.prom_alerts():
        labels = dict(raw.get("labels", {}))
        notes = raw.get("annotations", {})
        try:
            value = parse_number(str(raw.get("value", "NaN")))
        except ValueError:
            value = None
        out.append(
            Alert(
                name=labels.pop("alertname", "?"),
                state=raw.get("state", "?"),
                service=labels.get(b.settings.service_label),
                severity=labels.get("severity"),
                active_since=_parse_time(raw.get("activeAt")),
                value=value,
                summary=notes.get("summary") or notes.get("description"),
                runbook=notes.get("runbook") or notes.get("runbook_url"),
                labels=labels,
            )
        )
    out.sort(key=lambda a: (a.state != "firing", a.active_since or 0.0))
    return AlertList(alerts=out)


def render_alerts(report: AlertList, now: float) -> str:
    if not report.alerts:
        return "No alerts are firing or pending."
    firing = sum(a.state == "firing" for a in report.alerts)
    lines = [f"{len(report.alerts)} alerts ({firing} firing, {len(report.alerts) - firing} pending):"]
    for a in report.alerts:
        head = f"{a.state.upper()} {a.name}"
        if a.service:
            head += f" service={a.service}"
        if a.severity:
            head += f" severity={a.severity}"
        if a.active_since:
            head += f", active since {fmt.when(a.active_since, now)}"
        if a.value is not None:
            head += f", value {fmt.num(a.value)}"
        lines.append(head)
        if a.summary:
            lines.append(f"  summary: {a.summary}")
        if a.runbook:
            lines.append(f"  runbook: {a.runbook}")
    return "\n".join(lines)


# Health of every service

Status = Literal["ok", "degraded", "down", "no traffic"]


class ServiceSummary(BaseModel):
    service: str
    status: Status
    up: bool | None = None
    version: str | None = None
    started_at: float | None = None
    restarts_last_hour: int | None = None
    request_rate: float | None = None
    error_ratio: float | None = None
    p95_s: float | None = None
    baseline_request_rate: float | None = None
    baseline_error_ratio: float | None = None
    baseline_p95_s: float | None = None


class Overview(BaseModel):
    window_minutes: int
    baseline_minutes: int = BASELINE_MINUTES
    services: list[ServiceSummary]
    unscraped_services: list[str] = []


def _status(s: Settings, up: bool | None, rate: float | None, error_ratio: float | None, p95: float | None) -> Status:
    if up is False:
        return "down"
    if not rate:
        return "no traffic"
    if (error_ratio or 0.0) >= s.error_ratio_threshold or (p95 or 0.0) >= s.latency_threshold_s:
        return "degraded"
    return "ok"


async def summaries(b: Backends, minutes: int, service: str | None = None) -> list[ServiceSummary]:
    s = b.settings
    q = Queries(s, service)
    label, req, bucket = s.service_label, s.requests_metric, f"{s.duration_metric}_bucket"
    queries = [
        f"max by ({label}) (up{q.sel()})",
        f"max by ({label}, {s.version_label}) ({s.build_info_metric}{q.sel()})",
        f"max by ({label}) (process_start_time_seconds{q.sel()})",
        f"sum by ({label}) (changes(process_start_time_seconds{q.sel()}[1h]))",
    ]
    for window in windows(minutes):
        queries += [
            f"sum by ({label}) (rate({req}{q.sel()}{window}))",
            f"sum by ({label}) (rate({req}{q.sel_5xx()}{window}))",
            f"histogram_quantile(0.95, sum by ({label}, le) (rate({bucket}{q.sel()}{window})))",
        ]
    answers = await asyncio.gather(*(b.prom_vector(query) for query in queries))
    version_of: dict[str, set[str]] = {}
    for metric, _ in answers[1]:
        version_of.setdefault(metric.get(label, ""), set()).add(metric.get(s.version_label, "?"))
    up, started, restarts, rate, errors, p95, b_rate, b_errors, b_p95 = (
        _by(answer, label) for answer in (answers[0], *answers[2:])
    )
    out: list[ServiceSummary] = []
    for name in sorted(n for n in set(up) | set(rate) | set(version_of) if n and n not in s.ignored_services):
        is_up = up[name] >= 1 if name in up else None
        ratio = _ratio(errors.get(name), rate.get(name))
        out.append(
            ServiceSummary(
                service=name,
                status=_status(s, is_up, rate.get(name), ratio, p95.get(name)),
                up=is_up,
                version=", ".join(sorted(version_of[name])) if name in version_of else None,
                started_at=started.get(name),
                restarts_last_hour=int(restarts[name]) if name in restarts else None,
                request_rate=rate.get(name),
                error_ratio=ratio,
                p95_s=p95.get(name),
                baseline_request_rate=b_rate.get(name),
                baseline_error_ratio=_ratio(b_errors.get(name), b_rate.get(name)),
                baseline_p95_s=b_p95.get(name),
            )
        )
    return out


async def overview(b: Backends, minutes: int) -> Overview:
    services, known = await asyncio.gather(summaries(b, minutes), b.known_services())
    scraped = {x.service for x in services}
    return Overview(
        window_minutes=minutes,
        services=services,
        unscraped_services=[name for name in known if name not in scraped],
    )


def _uptime(x: ServiceSummary, now: float) -> str:
    if x.up is False:
        return "DOWN (scrape failing)"
    if x.started_at is None:
        return "uptime n/a"
    text = f"up {fmt.age(now - x.started_at)}"
    if x.restarts_last_hour:
        text += f" ({x.restarts_last_hour} restart{'s' if x.restarts_last_hour != 1 else ''} in the last hour)"
    return text


def render_overview(report: Overview, now: float) -> str:
    lines = [
        f"Services over the last {report.window_minutes}m, "
        f"with the baseline (the {report.baseline_minutes}m before) in brackets:"
    ]
    for x in report.services:
        lines.append(
            f"{x.service}: {x.status.upper()}, version {x.version or 'n/a'}, {_uptime(x, now)}, "
            f"traffic {fmt.rate(x.request_rate)} ({fmt.rate(x.baseline_request_rate)}), "
            f"5xx {fmt.pct(x.error_ratio)} ({fmt.pct(x.baseline_error_ratio)}), "
            f"p95 {fmt.secs(x.p95_s)} ({fmt.secs(x.baseline_p95_s)})"
        )
    if not report.services:
        lines.append("No services found in Prometheus. Check OBS_SERVICE_LABEL and OBS_REQUESTS_METRIC.")
    if report.unscraped_services:
        lines.append(f"Seen in logs or traces but not in metrics: {', '.join(report.unscraped_services)}")
    return "\n".join(lines)


# Health of one service


class RouteHealth(BaseModel):
    route: str
    request_rate: float
    error_ratio: float | None = None
    p95_s: float | None = None
    baseline_error_ratio: float | None = None
    baseline_p95_s: float | None = None
    status_rates: dict[str, float] = {}


SignalKind = Literal["counter", "histogram p95", "gauge"]


class Signal(BaseModel):
    metric: str
    kind: SignalKind
    now: float | None = None
    baseline: float | None = None
    moved: bool = False


class VersionSeen(BaseModel):
    version: str
    first_seen: float
    last_seen: float


class ServiceHealth(BaseModel):
    window_minutes: int
    baseline_minutes: int = BASELINE_MINUTES
    lookback_start: float
    summary: ServiceSummary
    errors_elevated_since: float | None = None
    latency_elevated_since: float | None = None
    versions_last_hour: list[VersionSeen] = []
    memory_bytes: float | None = None
    baseline_memory_bytes: float | None = None
    routes: list[RouteHealth] = []
    signals: list[Signal] = []


def onset(points: list[tuple[float, float]], threshold: float, tolerance: int = 2) -> float | None:
    """When the latest stretch at or above `threshold` began, or None if the value is not above
    it now. Up to `tolerance` dips in a row do not end a stretch."""
    above = [i for i, (_, value) in enumerate(points) if value >= threshold]
    if not above or above[-1] < len(points) - 1 - tolerance:
        return None
    start = above[-1]
    for i in reversed(above[:-1]):
        if start - i - 1 > tolerance:
            break
        start = i
    return points[start][0]


def versions_seen(matrix: Matrix, label: str) -> list[VersionSeen]:
    """Each stretch of time a version ran, oldest first. A gap of more than two steps ends a
    stretch, so a rollback shows as old version, new version, old version again; back-to-back
    stretches of one version (a restart without a deploy) are merged."""
    stretches: list[VersionSeen] = []
    for metric, points in matrix:
        version = metric.get(label, "?")
        for ts, _ in points:
            last = next((v for v in reversed(stretches) if v.version == version), None)
            if last is not None and ts - last.last_seen <= 2 * STEP_S:
                last.last_seen = ts
            else:
                stretches.append(VersionSeen(version=version, first_seen=ts, last_seen=ts))
    stretches.sort(key=lambda v: v.first_seen)
    merged: list[VersionSeen] = []
    for v in stretches:
        if merged and merged[-1].version == v.version:
            merged[-1].last_seen = max(merged[-1].last_seen, v.last_seen)
        else:
            merged.append(v)
    return merged


SKIP_PREFIXES = ("python_", "process_", "scrape_", "go_", "promhttp_", "prometheus_")
SKIP_NAMES = frozenset({"up", "ALERTS", "ALERTS_FOR_STATE"})
# A change smaller than this never counts as moved: 0.05/s, 50 ms, half a unit.
FLOOR: dict[str, float] = {"counter": 0.05, "histogram p95": 0.05, "gauge": 0.5}


def signal_metrics(names: list[str], s: Settings) -> list[tuple[SignalKind, str]]:
    """The metrics of a service worth comparing, with their kind. Leaves out the request
    metrics (already covered), process and runtime metrics, and prometheus_client's
    *_created twins. Counters end in _total and histograms have _bucket series."""
    skip = SKIP_NAMES | {s.requests_metric, s.build_info_metric}
    histograms = {n.removesuffix("_bucket") for n in names if n.endswith("_bucket")}
    out: list[tuple[SignalKind, str]] = []
    for name in sorted(set(names)):
        if name in skip or name.startswith(SKIP_PREFIXES) or name.endswith("_created"):
            continue
        if name.endswith("_bucket"):
            base = name.removesuffix("_bucket")
            if base != s.duration_metric:
                out.append(("histogram p95", base))
        elif name.removesuffix("_sum") in histograms or name.removesuffix("_count") in histograms:
            continue
        elif name.endswith("_total"):
            out.append(("counter", name))
        else:
            out.append(("gauge", name))
    return out[:MAX_SIGNAL_METRICS]


def signal_query(kind: SignalKind, metric: str, q: Queries, window: str) -> str:
    drop = f"instance, job, {q.s.service_label}"
    if kind == "counter":
        return f"sum without ({drop}) (rate({metric}{q.sel()}{window}))"
    if kind == "histogram p95":
        return f"histogram_quantile(0.95, sum without ({drop}) (rate({metric}_bucket{q.sel()}{window})))"
    return f"max without ({drop}) (avg_over_time({metric}{q.sel()}{window}))"


def _key(metric: dict[str, str]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((k, v) for k, v in metric.items() if k not in ("__name__", "le")))


def has_moved(kind: SignalKind, now: float | None, baseline: float | None) -> bool:
    """True when the value changed by at least half (or appeared from zero) and by more than
    the floor. A missing counter series counts as zero: prometheus_client creates a labelled
    series only when it is first used, so a new failure mode has no baseline series at all."""
    if kind != "counter" and (now is None or baseline is None):
        return False
    a, b = now or 0.0, baseline or 0.0
    diff = abs(a - b)
    return diff >= FLOOR[kind] and (b == 0 or diff / abs(b) >= 0.5)


def _score(signal: Signal) -> float:
    a, b = signal.now or 0.0, signal.baseline or 0.0
    return abs(a - b) / max(abs(b), FLOOR[signal.kind])


def compare(kind: SignalKind, metric: str, now: Vector, baseline: Vector) -> list[Signal]:
    now_by = {_key(m): v for m, v in now}
    base_by = {_key(m): v for m, v in baseline}
    out: list[Signal] = []
    for key in sorted(set(now_by) | set(base_by)):
        labels = ",".join(f'{k}="{v}"' for k, v in key)
        name = f"{metric}{{{labels}}}" if labels else metric
        n, b = now_by.get(key), base_by.get(key)
        out.append(Signal(metric=name, kind=kind, now=n, baseline=b, moved=has_moved(kind, n, b)))
    return out


def route_health(
    now_status: Vector, base_status: Vector, now_p95: Vector, base_p95: Vector, s: Settings
) -> list[RouteHealth]:
    def tally(vector: Vector) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for metric, value in vector:
            out.setdefault(metric.get(s.route_label, "?"), {})[metric.get(s.status_label, "?")] = value
        return out

    def errors(statuses: dict[str, float]) -> float:
        return sum(v for k, v in statuses.items() if k.startswith("5"))

    now_t, base_t = tally(now_status), tally(base_status)
    p95_now, p95_base = _by(now_p95, s.route_label), _by(base_p95, s.route_label)
    routes: list[RouteHealth] = []
    for route in sorted(set(now_t) | set(base_t)):
        statuses, base_statuses = now_t.get(route, {}), base_t.get(route, {})
        total, base_total = sum(statuses.values()), sum(base_statuses.values())
        if total == 0 and base_total == 0:
            continue
        routes.append(
            RouteHealth(
                route=route,
                request_rate=total,
                error_ratio=_ratio(errors(statuses), total),
                p95_s=p95_now.get(route),
                baseline_error_ratio=_ratio(errors(base_statuses), base_total),
                baseline_p95_s=p95_base.get(route),
                status_rates={k: round(v, 4) for k, v in sorted(statuses.items()) if v >= 0.005},
            )
        )
    routes.sort(key=lambda r: -r.request_rate)
    return routes


async def service_health(b: Backends, service: str, minutes: int) -> ServiceHealth:
    s = b.settings
    q = Queries(s, service)
    now_w, base_w = windows(minutes)
    req, bucket = s.requests_metric, f"{s.duration_metric}_bucket"
    by_route = f"{s.route_label}, {s.status_label}"
    now = time.time()
    start = now - LOOKBACK_S
    instant = [
        f"sum by ({by_route}) (rate({req}{q.sel()}{now_w}))",
        f"sum by ({by_route}) (rate({req}{q.sel()}{base_w}))",
        f"histogram_quantile(0.95, sum by ({s.route_label}, le) (rate({bucket}{q.sel()}{now_w})))",
        f"histogram_quantile(0.95, sum by ({s.route_label}, le) (rate({bucket}{q.sel()}{base_w})))",
        f"max(process_resident_memory_bytes{q.sel()})",
        f"max(avg_over_time(process_resident_memory_bytes{q.sel()}{base_w}))",
        f"count by (__name__) ({q.sel()})",
    ]
    ranged = [
        f"sum(rate({req}{q.sel_5xx()}[1m])) / sum(rate({req}{q.sel()}[1m]))",
        f"histogram_quantile(0.95, sum by (le) (rate({bucket}{q.sel()}[1m])))",
        f"max by ({s.version_label}) ({s.build_info_metric}{q.sel()})",
    ]
    found, vectors, matrices = await asyncio.gather(
        summaries(b, minutes, service),
        asyncio.gather(*(b.prom_vector(x) for x in instant)),
        asyncio.gather(*(b.prom_range(x, start, now, STEP_S) for x in ranged)),
    )
    metrics = signal_metrics([m.get("__name__", "") for m, _ in vectors[6]], s)
    # A gauge is a level, not a count: averaged over the whole window, a pool that filled up a
    # minute ago would look half full. Its "now" is the last minute.
    answers = await asyncio.gather(
        *(
            b.prom_vector(signal_query(kind, name, q, w))
            for kind, name in metrics
            for w in ((GAUGE_NOW if kind == "gauge" else now_w), base_w)
        )
    )
    signals: list[Signal] = []
    for i, (kind, name) in enumerate(metrics):
        signals += compare(kind, name, answers[2 * i], answers[2 * i + 1])
    signals.sort(key=lambda g: (not g.moved, -_score(g) if g.moved else 0.0, g.metric))

    error_points = matrices[0][0][1] if matrices[0] else []
    latency_points = matrices[1][0][1] if matrices[1] else []
    summary = found[0] if found else ServiceSummary(service=service, status="no traffic")
    return ServiceHealth(
        window_minutes=minutes,
        lookback_start=start,
        summary=summary,
        errors_elevated_since=onset(error_points, s.error_ratio_threshold),
        latency_elevated_since=onset(latency_points, s.latency_threshold_s),
        versions_last_hour=versions_seen(matrices[2], s.version_label),
        memory_bytes=_first(vectors[4]),
        baseline_memory_bytes=_first(vectors[5]),
        routes=route_health(vectors[0], vectors[1], vectors[2], vectors[3], s),
        signals=signals,
    )


def _since(ts: float, lookback_start: float, now: float) -> str:
    if ts <= lookback_start + STEP_S:
        return f"before {fmt.clock(lookback_start)} (the whole last hour)"
    return fmt.when(ts, now)


def _signal_name(g: Signal) -> str:
    return f"{g.metric} p95" if g.kind == "histogram p95" else g.metric


def _signal_value(g: Signal, value: float | None) -> str:
    base = g.metric.split("{", 1)[0]
    if g.kind == "counter":
        return fmt.rate(value or 0.0)
    if value is None:
        return "n/a"
    if base.endswith("_seconds"):
        return fmt.secs(value)
    if base.endswith("_bytes"):
        return fmt.mib(value)
    return fmt.num(value)


def _versions_text(h: ServiceHealth, now: float) -> str:
    """Each stretch: "until" when it began before the hour, "since" when it still runs."""
    parts = []
    for v in h.versions_last_hour:
        from_start = v.first_seen <= h.lookback_start + STEP_S
        running = now - v.last_seen <= 2 * STEP_S
        if from_start and running:
            span = "the whole hour"
        elif running:
            span = f"since {fmt.when(v.first_seen, now)}"
        elif from_start:
            span = f"until {fmt.clock(v.last_seen)}"
        else:
            span = f"{fmt.clock(v.first_seen)} to {fmt.clock(v.last_seen)}"
        parts.append(f"{v.version} ({span})")
    return ", ".join(parts)


def render_health(h: ServiceHealth, now: float, s: Settings) -> str:
    x = h.summary
    lines = [
        f"{x.service}: {x.status.upper()} over the last {h.window_minutes}m "
        f"(baseline: the {h.baseline_minutes}m before, in brackets)"
    ]
    facts = [f"version {x.version or 'n/a'}"]
    if x.up is False:
        facts.append("DOWN (scrape failing)")
    elif x.started_at is not None:
        facts.append(f"process started {fmt.when(x.started_at, now)}")
    if x.restarts_last_hour:
        facts.append(f"{x.restarts_last_hour} restart{'s' if x.restarts_last_hour != 1 else ''} in the last hour")
    lines.append("  " + ", ".join(facts))
    if len(h.versions_last_hour) > 1:
        lines.append(f"  versions in the last hour: {_versions_text(h, now)}")
    lines.append(
        f"  traffic {fmt.rate(x.request_rate)} ({fmt.rate(x.baseline_request_rate)}), "
        f"5xx {fmt.pct(x.error_ratio)} ({fmt.pct(x.baseline_error_ratio)}), "
        f"p95 {fmt.secs(x.p95_s)} ({fmt.secs(x.baseline_p95_s)}), "
        f"memory {fmt.mib(h.memory_bytes)} ({fmt.mib(h.baseline_memory_bytes)})"
    )
    onsets = []
    if h.errors_elevated_since is not None:
        onsets.append(
            f"5xx above {fmt.pct(s.error_ratio_threshold)} since {_since(h.errors_elevated_since, h.lookback_start, now)}"
        )
    if h.latency_elevated_since is not None:
        onsets.append(
            f"p95 above {fmt.secs(s.latency_threshold_s)} since {_since(h.latency_elevated_since, h.lookback_start, now)}"
        )
    lines.append(
        "  " + ("; ".join(onsets) if onsets else f"5xx below {fmt.pct(s.error_ratio_threshold)} and p95 below "
                f"{fmt.secs(s.latency_threshold_s)} in the last minute")
    )
    if h.routes:
        lines.append("routes:")
        for r in h.routes[:10]:
            codes = ", ".join(f"{code} {fmt.rate(v)}" for code, v in r.status_rates.items())
            lines.append(
                f"  {r.route}: {fmt.rate(r.request_rate)}, 5xx {fmt.pct(r.error_ratio)} "
                f"({fmt.pct(r.baseline_error_ratio)}), p95 {fmt.secs(r.p95_s)} ({fmt.secs(r.baseline_p95_s)})"
                + (f"; status codes {codes}" if codes else "")
            )
    moved = [g for g in h.signals if g.moved]
    steady = [g for g in h.signals if not g.moved]
    if moved:
        lines.append("other metrics that moved (baseline -> now; gauges now = last minute):")
        lines += [
            f"  {_signal_name(g)}: {_signal_value(g, g.baseline)} -> {_signal_value(g, g.now)}" for g in moved[:8]
        ]
    else:
        lines.append("no other metric of this service moved compared with the baseline")
    if steady:
        shown = ", ".join(f"{_signal_name(g)} {_signal_value(g, g.now)}" for g in steady[:6])
        more = f" (and {len(steady) - 6} more)" if len(steady) > 6 else ""
        lines.append(f"steady: {shown}{more}")
    return "\n".join(lines)


# PromQL escape hatch


class PromSeries(BaseModel):
    series: str
    value: float | None = None
    min: float | None = None
    max: float | None = None
    last: float | None = None


class PromResult(BaseModel):
    query: str
    result_type: str
    range_minutes: int
    series_total: int
    series: list[PromSeries]


def _summarize_points(name: str, values: list[float]) -> PromSeries:
    return PromSeries(
        series=name,
        min=min(values, default=None),
        max=max(values, default=None),
        last=values[-1] if values else None,
    )


def _size(row: PromSeries) -> float:
    value = row.value if row.value is not None else row.last
    return -abs(value) if value is not None and not math.isnan(value) else 0.0


async def promql(b: Backends, query: str, range_minutes: int) -> PromResult:
    rows: list[PromSeries] = []
    if range_minutes > 0:
        now = time.time()
        step = max(STEP_S, range_minutes * 60 / 60)
        kind = "matrix"
        for metric, points in await b.prom_range(query, now - range_minutes * 60, now, step):
            rows.append(_summarize_points(fmt.series(metric), [v for _, v in points]))
    else:
        data = await b.prom_raw(query)
        kind = data.get("resultType", "?")
        result = data.get("result", [])
        if kind == "vector":
            rows = [PromSeries(series=fmt.series(i["metric"]), value=parse_number(i["value"][1])) for i in result]
        elif kind == "matrix":
            for item in result:
                values = [v for _, raw in item["values"] if (v := parse_number(raw)) is not None]
                rows.append(_summarize_points(fmt.series(item["metric"]), values))
        elif kind == "scalar":
            rows = [PromSeries(series="scalar", value=parse_number(result[1]))]
        elif kind == "string":
            rows = [PromSeries(series=f"string: {str(result[1])[:200]}")]
    rows.sort(key=_size)
    return PromResult(
        query=query, result_type=kind, range_minutes=range_minutes, series_total=len(rows), series=rows[:MAX_SERIES]
    )


def render_promql(r: PromResult) -> str:
    if not r.series:
        return f"No data for: {r.query}"
    head = f"{r.series_total} series"
    if r.result_type == "matrix":
        head += f" over {'the last ' + str(r.range_minutes) + 'm' if r.range_minutes else 'the range'} (min / max / last)"
    if r.series_total > len(r.series):
        head += f", showing the {len(r.series)} largest"
    lines = [head + ":"]
    for row in r.series:
        if row.min is not None or row.last is not None:
            lines.append(f"{row.series} {fmt.num(row.min)} / {fmt.num(row.max)} / {fmt.num(row.last)}")
        else:
            lines.append(f"{row.series} {fmt.num(row.value)}")
    return "\n".join(lines)
