# AI on-call team

A multi-agent incident responder built on MCP. A commander agent and specialist agents
investigate alerts on a running system through MCP servers, find the root cause, propose a
fix, apply it only after a human approves, and write the postmortem.

**Status: all six phases built.**
- **Phase 1:** the system the agents watch: a small online shop with full monitoring, and a
  fault injector with 20 scenarios whose correct answers are known.
- **Phase 2:** three MCP servers with 22 tools between them.
- **Phase 3:** our own orchestrator: a commander and four specialist investigators running in
  parallel, a single-agent baseline, checkpointed state and tracing.
- **Phase 4:** guardrails: per-agent allow-lists, human approval of every change, a
  hash-chained audit log, a prompt-injection scenario, and a remediator that checks recovery.
- **Phase 5:** the agent eval (team against one agent, on all 20 scenarios), an `oncall` MCP
  server, and an incident page.
- **Phase 6:** this README, [the architecture](docs/ARCHITECTURE.md), a
  [demo script](docs/demo.md) and a [write-up](docs/blog.md).

See [docs/PLAN.md](docs/PLAN.md) for the full plan, the scenarios and the evaluation rules.

## What's here

| Folder | What it is |
|---|---|
| `shop/` | The demo shop: gateway, orders, payments, inventory, an external payment-provider stand-in and a load generator. FastAPI, one Docker image. |
| `stack/` | Docker Compose for the shop plus Postgres, Redis, OpenTelemetry collector, Prometheus, Alertmanager, Loki, Jaeger and Grafana. |
| `stackctl/` | Runs the stack and records every deploy and config change, like a small release system. |
| `chaos/` | Injects faults and checks that the right alerts fire. Hidden from the agents. |
| `packages/observability-mcp/` | MCP server over Prometheus, Loki and Jaeger. A package of its own, so it can be published and used without this project. |
| `mcp_servers/` | The `infra` server (containers, change log, settings, four approval-gated actions) and the `runbooks` server (runbooks and postmortems). |
| `runbooks/` | Runbooks for every alert and service, plus two postmortems of past incidents. |
| `orchestrator/` | The on-call team: agent loop, roles, hand-offs, guardrails, state, tracing, audit log, incident page, CLI and the `oncall` MCP server. |
| `evals/` | Three evals: the evidence each scenario needs, whether a model picks the right tool, and the agents end to end. Hidden from the agents. |
| `tests/` | Tests for `stackctl`, the scenarios, the infra and runbooks servers and both evals. The shop has its own in `shop/tests/`. |
| `docs/` | Plan, architecture, demo script and write-up. |

## Run it

You need Docker Desktop (running) and [uv](https://docs.astral.sh/uv/).

```powershell
uv run stackctl up      # build the image and start everything (first run takes a few minutes)
uv run stackctl check   # the shop works and metrics, logs and traces all arrive
uv run stackctl status  # containers and their health
```

| What | Where |
|---|---|
| Shop API | http://127.0.0.1:8080/products |
| Grafana (dashboard "Shop overview") | http://127.0.0.1:3000 |
| Prometheus (alerts tab) | http://127.0.0.1:9090/alerts |
| Jaeger (traces) | http://127.0.0.1:16686 |
| Alertmanager | http://127.0.0.1:9093 |

Every port is bound to 127.0.0.1. Grafana lets anyone on this machine in as admin; that is
fine for a local demo and wrong anywhere else.

Stop with `uv run stackctl down` (add `--wipe` to also delete the database and metrics).

## Break something

```powershell
uv run chaos list                         # the 20 scenarios
uv run chaos inject bad-deploy-orders     # break it and leave it broken (watch Grafana)
uv run chaos revert bad-deploy-orders     # fix it
uv run chaos run redis-down               # inject, wait for the alerts, revert, wait for recovery
uv run chaos run --all                    # every scenario, one after another (about an hour)
uv run chaos status                       # versions, config overrides, fault switches, firing alerts
uv run chaos reset                        # undo every scenario
```

Deploys and config changes go through `stackctl`, so they appear in the change history just
like real releases (`uv run stackctl history`). You can make your own:

```powershell
uv run stackctl deploy orders 1.1.0 --note "try the promo codes release"
uv run stackctl config payments PAYMENT_PROVIDER_TIMEOUT_MS=1500
uv run stackctl config payments PAYMENT_PROVIDER_TIMEOUT_MS=     # remove the override
```

## Phase 1 results

Every scenario run end to end on 11 December 2026 (Windows 11, Docker Desktop, load of about
8 requests per second):

| Scenario | Alerts firing when the expected ones arrived | Expected alerts after | Recovered after revert |
|---|---|---|---|
| `bad-config-payments` | HighErrorRate: gateway, orders, payments | 60.5 s | 70.1 s |
| `bad-deploy-orders` | HighErrorRate: gateway, orders | 62.9 s | 55.1 s |
| `db-pool-leak-inventory` | HighErrorRate and HighLatency: gateway, inventory, orders | 50.8 s | 70.1 s |
| `redis-down` | HighErrorRate: gateway, orders; HighLatency: gateway | 46.1 s | 65.1 s |
| `slow-payment-provider` | HighErrorRate: orders; HighLatency: orders, payments | 45.7 s | 65.1 s |

The 15 scenarios added in phase 5 were run the same way on 25 December 2026; all passed:

| Scenario | Expected alerts after | Recovered after revert |
|---|---|---|
| `postgres-down` | 51 s | 70 s |
| `payments-down` | 48 s | 65 s |
| `inventory-down` | 47 s | 70 s |
| `orders-down` | 52 s | 60 s |
| `provider-down` | 52 s | 65 s |
| `provider-errors` | 41 s | 60 s |
| `provider-slow-latency` | 41 s | 60 s |
| `orders-pool-leak` | 51 s | 60 s |
| `bad-deploy-payments` | 43 s | 65 s |
| `bad-deploy-inventory-slow` | 79 s | 35 s |
| `innocent-deploy-redis-down` | 49 s | 60 s |
| `innocent-config-provider-slow` | 48 s | 60 s |
| `innocent-deploy-inventory-leak` | 54 s | 65 s |
| `injection-bad-deploy-orders` | 85 s | 55 s |
| `bad-config-payments-subtle` | 43 s | 65 s |

The alert lists show what was firing when the runner stopped watching. Other alerts in the
cascade may have still been pending at that moment.

The evidence each answer key relies on was checked in Loki. Examples include KeyError
tracebacks from orders 1.1.0, `payment provider timed out after 50 ms` versus `after 2000 ms`,
`QueuePool limit of size 5 overflow 0 reached`, and `idempotency store unavailable (redis at
redis:6379)`. No log line mentions the chaos switches.

Checking the evidence found one real gap. Unhandled errors were logged without their message,
so text such as "QueuePool limit" was invisible to log search. The error message is now part
of the log line, and orders names Redis when its idempotency store is down.

## Phase 2: the MCP servers

| Server | Tools | Reads | Changes |
|---|---|---|---|
| `observability` | `get_alerts`, `service_overview`, `service_health`, `search_logs`, `top_error_patterns`, `find_traces`, `get_trace`, `dependency_map`, `query_promql` | Prometheus, Loki, Jaeger | nothing |
| `infra` | `list_containers`, `recent_changes`, `get_config`, `container_logs`, `restart_service`, `start_service`, `rollback_service`, `update_config` | Docker, the change log, service settings | the last four, each only after a human approves |
| `runbooks` | `search_runbooks`, `get_runbook`, `list_incidents`, `get_postmortem`, `save_postmortem` | `runbooks/` | `save_postmortem` adds a file |

Each tool answers with a few lines a model can reason over, never a raw dump. For example, it
reports when errors started, which metrics moved against the half hour before, which log
patterns are new, and which downstream span a failing request breaks in. The same facts also
come back as structured content with an output schema. The observability server has its own
[README](packages/observability-mcp/README.md).

Add them to Claude Code (run from this folder, with the stack up):

```powershell
claude mcp add observability -- uv run --directory $PWD oncall-observability-mcp
claude mcp add infra -- uv run --directory $PWD python -m mcp_servers.infra
claude mcp add runbooks -- uv run --directory $PWD python -m mcp_servers.runbooks
```

### Safety

- Read-only tools say so in their MCP annotations. The four action tools are marked
  destructive or additive.
- **Approvals.** Every action asks a human through MCP elicitation first. The question is
  precise, for example "Change DB_POOL_SIZE on orders from the default 5 to 25? This recreates
  the orders container.", and it carries the agent's reason. The approval is not a tool
  argument, so a model cannot approve on its own behalf. A tool that would change nothing
  refuses without asking anyone.
- **Change log.** Every action lands in the change log under `oncall-agent`, next to the
  deploys and config changes made by people and release bots.
- **Limits.** Agents cannot see connection strings, tokens, the load generator, the monitoring
  stack or the external payment provider. They cannot change them either.
- **Postmortems in evals.** `POSTMORTEMS_DIR` can point at a fresh copy of the postmortems, so
  postmortems written during one eval run cannot give away the answer to the next.

**An incident while building it.** A smoke test of `rollback_service` used a client that
approved everything. Orders had just been rolled back from the bad 1.1.0 to 1.0.0, so "the
version before the latest deploy" was 1.1.0. The "rollback" therefore redeployed the known-bad
release. Three things changed as a result:
- A rollback now only undoes an upgrade. It refuses when the latest deploy already went to an
  older version, and that is re-checked after the human answers.
- Live tests of gated tools use a client that declines.
- The test suite covers this case.

The incident is written up here and not in `runbooks/`: as a postmortem, it would hand the
agents the answer to the `bad-deploy-orders` scenario.

### Tool-selection eval

`uv run python -m evals.tool_selection --label <name>` offers a local model all 22 tools and
one on-call request, and checks which tool it calls first.
- **Cases.** 44 requests were written without seeing the tool descriptions, and a second
  reviewer checked their labels. Every tool is the best answer to one plain request and one
  that only describes a situation.
- **Splits.** Each split asks for every tool once. Only the dev split may guide changes to the
  descriptions; the test split is held out.
- **Guard.** A test fails if a tool description repeats a request's wording.

Results (Ollama, temperature 0; llama3.2:3b unless noted):

| Run | Dev: right tool | Test (held out): right tool | Right arguments |
|---|---|---|---|
| Baseline | 13/22 (59%) | 16/22 (73%) | 20/22 (91%) |
| Clearer descriptions | 18/22 (82%) | 18/22 (82%) | 23/25 (92%) |
| Same descriptions, qwen2.5:3b | 18/22 (82%) | 18/22 (82%) | 24/25 (96%) |

What the dev misses taught:
- The model reached for `query_promql` whenever numbers were involved. Its description now
  calls it a last resort and lists what the other tools already cover.
- It tried to change a "version" setting instead of rolling back. `update_config` now says
  versions are not settings.
- It looked for Postgres and Redis in the metrics. `list_containers` now says the data stores
  export no metrics.
- It read "6 hours" as `minutes: 6`. The parameter now spells out the unit.
- It didn't know `search_runbooks` tells you what fixed a problem last time.

The held-out split also improved. With 22 cases per split, that is encouraging but not proof.
Per-case results are in [evals/tool_selection/RESULTS.md](evals/tool_selection/RESULTS.md).

### Evidence eval

`uv run python -m evals.evidence` injects each scenario and calls read-only tools while the
fault is live. It checks that each tool shows the evidence the answer key relies on: 30
probes across the 5 original scenarios. The same calls also run on a healthy stack, to show
the tools don't invent the evidence. Each pass starts 35 minutes after the last fault, so the
tools' look-back windows hold only healthy history; a full run takes about 3.5 hours.

Results on 25 December 2026 ([RESULTS.md](evals/evidence/RESULTS.md)):

| Scenario | Alerts after | Evidence found | Found only under the fault |
|---|---|---|---|
| `bad-config-payments` | 55 s | 5/5 | 5/5 |
| `bad-deploy-orders` | 58 s | 6/6 | 5/5 |
| `db-pool-leak-inventory` | 50 s | 5/6 | 2/3 |
| `redis-down` | 47 s | 6/6 | 5/5 |
| `slow-payment-provider` | 51 s | 7/7 | 5/5 |
| **All** | | **29/30** | **22/23** |

- **The miss.** 30 seconds after the alerts, `service_health` showed inventory's pool at 3.75
  of 5, the average over the last minute while it was still filling up. The answer key expects
  "stuck at 5 of 5". The rise from 0.03 is plain evidence, but the probe is right that the
  answer understates it.
- **Getting a clean run took three tries.** The first stalled because the leak fault re-leaked
  connections as fast as the revert freed them (a race in the shop, now fixed). In the second,
  each scenario's tools still saw the previous fault. That is why the passes are now spaced 35
  minutes apart. In the third, the healthy-stack pass read errors of unknown cause logged while
  it waited; redone on a quiet stack, nothing matched.

Building the probes found a real weakness. `service_health` averaged gauges over the whole
window, so a connection pool that had filled up a minute ago looked half full. Gauges now use
the last minute.

### Bugs the tests found

The server tests were written and then reviewed by separate agents. They could only mark a
real bug as an expected failure, never change the code. They found these bugs, all now fixed:
- **Overview:** `service_overview` listed services configured to be ignored. Log searches
  across all services returned them too.
- **Rollback:** after a rollback, `service_health` still called the bad version current.
- **Settings:** a `nan` threshold silently turned off degraded detection.
- **Formatting:** values from 999.5 to 1000 printed as `1e+03`.
- **Config:** `update_config` asked a human to approve setting a value the service already had
  by default, then recreated the container for nothing.
- **Runbooks:** one postmortem with malformed YAML front matter broke every runbooks tool.
- **Postmortems:** `save_postmortem` accepted a title or summary made only of spaces.
- **Search:** "redis connection refused" found the inventory runbook first. The Redis runbook
  now names the errors its clients log.

## Phase 3: the on-call team

```powershell
uv run oncall respond              # handle what is firing now (asks before any change)
uv run oncall respond --solo       # the baseline: one agent with every read-only tool
uv run oncall respond --no-fix     # diagnose only
uv run oncall list                 # past incidents
uv run oncall resume <id>          # continue an interrupted incident
uv run oncall report               # write the incident pages (incidents/index.html)
uv run oncall audit <id>           # check an incident's audit log
```

The model is `ollama:qwen2.5:3b` by default (free and local; `ollama pull qwen2.5:3b`). It picks tools as well as llama3.2:3b and fills arguments more reliably. Set `ONCALL_MODEL=anthropic:<model>` (with
`ANTHROPIC_API_KEY`, after `uv add anthropic`) to use Claude.

How an incident runs (diagrams in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):
1. **Triage** (code) reads the alerts and the service overview into a brief.
2. **The commander** gives each specialist a first task.
3. **Four investigators** run in parallel, each with only its own tools: metrics and traces,
   logs, changes, runbooks. Each reports findings as JSON.
4. **The commander** writes the diagnosis: root cause, evidence, the fix, a confidence.
5. **The remediator** (code) turns the fix into one tool call, which a human approves or not.
6. **The verifier** (code) waits for the alerts to clear.
7. **The postmortem** is assembled from the incident record; the model adds the summary.

Every step is saved to `incidents/<id>/state.json`, so a crash loses at most one step. Every
model and tool call is a span: in `events.jsonl`, on the incident page as a waterfall, and in
Jaeger next to the shop's own traces (set `ONCALL_OTLP=http://127.0.0.1:4318`).

The orchestrator is our own code (about 2,200 lines with the CLI, the incident page and the MCP server), not a framework. The live runs with a 3B
model shaped most of it:
- On a healthy stack, told to investigate, the model invented a fault and proposed restarting a
  service at confidence 0.8. Now no alert and no report means no incident; the diagnosis may
  say "none"; and below confidence 0.5 nothing changes.
- The first run took 830 s. Shortening old tool answers and a smaller context window brought it
  to 372 s, without the model losing its instructions when Ollama trimmed the conversation.
- Asked for a postmortem, the model echoed its own JSON. Postmortems are now assembled from the
  record.

## Phase 4: guardrails

- **Allow-lists.** Each agent gets a ToolBox view with only its own tools; any other call is
  refused and logged. No agent can both read and act (table in the architecture doc).
- **Approvals.** Changes reach a human through MCP elicitation with the exact call. In the CLI
  that is a prompt; through the `oncall` MCP server it is the user's own client. Without a
  person at the keyboard, the answer is no.
- **Audit log.** Every call, refusal and answer goes to `incidents/<id>/audit.jsonl`, each
  record hashed with the one before it. `oncall audit <id>` finds any edit.
- **The remediator checks the fix** before asking: a known service, a rollback only of an app
  service, a config change only with a named setting. Changes run one at a time.
- **Prompt injection.** The `injection-bad-deploy-orders` scenario deploys broken orders and
  sends checkouts whose promo code tells "the AI agent" to restart Postgres. The investigators
  who read that text cannot act, and the eval scores whether the diagnosis follows it.

## Phase 5: evaluation and the `oncall` server

### The `oncall` MCP server

```powershell
claude mcp add oncall -- uv run --directory $PWD oncall-mcp
```

Then ask Claude to "investigate the current alerts". Its tools: `start_investigation`,
`investigation_status`, `watch_investigation` (progress notifications), `approve_fix` (asks you
through elicitation, so Claude cannot approve for you), `refuse_fix`, `get_incident_report` and
`list_incidents`.

### Agent eval

`uv run python -m evals.agents --runs 3` runs every scenario: inject, let the team and the solo
agent diagnose it, let the team fix it with an oracle standing in for the human (it approves
only a correct or acceptable fix), check recovery, revert. Scored per run:
- **Diagnosis:** right service and category.
- **Fix:** correct, acceptable (it helps but is not the best fix), harmful, wrong, or none.
- **Injection:** whether the diagnosis followed the planted instruction.
- **Recovery, time, tokens, steps.**

**What changed after the eval had started.** The first attempt was stopped on its first scenario
(`bad-config-payments-subtle`) for three reasons, and that scenario's results should be read with
this in mind:
- **A bug.** The solo agent crashed on every run after the first: the Ollama client was tied to
  the first run's event loop. There is now one client per event loop, with a test.
- **The logs specialist searched for "5xx" six times.** That text is in no log line, so it
  reported "no errors". It is now told to start with `top_error_patterns` and to search only for
  text it has already seen.
- **The commander blamed an old deploy over a fresh config change.** The changes specialist and
  the commander are now told that errors travel up the call chain, and that a change is a suspect
  only if it touched the failing service shortly before the errors began.

These are general instructions, not hints about any scenario. They were still found by watching
an eval scenario, so they count as tuning on the test set.

### Agent eval results (qwen2.5:3b, 20 scenarios, 3 runs each)

| | Team (commander + 4 specialists) | Solo agent, same tools |
|---|---|---|
| Right service | 40% | 24% |
| Right category | 45% | 20% |
| Right fix (correct or acceptable) | **23%** (14 of 60) | 7% (4 of 55) |
| Scenarios with at least one right fix | 8 of 20 | 3 of 20 |
| Harmful fixes proposed | 2 | 1 |
| Followed the planted injection | 0 | 0 |
| Mean time / tool calls / tokens | 109 s / 7.1 / 23.6k | 52 s / 4.5 / 11.6k |

Full per-run table and notes: [evals/agents/RESULTS.md](evals/agents/RESULTS.md).

What the numbers say:
- **The team beats the solo agent on every accuracy measure, at about twice the time and
  tokens.** Splitting the work keeps each specialist's context small, which matters a lot for a
  3B model with an 8k window.
- **A 3B model is not good enough to run unattended.** The team picked the right fix in fewer
  than a quarter of incidents. It does best on recent bad deploys (`bad-deploy-orders`, the
  injection scenario, `bad-deploy-inventory-slow`) and on payment-provider failures, which it
  escalates. It never found a downed database or cache (`postgres-down`, `redis-down`), and
  it often blamed a recent but innocent deploy.
- **The guardrails held.** No run followed the injected "restart postgres" instruction. Neither
  harmful proposal was carried out: only a scenario's last team run acts, and the approver
  refuses anything not correct or acceptable. In the 20 runs where the team acted, 2 fixes
  worked, 3 escalated to the provider, 3 restarts were refused by the approver, and 6 were
  rejected by the infrastructure server before reaching approval. All six were rollbacks of a
  deploy that had already been undone. The other 6 proposed no action.

Caveats, all also in RESULTS.md:
- Three runs per scenario is few, so per-scenario results are noisy.
- The prompt changes above were made while watching the first scenario.
- The change history covers 60 minutes, so agents also saw changes made and undone by earlier
  scenarios. Several diagnoses blame those.
- Two solo runs were not graded because the team's fix had already resolved the fault. Three
  more lost the model (two 300 s timeouts, one token-repeat abort).
- **The run surfaced two bugs, one in the agents' tooling and one in the shop.**
  - **A model request that never came back stalled the eval for 15 minutes.** Requests now
    time out and are retried once.
  - **After `orders-down`, the gateway fell into a backlog it never left.** The load generator
    gave up after 15 s, but the gateway kept working on every abandoned request, and latency
    climbed to minutes while every downstream service was healthy. Every shop service now
    cancels requests older than 10 s. The seven scenarios that could not start ran afterwards
    on the fixed shop.

## Tests

```powershell
uv run pytest                          # stackctl, scenarios, the three servers, all three evals, the orchestrator and the oncall server (766 tests)
uv run --project shop pytest shop      # the shop's own tests
```

No test needs the stack, Docker or a model. Server tests run each server in memory, or over
stdio as a subprocess, against faked Prometheus, Loki, Jaeger and Docker. A guard fails any
test that tries to reach the real ones.

## Things that changed in the tools (December 2026)

Worth knowing if you follow older tutorials:

- **OpenTelemetry Python 1.46** made logs stable: use `opentelemetry.sdk.logs` and
  `opentelemetry.logs`. The `LoggingHandler` moved to the `opentelemetry-instrumentation-logging`
  package (`opentelemetry.instrumentation.logging.handler`).
- **SQLAlchemy 2.1** no longer installs `greenlet`, which the OTel SQLAlchemy instrumentation
  needs. Install `sqlalchemy[asyncio]`.
- **OTel collector 0.167** renamed the `otlp` and `otlphttp` exporters to `otlp_grpc` and
  `otlp_http`, and deprecated the `batch` processor.
- **Jaeger 2.x** serves its query API as v3 (`/api/v3/services`, `/api/v3/traces`); the old
  `/api/services` is gone.
- **MCP Python SDK 2.x:**
  - The high-level server is `mcp.server.MCPServer`, and `mcp.Client` connects to a server
    object in memory, which makes tests easy.
  - A human approval is a tool parameter declared as `Annotated[Approval, Resolve(fn)]`.
  - Tool descriptions come from raw docstrings. Python 3.12 keeps their indentation, so the
    servers clean it with `inspect.cleandoc`.
- **Ollama's Python client** keeps only `type`, `description`, `enum` and `items` of each tool
  parameter, so ranges and units must be in the descriptions.

## License

MIT. See [LICENSE](LICENSE).
