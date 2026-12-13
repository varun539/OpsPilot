---
id: KB-104
title: "Historical Incident: Peak-Traffic 503s Traced to Undersized Database Pool"
category: incident-history
component: "Data platform API and PostgreSQL"
severity: high
tags:
  - historical-incident
  - "503"
  - connection-pool
  - peak-traffic
  - remediation
source_type: synthetic
applies_to: "Synthetic historical incident, not a production record"
last_updated: 2026-11-28
related_documents:
  - KB-101
  - KB-103
---

# Historical Incident: Peak-Traffic 503s Traced to Undersized Database Pool

> This is a synthetic historical incident written for training and evaluation.
> It does not describe a verified production event.

## 1. Symptoms

A data platform API began returning intermittent HTTP 503 responses during a
scheduled peak-traffic window. Successful requests were still served, but a
subset failed after approximately two seconds. Application logs contained
`sqlalchemy.exc.TimeoutError` messages stating that the pool limit had been
reached, and database CPU remained moderate. The load balancer reported an
upstream 5xx rate that rose and fell with traffic.

## 2. What was found

The service ran four worker processes. Each worker used an engine whose
`pool_size` was small and whose `max_overflow` was zero, so the hard cap was
reached quickly once several long-running dataset exports overlapped. The
`pool_timeout` was only a couple of seconds, which converted queueing into
immediate failures. `pool_recycle` was disabled and `pool_pre_ping` was off,
which also produced occasional mid-operation connection errors.

The written runbook described a larger pool, but the deployed configuration had
drifted from it. No single setting explains the incident on its own; the pool was
undersized for the worker count, the timeout was too aggressive, and long
endpoints held connections for longer than expected.

## 3. Remediation

The team increased `pool_size` and `max_overflow` within the database's
connection budget, raised `pool_timeout`, enabled `pool_pre_ping`, set a sane
`pool_recycle`, and shortened session hold time in the export path. After a
rolling restart, the upstream 5xx rate returned to baseline and pool saturation
was no longer observed at peak.

## 4. Lessons

- Size pools per worker, then multiply by worker count.
- Treat a deployment configuration that contradicts the runbook as a defect.
- A very short pool timeout is a failure amplifier, not a performance tuning.
- Correlate 503 timing with pool checkout metrics before blaming the database
  server itself.
