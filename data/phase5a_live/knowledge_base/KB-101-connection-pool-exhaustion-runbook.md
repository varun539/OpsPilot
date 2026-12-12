---
id: KB-101
title: "Runbook: Database Connection Pool Exhaustion"
category: database
component: "SQLAlchemy connection pool (sync and async engines)"
severity: high
tags:
  - connection-pool
  - pool-exhaustion
  - queuepool
  - "503"
  - runbook
source_type: synthetic
applies_to: "SQLAlchemy >= 2.0, PostgreSQL >= 13, asyncpg"
last_updated: 2026-12-10
related_documents:
  - KB-102
  - KB-103
---

# Runbook: Database Connection Pool Exhaustion

## 1. Recognising pool exhaustion

Connection-pool exhaustion happens when every pooled connection is checked out and
the pool cannot create another one before the caller's wait deadline. The
application does not fail at the database network layer; it fails while asking the
pool for a connection. Typical evidence:

- `sqlalchemy.exc.TimeoutError: QueuePool limit of size N overflow M reached,
  connection timed out, timeout T`.
- HTTP 503 responses that arrive after a delay close to the configured pool
  timeout, rather than immediately.
- Log lines showing `checked_out` equal to `pool_size` with `overflow=0`.
- Healthy database CPU and healthy network reachability, because the database is
  not necessarily overloaded; the application simply will not ask it for more work.

A timeout from the pool is different from a slow query. A slow query keeps a
connection checked out; pool exhaustion means no connection is available to run
the query at all. Check both, but do not treat a pool timeout as evidence that the
database is down.

## 2. First checks

1. Compare `pool_size + max_overflow` with the observed concurrent database
   sessions per process, multiplied by the number of worker processes.
2. Inspect the effective configuration actually loaded by the process. A value in
   a deployment manifest that never reaches `create_async_engine` has no effect.
3. Look for endpoints that hold a session longer than necessary: large exports,
   streaming responses, report generation and anything awaiting user input inside
   a database transaction.
4. Confirm whether sessions are returned in `finally` blocks on every error path.
   An exception between checkout and release permanently consumes a slot until the
   pool recycles it.

## 3. Immediate mitigation

- Raise `pool_size` and `max_overflow` to a level the database can support, then
  restart workers so the engine is rebuilt.
- Raise `pool_timeout` only as a temporary measure: it converts fast failures into
  slow failures and can amplify load.
- Reduce session hold time on the affected endpoints before increasing the pool
  further.
- Enable `pool_pre_ping` so stale connections are discarded instead of surfacing
  as mid-operation disconnects.

## 4. Verification

After a change, confirm that peak concurrency stays below `pool_size +
max_overflow` per worker, that 503 responses stop, and that the database session
count stays within its own connection limit. Record the observed concurrency so
the next sizing decision is based on measurements rather than guesses.
