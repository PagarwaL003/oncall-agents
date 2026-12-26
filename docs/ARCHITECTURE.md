# Architecture

## The pieces

```mermaid
flowchart LR
    subgraph People
        human([On-call human])
        claude([Claude Code / Desktop])
    end

    subgraph Front["Front doors"]
        cli["oncall CLI"]
        oncallmcp["oncall MCP server<br/>start / watch / approve / report"]
    end

    subgraph Orchestrator["orchestrator/ (our own code, no framework)"]
        team["team.py<br/>triage, plan, investigate,<br/>diagnose, fix, verify, postmortem"]
        agents["agent.py<br/>the agent loop"]
        toolbox["toolbox.py<br/>allow-lists, approvals"]
        state[("incidents/&lt;id&gt;/<br/>state, trace, audit, page")]
    end

    subgraph MCP["MCP servers (phase 2)"]
        obs["observability<br/>9 read-only tools"]
        infra["infra<br/>4 read + 4 gated actions"]
        rb["runbooks<br/>runbooks, postmortems"]
    end

    subgraph Stack["The shop (Docker Compose)"]
        shop["gateway, orders, payments,<br/>inventory, Postgres, Redis"]
        mon["Prometheus, Loki, Jaeger,<br/>OTel collector, Grafana"]
    end

    llm{{"Model<br/>Ollama or Anthropic"}}

    human --> cli
    claude --> oncallmcp
    human -. approves in the client .-> claude
    cli --> team
    oncallmcp --> team
    team --> agents
    agents <--> llm
    agents --> toolbox
    team --> toolbox
    team --> state
    toolbox --> obs & infra & rb
    obs --> mon
    infra --> shop
    shop --> mon
    team -. spans over OTLP .-> mon
```

## How an incident is handled

```mermaid
sequenceDiagram
    autonumber
    participant T as Triage (code)
    participant C as Commander (model)
    participant I as 4 investigators (models, in parallel)
    participant R as Remediator (code)
    participant H as Human
    participant V as Verifier (code)

    T->>T: get_alerts, service_overview -> brief
    T->>C: brief
    C->>I: a first task for each specialist
    par metrics and traces
        I->>I: service_health, find_traces, ...
    and logs
        I->>I: top_error_patterns, search_logs, ...
    and changes
        I->>I: recent_changes, get_config, list_containers
    and runbooks
        I->>I: search_runbooks, get_postmortem, ...
    end
    I->>C: findings (JSON)
    C->>C: diagnosis: root cause, evidence, fix, confidence
    C->>R: fix (if confidence >= 0.5 and it is ours to fix)
    R->>H: exact tool call, through MCP elicitation
    H-->>R: approve / refuse
    R->>V: applied
    V->>V: poll get_alerts until clear (or give up)
    V->>C: outcome
    C->>C: summary and follow-ups for the postmortem
```

Each step is checkpointed: `oncall resume <id>` picks an interrupted incident up after the last
finished step, and reruns only the investigators that had not reported.

## Who may do what

| Agent | Kind | Tools (enforced in `toolbox.py`) |
|---|---|---|
| Triage | code | `get_alerts`, `service_overview` |
| Commander | model | none: it reads the brief and the findings |
| Metrics investigator | model | `service_health`, `find_traces`, `get_trace`, `dependency_map`, `query_promql` |
| Logs investigator | model | `top_error_patterns`, `search_logs`, `container_logs` |
| Changes investigator | model | `recent_changes`, `get_config`, `list_containers` |
| Runbook researcher | model | `search_runbooks`, `get_runbook`, `list_incidents`, `get_postmortem` |
| Solo baseline | model | every read-only tool above |
| Remediator | code | `rollback_service`, `update_config`, `restart_service`, `start_service` |
| Verifier | code | `get_alerts` |

No agent can both read and act. The investigators read logs and runbooks, which an attacker can
write into, and cannot change anything. The remediator can change things and reads nothing: it
acts only on the commander's structured diagnosis, after `fix_call` checks that the fix fits (a
known service, a rollback only of an app service, a config change only with a named setting).
Planted text in a log can at most mislead the diagnosis, and the human still sees the exact call
before anything happens.

`save_postmortem` is on nobody's list: in evals, a written postmortem would give the next run
the answer. Postmortems go to the incident's folder instead.

## Why the pieces are built this way

**Our own orchestrator.** The agent loop is about 150 lines (`agent.py`), the hand-offs about 400
(`team.py`). Interviewers ask how state, retries and hand-offs work; the answer is in code we
wrote, not in a framework's internals.

**Code where code is enough.** Triage, the remediator and the recovery check are deterministic.
Reading the alerts needs no judgement. Turning `{"action": "rollback", "service": "orders"}` into
one tool call needs none either, and a model there would only add a way to fail at the one step
that changes production.

**Guards for small models.** Every rule below exists because llama3.2:3b broke it in a live run:
- tool calls written as JSON text are accepted when they name an offered tool;
- the same call twice gets the cached answer and costs a step;
- an answer without the JSON asked for gets one reminder;
- old tool answers are shortened before the conversation outgrows the context window (Ollama
  silently drops the start of a conversation, system prompt first);
- the commander's diagnosis is normalized to known names before anything acts on it;
- below 0.5 confidence nothing changes and a human is asked to look;
- with no alert firing and nothing reported there is no incident (an agent told to find a problem
  will invent one);
- postmortems are assembled from the incident record; the model writes only the summary.

**Approvals through elicitation.** The infra server asks for approval with MCP elicitation, and
the approval is not a tool argument. The ToolBox answers with its approver: a console prompt, a
policy in evals, or, behind the `oncall` MCP server, the person in their own client.

**A tamper-evident audit log.** Every tool call, refusal and approval goes to `audit.jsonl`, each
record carrying the hash of the one before. `oncall audit <id>` checks the chain.

**Tracing without an SDK.** Spans are kept in a context variable, so the four investigators
running as asyncio tasks each get their own branch. They are written to `events.jsonl` and sent
to the stack's OpenTelemetry collector as OTLP JSON over plain HTTP, so an investigation shows up
in Jaeger beside the shop's own traces.

## Evaluation integrity

The agents find faults through symptoms. They never see `chaos/` (the faults and their answer
keys), `evals/` or `docs/`, and no MCP server reads them. The chaos switches are left out of logs,
metrics and traces. Each scenario starts only after the tools' look-back windows hold healthy
history (35 minutes for the evidence eval, 12 for the agent eval): an earlier run of the evidence
eval showed a reverted config change surfacing as the "recent change" of the next scenario.
