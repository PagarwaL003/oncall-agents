"""Settings, read once from environment variables.

The defaults fit a stack where services expose prometheus_client metrics (scraped with a
`service` label), send logs to Loki over OTLP and traces to Jaeger v2. Change the URLs and
names to use the server with another stack.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace

# Settings field -> environment variable.
ENV = {
    "prometheus_url": "OBS_PROMETHEUS_URL",
    "loki_url": "OBS_LOKI_URL",
    "jaeger_url": "OBS_JAEGER_URL",
    "service_label": "OBS_SERVICE_LABEL",
    "requests_metric": "OBS_REQUESTS_METRIC",
    "status_label": "OBS_STATUS_LABEL",
    "route_label": "OBS_ROUTE_LABEL",
    "duration_metric": "OBS_DURATION_METRIC",
    "build_info_metric": "OBS_BUILD_INFO_METRIC",
    "version_label": "OBS_VERSION_LABEL",
    "loki_service_label": "OBS_LOKI_SERVICE_LABEL",
    "error_ratio_threshold": "OBS_ERROR_RATIO_THRESHOLD",
    "latency_threshold_s": "OBS_LATENCY_THRESHOLD_S",
    "ignored_services": "OBS_IGNORED_SERVICES",
    "timeout_s": "OBS_HTTP_TIMEOUT_S",
}

# These go into PromQL and LogQL, so they must be plain metric or label names.
_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_NAME_FIELDS = (
    "service_label",
    "requests_metric",
    "status_label",
    "route_label",
    "duration_metric",
    "build_info_metric",
    "version_label",
    "loki_service_label",
)


@dataclass(frozen=True)
class Settings:
    prometheus_url: str = "http://127.0.0.1:9090"
    loki_url: str = "http://127.0.0.1:3100"
    jaeger_url: str = "http://127.0.0.1:16686"
    # Prometheus: the label that names a service, and the request metrics (RED).
    service_label: str = "service"
    requests_metric: str = "http_requests_total"
    status_label: str = "status"
    route_label: str = "route"
    duration_metric: str = "http_request_duration_seconds"
    build_info_metric: str = "app_build_info"
    version_label: str = "version"
    # Loki: the stream label that names a service (OTLP ingestion uses service_name).
    loki_service_label: str = "service_name"
    # When a service counts as degraded. Matching your alert rules is a good choice.
    error_ratio_threshold: float = 0.05
    latency_threshold_s: float = 1.0
    # Services to leave out of every answer (Jaeger traces itself, for example).
    ignored_services: frozenset[str] = frozenset({"jaeger"})
    timeout_s: float = 10.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        environ = os.environ if environ is None else environ
        settings = cls()
        changes: dict[str, object] = {}
        for field in fields(cls):
            raw = environ.get(ENV[field.name], "").strip()
            if not raw:
                continue
            default = getattr(settings, field.name)
            if isinstance(default, frozenset):
                changes[field.name] = frozenset(part.strip() for part in raw.split(",") if part.strip())
            elif isinstance(default, float):
                try:
                    number = float(raw)
                except ValueError:
                    number = math.nan
                if not math.isfinite(number):  # nan would make every comparison false
                    raise ValueError(f"{ENV[field.name]}={raw!r} is not a number")
                changes[field.name] = number
            elif field.name.endswith("_url"):
                changes[field.name] = raw.rstrip("/")
            else:
                changes[field.name] = raw
        settings = replace(settings, **changes)
        for name in _NAME_FIELDS:
            value = getattr(settings, name)
            if not _NAME.match(value):
                raise ValueError(f"{ENV[name]}={value!r} is not a valid metric or label name")
        return settings
