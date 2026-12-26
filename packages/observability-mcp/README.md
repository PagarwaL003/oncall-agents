# oncall-observability-mcp

An MCP server that gives AI agents incident evidence from **Prometheus**, **Loki** and **Jaeger**.

The tools never return raw dumps. Each one does the first step of an investigation and answers
with a few lines a model can reason over. The same facts also come back as structured content,
described by the tool's output schema. For example:
- when a service's errors started;
- which of its metrics moved compared with the half hour before;
- which log patterns are new;
- in which downstream span a failing request's error starts.

All tools are read-only.

| Tool | What it answers |
|---|---|
| `get_alerts` | Which alerts are firing or pending, since when, and their runbook names |
| `service_overview` | Every service: status, version, uptime, traffic, 5xx share and p95 latency, now vs. the 30 minutes before |
| `service_health` | One service: when errors or latency started rising, versions in the last hour, per-route errors and latency, and every other metric of the service that moved |
| `search_logs` | Log lines by service, text and minimum level, with exception type and trace id |
| `top_error_patterns` | Error and warning logs grouped into patterns, with counts and first and last seen times |
| `find_traces` | Failing or slow traces through a service, and where their errors start and their time goes |
| `get_trace` | One trace as an indented span tree |
| `dependency_map` | Who calls whom, including databases and external services without telemetry |
| `query_promql` | Any PromQL query, bounded to 25 series |

## Run it

```powershell
uvx oncall-observability-mcp                                    # stdio
uvx oncall-observability-mcp --transport streamable-http --port 8765
```

Add it to Claude Code:

```powershell
claude mcp add observability -- uvx oncall-observability-mcp
```

## Configure it

Everything is set with environment variables. The defaults fit services that expose
`prometheus_client` metrics scraped with a `service` label, send logs to Loki over OTLP and send
traces to Jaeger v2.

| Variable | Default |
|---|---|
| `OBS_PROMETHEUS_URL` | `http://127.0.0.1:9090` |
| `OBS_LOKI_URL` | `http://127.0.0.1:3100` |
| `OBS_JAEGER_URL` | `http://127.0.0.1:16686` |
| `OBS_SERVICE_LABEL` | `service` (Prometheus label that names a service) |
| `OBS_REQUESTS_METRIC` | `http_requests_total` (counter with status and route labels) |
| `OBS_STATUS_LABEL` / `OBS_ROUTE_LABEL` | `status` / `route` |
| `OBS_DURATION_METRIC` | `http_request_duration_seconds` (histogram) |
| `OBS_BUILD_INFO_METRIC` / `OBS_VERSION_LABEL` | `app_build_info` / `version` |
| `OBS_LOKI_SERVICE_LABEL` | `service_name` |
| `OBS_ERROR_RATIO_THRESHOLD` | `0.05` (a service is degraded above 5% 5xx) |
| `OBS_LATENCY_THRESHOLD_S` | `1.0` (or above 1 s p95) |
| `OBS_IGNORED_SERVICES` | `jaeger` (comma-separated) |
| `OBS_HTTP_TIMEOUT_S` | `10` |

The server needs Jaeger's API v3 (Jaeger 2.x) and Loki 3.x. It talks MCP through the official
Python SDK 2.x, so it works with clients on protocol 2026-07-28 and with older clients.
