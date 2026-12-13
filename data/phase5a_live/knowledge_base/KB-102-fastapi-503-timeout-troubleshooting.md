---
id: KB-102
title: "Troubleshooting Intermittent HTTP 503 in FastAPI Services"
category: api-reliability
component: "FastAPI application behind a load balancer"
severity: high
tags:
  - fastapi
  - http-503
  - timeout
  - asyncpg
  - troubleshooting
source_type: synthetic
applies_to: "FastAPI >= 0.100, Uvicorn, SQLAlchemy async"
last_updated: 2026-12-10
related_documents:
  - KB-101
  - KB-103
---

# Troubleshooting Intermittent HTTP 503 in FastAPI Services

## 1. Intermittent versus total failure

An intermittent 503 usually means some requests succeed while others fail under
the same deployment. That pattern points at a bounded resource shared by request
handlers, not at a crashed process. If the process were down, the load balancer
would remove it and every request to that worker would fail. If authentication
were broken, the response would normally be 401 or 403.

Collect the failing request IDs and compare them with the successful ones. Look
for a shared dependency, a shared endpoint and a duration that clusters near a
configured timeout.

## 2. Where FastAPI returns 503

FastAPI does not generate 503 by itself. A 503 usually comes from:

- an exception handler that maps database availability errors to 503;
- a readiness probe or reverse proxy in front of the application;
- an explicit `HTTPException(status_code=503)` in a dependency that acquires a
  database session.

Read the handler that produced the response. If the body names a
`sqlalchemy.exc.TimeoutError` or a pool limit, the root cause is connection
acquisition, not the HTTP layer.

## 3. Async-specific traps

In an async FastAPI application, a pool is shared by every coroutine in the
process. A blocking call inside an async handler consumes an event-loop slot and
delays connection release for other requests. Long exports and synchronous
database drivers are common culprits. Each Uvicorn worker has its own engine and
therefore its own pool, so the effective capacity is the per-process pool
multiplied by the worker count.

## 4. Diagnostic checklist

- Confirm the effective `pool_size`, `max_overflow`, `pool_timeout`,
  `pool_recycle` and `pool_pre_ping` values.
- Count concurrent sessions at the moment of failure.
- Check whether the failing endpoint checks out more than one connection per
  request.
- Verify that sessions close on exception paths, including cancellation.
- Compare the deployment manifest with the configuration the process actually
  loaded.

Raising the timeout without raising capacity usually moves the failure later
rather than removing it. Fix the sizing and the hold time together.
