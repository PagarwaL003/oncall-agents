# HighLatency

Fires when a service's p95 latency stays above 1 second for 30 seconds.

## What it means

At least one request in twenty takes more than a second. Slowness spreads upward like errors do:
when payments waits on the payment provider, orders and gateway wait too, and their p95 rises.

## First five minutes

1. Find the service whose latency rose first and where it sits in the call chain
   (`service_overview`, `service_health`; `dependency_map` shows who calls whom).
2. Find where the time goes: `find_traces` with `errors_only` off and `min_duration_ms` 1000 lists
   slow traces and the span with the most time of its own. A client span to a dependency that
   takes all the time points at that dependency.
3. Look at the service's other metrics in `service_health`: a connection pool at its limit, calls
   to a dependency that got slower, requests piling up in flight.
4. Check timeouts: when a dependency is slow, requests last as long as the caller's timeout. A
   p95 that sits flat at a round number is usually a timeout.
5. Check the change log (`recent_changes`) for a deploy or config change before the slowdown.

## Common causes

- A slow dependency (database, cache, payment provider).
- Waiting for a free connection in a full pool.
- A deploy that added slow work to a hot path.
- Too much traffic for the current capacity.

## Remediation

- Slow internal dependency: fix that dependency first; the services above recover on their own.
- Slow external dependency: escalate to its owner. A shorter timeout fails requests faster but
  does not make them succeed; a longer one holds connections and workers longer.
- Full pool: see the runbook of the service that owns the pool.
- Bad deploy: roll it back.
