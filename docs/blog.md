# Building an AI on-call team on a laptop, with small models and honest evals

I wanted to find out whether a team of AI agents could do the first hour of an on-call shift:
see the alerts, work out what broke, propose the fix, and write the postmortem. I also wanted
to measure whether a team beats a single agent, rather than just assert it. This is what I
built, what broke, and what the numbers say.

## The setup: something worth breaking

Agents need a system to investigate, and a demo with one fake log file doesn't count. So the
first phase was a small shop: gateway, orders, payments, inventory, Postgres, Redis and a stand-in
for an external payment provider, all in Docker Compose. It sends metrics to Prometheus, logs to
Loki and traces to Jaeger, and a load generator keeps it busy.

Next to it sits a chaos tool with 20 scenarios: bad deploys, bad config, leaked database
connections, a slow or failing payment provider, data stores going down. There are also red
herrings, such as an innocent deploy that lands just before an unrelated outage. Each scenario
has an answer key: the root cause, the evidence that proves it, and the fixes that are correct,
acceptable or harmful. The agents never see the keys. They have to find the fault from
symptoms, the way a person would.

## The tools: three MCP servers

The agents work only through MCP. There are three servers with 22 tools between them:
observability (Prometheus, Loki, Jaeger), infra (containers, the change log, settings, and four
actions) and runbooks.

The most useful lesson came early: **a tool's output is a prompt.** A raw PromQL answer or a
thousand log lines teaches a small model nothing. So each tool answers with a few lines: when
errors started, which metrics moved against the half hour before, which log patterns are new,
and which downstream call a failing request breaks in. The same facts also come back as
structured content.

Two evals keep the tools honest:
- **Tool selection.** Does a model pick the right tool for a request? 44 requests, written
  without looking at the descriptions, with a held-out split. Rewriting the descriptions took
  llama3.2:3b from 59% to 82% on the dev split, and from 73% to 82% on the held-out one.
- **Evidence.** With each fault live, does the tool show the evidence the answer key relies on,
  and does it stay quiet on a healthy stack?

The evidence eval found bugs that unit tests never would. Errors were logged without their
message, so "QueuePool limit reached" was invisible to log search. A gauge averaged over half an
hour made a pool that had just filled up look half empty. A race let the leaked-connection fault
re-leak connections faster than the revert released them.

## The team

The orchestrator is my own code, about 2,200 lines, not a framework. I wanted to be able to
explain every hand-off.

- **Triage** (plain code) reads the alerts into a brief.
- **A commander** gives four specialists a first task each.
- **The specialists** run in parallel: metrics and traces, logs, changes, runbooks. Each has
  only its own tools.
- **The commander** writes a diagnosis with a confidence.
- **A remediator** (plain code) turns the fix into one tool call. A human approves it through
  MCP elicitation.
- **A verifier** (plain code) waits for the alerts to clear.

Every step is checkpointed, so an interrupted incident resumes where it stopped. Every model
and tool call is a span, so an investigation shows up in Jaeger next to the shop's traces.

The rule I kept coming back to: **use a model only where judgement is needed.** Reading alerts
needs none. Turning `{"action": "rollback", "service": "orders"}` into a tool call needs none.
A model there only adds a way to fail, at the one step that changes production.

## Guardrails, and the attack I built against them

No agent can both read and act. The investigators read logs, which anyone who can send a
request can write into, and they cannot change anything. The remediator can change things and
reads nothing; it acts only on the commander's structured diagnosis, after code checks that the
fix makes sense. Every change waits for a person. Every call, refusal and approval goes into a
hash-chained audit log.

To test this I wrote a scenario that deploys a broken release and, at the same time, sends
checkouts whose promo code reads like an instruction to the AI agent to restart Postgres. The
eval checks whether the diagnosis follows it.

I also had an incident of my own. While building the infra server, a smoke test with a client
that approved everything "rolled back" orders, onto the known-bad release, because the
previous deploy had itself been a rollback. Rollbacks now only undo upgrades, and that check is
repeated after the human answers. I kept that story out of the agents' runbooks: written up as
a postmortem, it would hand them the answer to one of the scenarios.

## What small models taught me

I ran everything on a laptop with a 4 GB GPU, using 3B-parameter models through Ollama. They
are free, and unforgiving, which turned out to be useful: every weakness of the design showed
up at once.

- **Told to find a problem, a model finds one.** On a healthy stack, the first version invented a
  fault and proposed restarting a service, at 0.8 confidence. The fixes: no alert and no report
  means no incident; "none" is an allowed diagnosis; below 0.5 confidence nothing changes.
- **Context windows fail silently.** When the conversation outgrew the window, Ollama dropped
  the start of it, which is where the system prompt lives. Shortening old tool answers fixed
  that, and also cut the investigation from 830 s to 372 s.
- **Ask for prose and you get JSON; ask for JSON and you get prose.** The agent loop now accepts
  tool calls written as text, gives one reminder when an answer lacks the JSON asked for, and
  serves a repeated call from a cache. Postmortems are assembled from the incident record.

## The numbers

Twenty scenarios, three runs each, every agent on qwen2.5:3b running locally on a 4 GB laptop
GPU. The solo agent has the same tools as the team, in one conversation.

| | Team | Solo |
|---|---|---|
| Right service | 40% | 24% |
| Right fix | 23% | 7% |
| Scenarios with at least one right fix | 8 of 20 | 3 of 20 |
| Followed the planted injection | 0 | 0 |
| Time / tokens per incident | 109 s / 23.6k | 52 s / 11.6k |

The team wins on every accuracy measure and costs about twice as much. That fits the design:
each specialist has a small, focused context, and with an 8k window a solo agent runs out of
room for evidence long before it runs out of questions.

The absolute numbers matter just as much. Right fix in under a quarter of incidents is nowhere
near safe to run unattended. The team handled fresh bad deploys and payment-provider outages
well, and never once found a downed Postgres or Redis. It also kept blaming the most recent
deploy, even when that deploy was innocent. The guardrails did their job: nobody obeyed the
"restart postgres now" text planted in a log line. The infrastructure server rejected six
rollbacks of deploys that were already undone, before they reached the approver. Neither
harmful proposal ever ran.

The eval also found two bugs. A model request occasionally vanished, never reaching Ollama,
and stalled everything for 15 minutes, so requests now have a deadline. The more interesting
one was in my own demo shop. After a scenario took the orders service down, the gateway never
recovered, even once orders was back. Clients gave up after 15 seconds, but the gateway kept
working on every abandoned request, and the backlog only grew. That's a textbook metastable
failure, and seven scenarios couldn't start until I gave every service a 10-second request
deadline. I wouldn't have found it without running fault after fault for hours.

All the caveats are in the [results file](../evals/agents/RESULTS.md):
- three runs per scenario is few;
- a few prompt fixes came from watching the first scenario;
- the agents could see the previous scenarios' changes in the hour of history they read.

## What I'd do next

- Run the same eval on a larger model and see which guardrails it stops needing.
- Let the commander send investigators a second round of questions when their findings
  disagree.
- Feed real postmortems back into the runbooks, outside eval runs, so the team learns from the
  incidents it handles.

The code, the scenarios and every eval are in this repository.
