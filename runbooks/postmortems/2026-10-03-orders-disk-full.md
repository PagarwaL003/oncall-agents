---
id: 2026-10-03-orders-disk-full
date: 2026-10-03
title: Postgres ran out of disk and checkouts failed
services: orders, postgres
severity: major
---

# Postgres ran out of disk and checkouts failed

## Summary

For 25 minutes every checkout failed with 500. Orders could not store new orders because the
Postgres volume was full. A database migration tool had left a replication slot behind, so Postgres
kept all of its write-ahead log for three days.

## Timeline (UTC)

- 14:41 HighErrorRate fires for orders, then gateway.
- 14:44 Orders logs show "could not extend file ... No space left on device" from Postgres.
- 14:52 Restarting orders is tried; it does not help (the database is full, not orders).
- 15:01 The stale replication slot is found and dropped; Postgres frees 9 GB.
- 15:06 Checkouts succeed again.

## Root cause

A replication slot from a one-off migration was never dropped. Postgres keeps write-ahead log for
every slot until the slot's consumer reads it, and this consumer was gone.

## What we did

Dropped the slot, checked the volume had room, and watched orders recover. No data was lost.

## Lessons

- Alert on disk usage of the Postgres volume, well before it is full.
- Restarting a service that writes to a full database does not help; read the database's own
  messages first.
- Migration tools must clean up replication slots.
