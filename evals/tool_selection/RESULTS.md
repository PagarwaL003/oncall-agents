# Tool-selection eval results

A local model is offered all 22 tools of the three MCP servers and one on-call request, and must call the tool that answers it most directly (no tool is executed). Dev cases may guide changes to the tool descriptions; test cases are held out. **Right arguments** counts the cases that pin an argument (such as the service) among those where the model chose the best tool.

| Run | Model | Tool definitions | Dev: right tool | Test: right tool | Right arguments | No tool call |
|---|---|---|---|---|---|---|
| baseline (2026-12-12 06:42) | llama3.2:3b | `441e622f4291` | 13/22 (59%) | 16/22 (73%) | 20/22 (91%) | 1 |
| clearer descriptions (2026-12-12 06:47) | llama3.2:3b | `fd3453de7672` | 18/22 (82%) | 18/22 (82%) | 23/25 (92%) | 0 |
| qwen2.5-3b (2026-12-25 08:51) | qwen2.5:3b | `fd3453de7672` | 18/22 (82%) | 18/22 (82%) | 24/25 (96%) | 0 |

## Misses in the latest run (qwen2.5-3b)

| Case | Split | Request | Expected | Chosen |
|---|---|---|---|---|
| service-overview-direct | test | quick status on every service pls: error rate, latency, traffic and what version each one's on | service_overview | service_health |
| service-overview-indirect | dev | ppl on twitter are saying chekout is broken. Is it actually us, and if so which part of the shop is unhappy? | service_overview, get_alerts | search_logs |
| get-trace-indirect | test | Customer got a 502 on checkout and support pasted this from the error page: 9e2b7d41c0a85f36e1d4b7290c3a8f6e. Where did that request die? | get_trace, search_logs | find_traces |
| dependency-map-indirect | dev | thinking about restarting redis. who's going to feel it, ie which services actually talk to it? | dependency_map | list_containers |
| query-promql-direct | dev | run this against prometheus: sum(rate(http_requests_total{service="orders",status=~"5.."}[5m])) | query_promql | query_promql with {"query": "sum(rate(http_requests_total{service='orders',status=~'5..'}[5m])", "range_minutes": 0} |
| recent-changes-indirect | test | errors on orders started at 14:02 on the dot. did somebody ship or change somethign right around then? | recent_changes | get_alerts |
| get-config-indirect | dev | payments seems to give up on the provider way too fast. How long are we actually letting those calls run before we bail? | get_config | query_promql |
| restart-service-direct | test | restart gateway pls | restart_service | start_service |
| update-config-direct | dev | someone bumped PAYMENT_PROVIDER_TIMEOUT_MS on payments last night and it made things worse. Undo that, we want the default timeout again. | update_config | rollback_service |
