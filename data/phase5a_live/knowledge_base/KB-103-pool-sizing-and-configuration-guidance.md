---
id: KB-103
title: "Sizing SQLAlchemy Connection Pools for PostgreSQL"
category: database
component: "SQLAlchemy engine and PostgreSQL connection limits"
severity: medium
tags:
  - pool-sizing
  - max-overflow
  - pool-timeout
  - pool-recycle
  - pre-ping
  - postgresql
source_type: synthetic
applies_to: "SQLAlchemy >= 2.0, PostgreSQL >= 13"
last_updated: 2026-12-10
related_documents:
  - KB-101
  - KB-104
---

# Sizing SQLAlchemy Connection Pools for PostgreSQL

## 1. The parameters that matter

- `pool_size` is the number of connections kept open per engine (per worker
  process). It is not a global application limit.
- `max_overflow` is the number of additional connections the pool may open beyond
  `pool_size`. Setting it to zero means the pool is hard-capped at `pool_size`.
- `pool_timeout` is how long a caller waits for a free connection before raising
  `TimeoutError`. An extremely small value turns normal queueing into visible
  failures; an extremely large value hides saturation and inflates latency.
- `pool_recycle` closes connections older than the given number of seconds. A
  negative value disables recycling and allows stale connections to accumulate.
- `pool_pre_ping` performs a lightweight check before handing out a connection, so
  a dead connection is replaced instead of failing mid-operation.

## 2. Capacity arithmetic

Total possible sessions are approximately:

```
workers × (pool_size + max_overflow)
```

This total must stay below the database's own connection limit, leaving headroom
for migrations, monitoring and administrative sessions. A pool sized for one
worker is badly undersized when the same configuration runs in four workers.

## 3. Practical starting ranges

For a read-heavy FastAPI service with a handful of long endpoints, a starting
point is `pool_size` around 10–20 per worker, `max_overflow` around 10, a
`pool_timeout` of at least 30 seconds, `pool_recycle` around 1800 seconds and
`pool_pre_ping` enabled. These are starting points, not universal constants:
measure concurrent sessions under peak load and adjust.

## 4. Configuration drift

A common cause of incidents is drift between the documented runbook and the
effective deployment configuration. Values such as a hard `max_overflow=0`, a
`pool_timeout` of a few seconds, a negative `pool_recycle` or a disabled
`pool_pre_ping` can be introduced by a template, an environment override or a
copied manifest. Always inspect the configuration the process actually loaded,
not what the repository claims it should load.

When the runbook and the effective configuration disagree, treat the effective
configuration as the cause to investigate and reconcile the two as part of the
remediation.
