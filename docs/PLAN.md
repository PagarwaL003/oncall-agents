# Project plan: AI on-call team

A multi-agent incident responder built on MCP. A commander agent and specialist agents
investigate alerts on a running system through MCP servers we build, find the root cause,
propose a fix, apply it only after a human approves, and write the postmortem.

## The system being watched

A small online shop running in Docker Compose:

| Service | Role | Depends on |
|---|---|---|
| gateway | Public API (`/products`, `/checkout`) | inventory, orders, Redis (cache) |
| orders | Checkout: reserve stock, charge, store the order | inventory, payments, Postgres, Redis (idempotency keys) |
| payments | Charges orders through the payment provider | payment provider |
| inventory | Product catalogue and stock reservations | Postgres |
| provider | Stand-in for an **external** bank API. Sends no telemetry, like a real third party. | none |
| loadgen | Steady fake customer traffic | gateway |

Monitoring: OpenTelemetry collector, Prometheus + Alertmanager (metrics and alerts),
Loki (logs), Jaeger (traces), Grafana (dashboards).

## Phases

| Phase | Weeks | Deliverable | Needs a model? |
|---|---|---|---|
| 1. Target system | 1–2 | Shop, monitoring stack, `stackctl`, `chaos` with 5 scenarios and their correct answers | No |
| 2. MCP servers | 3–4 | `observability`, `infra`, `runbooks` servers with tests and tool evals; publish `observability` | No |
| 3. Orchestrator | 5–6 | Single-agent baseline, then commander + parallel investigators; saved state; tracing | Yes (Ollama is fine) |
| 4. Safety and fixes | 7 | Per-agent tool allow-lists, approvals, audit log, prompt-injection scenario, remediator + recovery check | Yes |
| 5. Evaluation and front door | 8–9 | 20 scenarios × 3 runs, comparisons, `oncall` MCP server, incident web page | Yes (cloud for final runs) |
| 6. Presentation | 10 | README, architecture diagram, demo video, blog post | No |

**Status (2026-12-26): all six phases built.** Differences from the plan:
- **Phase 2:** `observability` is ready to publish but not on PyPI. Publishing needs the owner's
  account, a license choice and approval.
- **Phase 5:** the final runs used a free local model (qwen2.5:3b on Ollama), not a cloud
  model. Results are in `evals/agents/RESULTS.md`.
- **Phase 6:** the demo has a shot list (`docs/demo.md`). The video itself still has to be
  recorded.

## Phase 1 scenarios

| id | What breaks | Correct root cause | Correct fix |
|---|---|---|---|
| `bad-deploy-orders` | orders 1.1.0 crashes on unknown promo codes | orders, bad deploy | Roll orders back to 1.0.0 |
| `bad-config-payments` | Provider timeout set to 50 ms | payments, bad config | Restore the timeout to 2000 ms |
| `slow-payment-provider` | The external provider takes 3 s or more | external provider, dependency latency | Escalate to the provider (nothing to fix inside our system) |
| `db-pool-leak-inventory` | inventory leaks database connections | inventory, resource exhaustion | Restart inventory |
| `redis-down` | Redis stops | Redis, dependency down | Start Redis |

`bad-config-payments` and `slow-payment-provider` look alike from the outside: payment
timeouts and failed checkouts. Only the evidence tells them apart, such as a config change
versus none, and timeouts after 50 ms versus 2 s. That pair checks that agents reason
instead of pattern-matching.

## Evaluation integrity rules

The agents must find faults through symptoms, the way a real on-call engineer would.

1. Agents never see `chaos/`, its scenario files or its run records, nor `evals/` or `docs/`. The
   MCP servers never read them. Incidents from building the project (such as the accidental
   roll-forward in the README) are never written up as postmortems in `runbooks/`, because they
   would give away a scenario's answer.
2. The chaos switches (`/__chaos` on each service) are left out of logs, metrics and traces.
3. Deploys and config changes made by scenarios go through `stackctl` like any other change, so
   they show up in the change history the way a real release would. Infrastructure failures
   (Redis stopping) are not recorded as changes, because a real crash isn't one.
4. The external provider has no telemetry. Agents only see it from the payments side.
5. Every scenario file holds the correct answer (`ground_truth`) used for scoring.

## Key decisions

| Decision | Why |
|---|---|
| Python 3.12 + uv | MCP Python SDK 2.x, one language across the project |
| Metrics through `prometheus_client`, traces and logs through OpenTelemetry | Predictable metric names for alerts and tools; OTel gives trace IDs in logs |
| One Docker image for all shop services | Fast builds; the service is picked by the start command |
| Versions are image tags (`oncall-shop:1.0.0`, `:1.1.0`) | A deploy changes the image tag, which an agent can see |
| Per-service config in `stack/state/<service>.env` | Config changes are real container restarts with a recorded diff |
| Own orchestrator (phase 3), not a framework | Interviewers ask how state, retries and handoffs work; we should own that code |
| MCP spec 2026-07-28, Python SDK 2.3 (`MCPServer`) | Current versions; see `mcp-guide/FACTS.md` |
| Long-running investigations = start tool + status tool + progress updates | The current MCP spec has no background-task primitive |
