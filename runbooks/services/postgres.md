# postgres

Postgres 18. Stores the product catalogue and stock (inventory) and the orders (orders).

## Health

- `list_containers` shows its state and health check.
- `container_logs` shows its own messages: failed connections, deadlocks, out of space.
- Postgres sends no metrics or logs to Prometheus or Loki; its clients' errors are the other signal.

## Before you restart it

Restarting Postgres drops every connection of every service: all checkouts and product pages fail
for 10 to 20 seconds. One service's connection pool problem is not a Postgres problem: if only one
client reports pool timeouts while the others work, look at that client.

## Safe actions

- Stopped container: start it (`start_service`).
- Out of space or crashing: escalate to the database owners with its console logs.
