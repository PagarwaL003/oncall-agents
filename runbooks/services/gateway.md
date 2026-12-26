# gateway

The shop's public entry point (port 8080). It owns no data: it forwards requests and caches the
product catalogue.

## What it does

- `GET /products`: the catalogue. Cached in Redis for 10 seconds; on a cache miss it asks
  inventory.
- `GET /products/{sku}`: one product, from inventory.
- `POST /checkout`: forwards to orders `POST /orders`.

## Dependencies

| Dependency | Needed for | If it fails |
|---|---|---|
| orders | checkout | checkout answers 502 |
| inventory | product pages, cache misses | product pages answer 502 |
| Redis | catalogue cache (optional) | gateway reads from inventory instead and logs a warning; pages stay up |

## Reading its errors

The gateway rarely fails on its own. A 502 from `POST /checkout` means orders failed; a 502 from a
product page means inventory failed. Follow the error to that service.

## Settings

None.
