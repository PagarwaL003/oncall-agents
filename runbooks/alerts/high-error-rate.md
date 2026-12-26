# HighErrorRate

Fires when more than 5% of a service's requests answer with a 5xx status for 30 seconds.

## What it means

Users see failures. The alert names the service where the errors were counted, which is not
always where they start: a request goes gateway -> orders -> inventory and payments, and payments
calls the external payment provider. A failure deep in that chain shows up as 5xx in every
service above it.

## First five minutes

1. See which services alert and which routes fail (`service_overview`, then `service_health`).
   The service whose errors began first, or that sits deepest in the chain, is the likely source.
2. Follow failing requests to where they break: `find_traces` on the alerting service shows the
   deepest failing span of each trace.
3. Read what that service's errors say and when they began (`top_error_patterns`).
4. Line the start of the errors up with the change log (`recent_changes`). A deploy or config
   change a minute or two before the errors is the first suspect, but check it explains the errors.
5. Check the dependencies: containers (`list_containers`), Postgres and Redis, and the payment
   provider (seen only through payments' metrics and traces).

## Common causes

- A bad deploy: errors start within minutes of a deploy, often with an exception type that was not
  there before.
- A bad config change: errors start right after a config change, which also restarts the service.
- A dependency that is down or slow: connection errors or timeouts in the caller's logs.
- Exhausted resources: a connection pool or a limit is reached; errors grow over minutes and
  latency rises with them.

## Remediation

- Bad deploy: roll that service back (`rollback_service`). Never roll back a service that was not
  deployed.
- Bad config: put the value back (`update_config`; an empty value restores the default).
- Dependency stopped: start it again (`start_service`), then find out why it stopped.
- Exhausted pool: restarting the service that holds the connections frees them. It buys time; the
  leak still needs a fix.
- Restarting Postgres or Redis drops every client's connections. Do it only when the data store
  itself is broken.

## Escalate

When the cause is outside our stack (the payment provider), escalate to its owner and keep
watching the error rate. Restarting our services does not fix someone else's outage.
