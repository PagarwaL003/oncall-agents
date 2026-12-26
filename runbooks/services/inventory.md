# inventory

Owns the product catalogue and stock, both in Postgres.

## What it does

- `GET /products`, `GET /products/{sku}`: read the catalogue.
- `POST /reserve`: lowers stock for every item of an order, in one transaction.

## Database connections

Each process keeps a pool of `DB_POOL_SIZE` Postgres connections (default 5). A request that finds
no free connection waits up to `DB_POOL_TIMEOUT_S` (default 2 s) and then fails with a QueuePool
timeout error.

- `db_pool_connections_in_use` and `db_pool_size` show how full the pool is.
- A full pool with normal traffic and a healthy Postgres means connections are not coming back:
  a leak or stuck transactions in inventory.
- A full pool with much more traffic than usual means the pool is too small for the load.

## Reading its errors

- QueuePool timeouts, logged as "QueuePool limit of size 5 overflow 0 reached, connection timed
  out, timeout 2.00": the pool is full; see Database connections above.
- Connection refused or name resolution errors to postgres: Postgres is down; see the postgres
  runbook.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `DB_POOL_SIZE` | 5 | Postgres connections per process |
| `DB_POOL_TIMEOUT_S` | 2 | seconds to wait for a free connection |

## Safe actions

- Restarting inventory closes all of its connections and starts with an empty pool. It is safe,
  and it is the quick way out of a leak, but a leak comes back until the code is fixed.
- A bigger pool only delays a leak.
