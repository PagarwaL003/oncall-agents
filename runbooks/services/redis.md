# redis

Redis 8.6. Holds two kinds of short-lived data:

- The gateway's catalogue cache (10 seconds). Optional: without Redis the gateway reads from
  inventory and logs warnings.
- The idempotency keys of orders (10 minutes). Required: without Redis, orders refuses checkouts
  with 503 rather than risk charging a customer twice.

Nothing in Redis needs to survive a restart.

## Health

- `list_containers` shows whether it runs and when it stopped.
- `container_logs` shows why: a shutdown request, an out-of-memory kill, a crash.
- Redis sends no metrics or logs of its own; its clients log connection errors naming
  redis:6379. Orders logs "idempotency store unavailable (redis at redis:6379)" followed by the
  client's error: usually "Timeout connecting to server", sometimes "Error 111 connecting to
  redis:6379" (connection refused).

## Safe actions

- Stopped: start it (`start_service`). Clients reconnect by themselves.
- Restarting it is safe for the data but fails in-flight checkouts for a moment.
