# orders

Turns a checkout into an order (`POST /orders`).

## What it does, in order

1. Records an idempotency key in Redis, so a retried checkout is not charged twice.
2. Applies the promotion code, if the customer gave one.
3. Reserves the items with inventory.
4. Charges the customer through payments.
5. Stores the order in Postgres.

## Dependencies

| Dependency | If it fails |
|---|---|
| Redis | checkout answers 503 (the idempotency check cannot run, so orders refuses to charge) |
| inventory | checkout answers 502 |
| payments | checkout answers 502 |
| Postgres | checkout answers 500 |

## Reading its errors

- 502: a downstream service failed; follow the error there.
- 503: the idempotency store (Redis) is unavailable.
- 500 with an exception from orders' own code: a bug in orders. Check when it started against
  recent deploys of orders.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `DB_POOL_SIZE` | 5 | Postgres connections per process |
| `DB_POOL_TIMEOUT_S` | 2 | seconds to wait for a free connection |

## Safe actions

Rolling back a bad orders release is safe: orders keeps no state of its own besides the database.
