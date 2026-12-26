---
id: 2026-09-14-catalogue-cache-stampede
date: 2026-09-14
title: Catalogue cache stampede slowed product pages
services: gateway, inventory, redis
severity: minor
---

# Catalogue cache stampede slowed product pages

## Summary

For 12 minutes product pages were slow (p95 3.1 s) and 2% of them failed. During planned Redis
maintenance someone flushed the whole cache. Every catalogue request missed the cache at the same
moment and went to inventory, which could not keep up.

## Timeline (UTC)

- 10:02 Redis maintenance starts; `FLUSHALL` is run to clear an old key format.
- 10:03 HighLatency fires for gateway, then for inventory.
- 10:06 The on-call engineer sees inventory's pool full and request rate 30 times normal.
- 10:09 Traffic to inventory drops as the cache refills; latency returns to normal by 10:14.

## Root cause

All catalogue entries expired at once, so the gateway sent every request to inventory together (a
cache stampede). Inventory's database pool was sized for cache-miss traffic, not for all traffic.

## What we did

Nothing needed: the cache refilled by itself. Restarting inventory was considered and rejected,
because an empty pool would have filled again at once.

## Lessons

- Flush only the keys you mean to flush; never `FLUSHALL` in production.
- Add a little random jitter to cache expiry times so entries do not all expire together.
