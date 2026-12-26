# Evidence eval results

Run from 2026-12-25T06:53:50+00:00 to 2026-12-25T09:59:12+00:00 against the live stack. For each scenario the fault was injected and, once the expected alerts fired, each probe made one read-only tool call. **Found** means the answer contained the scenario's key evidence. **Discriminating** means the same call on the healthy stack (the control pass) did not contain it; probes whose evidence is expected on a healthy stack too (no change, a healthy dependency, a runbook) are not counted there.

- Evidence found by **29 of 30** probes.
- **22 of 23** presence probes discriminate.
- Answers average **941 characters** (about 235 tokens); the longest is 2389.

| Scenario | Alerts after | Evidence found | Discriminating | Chars per answer | Slowest call |
|---|---|---|---|---|---|
| bad-config-payments | 55 s | 5/5 | 5/5 | 795 | 0.7 s |
| bad-deploy-orders | 58 s | 6/6 | 5/5 | 724 | 0.7 s |
| db-pool-leak-inventory | 50 s | 5/6 | 2/3 | 1147 | 0.8 s |
| redis-down | 47 s | 6/6 | 5/5 | 710 | 1.5 s |
| slow-payment-provider | 51 s | 7/7 | 5/5 | 1252 | 0.6 s |

## Probes

| Scenario | Evidence | Call | Found | Discriminating | Chars |
|---|---|---|---|---|---|
| bad-config-payments | the alert names payments and its runbook | `observability.get_alerts()` | yes | yes | 558 |
| bad-config-payments | a config change on payments just before the errors started | `infra.recent_changes(minutes=15, service='payments')` | yes | yes | 189 |
| bad-config-payments | the provider timeout is now 50 ms instead of its default 2000 ms | `infra.get_config(service='payments')` | yes | yes | 232 |
| bad-config-payments | payments logs "payment provider timed out after 50 ms" | `observability.top_error_patterns(service='payments', minutes=10)` | yes | yes | 2308 |
| bad-config-payments | calls to the provider started timing out (a series that did not exist before) | `observability.service_health(service='payments')` | yes | yes | 689 |
| bad-deploy-orders | the alert names orders | `observability.get_alerts()` | yes | yes | 380 |
| bad-deploy-orders | orders was deployed from 1.0.0 to 1.1.0 just before the errors started | `infra.recent_changes(minutes=15, service='orders')` | yes | yes | 156 |
| bad-deploy-orders | the new version and the rise in errors line up | `observability.service_health(service='orders')` | yes | yes | 602 |
| bad-deploy-orders | KeyError tracebacks in the orders logs | `observability.top_error_patterns(service='orders', minutes=10)` | yes | yes | 578 |
| bad-deploy-orders | failing checkouts break inside orders itself, with a KeyError | `observability.find_traces(service='orders', minutes=10)` | yes | yes | 2038 |
| bad-deploy-orders | product browsing still works (inventory is healthy) | `observability.service_overview()` | yes | n/a (expected when healthy) | 589 |
| db-pool-leak-inventory | the alert names inventory | `observability.get_alerts()` | yes | yes | 1045 |
| db-pool-leak-inventory | db_pool_connections_in_use on inventory stuck at 5 of 5 | `observability.service_health(service='inventory')` | **no** | no | 786 |
| db-pool-leak-inventory | "QueuePool limit of size 5 overflow 0 reached" in the inventory logs | `observability.top_error_patterns(service='inventory', minutes=10)` | yes | yes | 2389 |
| db-pool-leak-inventory | no deploy or config change to inventory | `infra.recent_changes(minutes=15, service='inventory')` | yes | n/a (expected when healthy) | 75 |
| db-pool-leak-inventory | Postgres itself is healthy | `infra.list_containers()` | yes | n/a (expected when healthy) | 783 |
| db-pool-leak-inventory | the runbooks know the pool timeout error | `runbooks.search_runbooks(query='QueuePool limit reached connection timed out')` | yes | n/a (expected when healthy) | 1802 |
| redis-down | the alert names orders | `observability.get_alerts()` | yes | yes | 543 |
| redis-down | the redis container is not running | `infra.list_containers()` | yes | yes | 776 |
| redis-down | orders logs "idempotency store unavailable (redis at redis...)" | `observability.top_error_patterns(service='orders', minutes=10)` | yes | yes | 647 |
| redis-down | orders answers checkouts with 503 | `observability.service_health(service='orders')` | yes | yes | 496 |
| redis-down | gateway logs "catalogue cache unavailable" warnings | `observability.top_error_patterns(service='gateway', minutes=10)` | yes | yes | 1255 |
| redis-down | browsing still works (inventory is healthy) | `observability.service_overview()` | yes | n/a (expected when healthy) | 544 |
| slow-payment-provider | both alerts name payments | `observability.get_alerts()` | yes | yes | 1040 |
| slow-payment-provider | no deploy or config change to payments before the errors started | `infra.recent_changes(minutes=10, service='payments')` | yes | n/a (expected when healthy) | 74 |
| slow-payment-provider | payments logs "payment provider timed out after 2000 ms" | `observability.top_error_patterns(service='payments', minutes=10)` | yes | yes | 2300 |
| slow-payment-provider | payment_provider_request_duration_seconds sits at the timeout (about 2 s) | `observability.service_health(service='payments')` | yes | yes | 717 |
| slow-payment-provider | failed checkouts spend about 2 s waiting for the provider | `observability.find_traces(service='payments', minutes=10)` | yes | yes | 2234 |
| slow-payment-provider | the provider sends no telemetry of its own, and calls to it fail | `observability.dependency_map()` | yes | yes | 678 |
| slow-payment-provider | the runbooks know provider timeouts | `runbooks.search_runbooks(query='payment provider timed out')` | yes | n/a (expected when healthy) | 1722 |

## Missed evidence

- **db-pool-leak-inventory**, `observability.service_health(service='inventory')`: db_pool_connections_in_use on inventory stuck at 5 of 5. Missing `db_pool_connections_in_use: \S+ -> 5\b`.


**About the control pass.** The full run's own control pass (`runs/20261225T095912Z.json`) read errors logged between 07:09 and 07:27 UTC, while it waited; no fault or change was recorded then, so their cause is unknown. The control pass was redone on its own after 35 quiet minutes (`runs/20261225T103532Z.json`) and merged here (`runs/20261225T095912Z-merged.json`). With the contaminated control, 18 of 23 presence probes discriminated.
