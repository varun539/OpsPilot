# Phase 26.2 — Database Tenant Ownership Migration

## Current status (Phase 26.3.3, 2026-11-26)

This section is the current status. The migration sections below remain the
historical Phase 26.2 instructions and are unchanged; no migration SQL, trigger
definition or checksum was modified by later phases.

Completed milestones:

- **Phase 26.1 — tenant identity.** Verified `TenantContext` is propagated from
the authentication layer; tenant identity is never inferred from a payload,
record or fallback default.
- **Phase 26.2 — schema migration and database integrity.** Explicit,
transactional v1 migration with pre-migration backup, immutability and
unique-conflict triggers, collation/key-order preflight and post-migration
validation (documented in full below).
- **Phase 26.3.1a — tenant-aware incident creation.** `POST /api/v1/incidents`
and `IncidentRepository.create_incident()` require the verified tenant.
- **Phase 26.3.1b — all seven tenant-aware create paths.** Tickets,
investigations, evidence, approvals, resolutions and incident events join
incidents as explicit tenant-scoped writes.
- **Phase 26.3.2 Stage 1 — incident and ticket isolation.** Reads, updates,
deletes and aggregates are scoped to the invocation tenant; a foreign record is
indistinguishable from a missing one.
- **Stage 2 — investigation, evidence, approval, resolution and event
isolation.** Parent/child consistency is verified under one tenant, including
the approval-decision concurrency claim.
- **Stage 3 — orchestration and approval isolation.** Start, pause, resume and
retry paths validate tenant identity before any agent, database or checkpoint
access; foreign investigations and approvals fail the same way as missing ones.
- **Stage 4 — dashboard and aggregate isolation.** Aggregate endpoints count and
list only the invocation tenant's records.
- **Canonical `require_tenant` dependency.** One dependency implementation is
exported from `backend/app/auth/dependencies.py`; `backend/app/api/dependencies.py`
re-exports the same function object, so every route shares one tenant policy and
`dependency_overrides[get_current_principal]` applies uniformly.
- **Phase 26.3.3 — persisted error sanitization.** Raw exception text is no
longer persisted to tenant-owned records or returned by application responses.

### Persisted error representation

`backend/app/error_safety.py` is the single sanitization mechanism. It maps an
exception class to a stable application-owned code, and the persisted
representation contains only `code`, `category`, `workflow_stage` and
`retryable`. It never calls `str(exc)`/`repr(exc)`, never serializes exception
attributes and never reads the exception message, so truncation and substring
redaction are no longer relied on.

Applied to:

- `investigations.last_error` — persisted as a stable code
  (e.g. `INVESTIGATION_EXECUTION_FAILED`, `INVESTIGATION_PERSISTENCE_FAILED`,
  `APPROVAL_RESUME_FAILED`, `RESUME_PERSISTENCE_FAILED`,
  `RESUME_STATE_UNAVAILABLE`). Application-controlled strings such as
  `INVESTIGATION_INCOMPLETE`, the invalid-report message and
  `investigation did not complete` are retained because they contain no
  exception or provider content.
- `investigations.planner_error` — persisted as `PLANNER_EXECUTION_FAILED`; the
  finite `planner_status` vocabulary (`fallback_timeout`, ...) still classifies
  the degradation. The planner's diagnostic message remains internal graph state
  only.
- Incident-event `metadata["error"]` — keeps its string shape and now contains
  the stable code.
- Investigation report `errors` — provider, retrieval and synthesis failures
  persist stable codes only, never provider response bodies.
- Agent graph `error_details`/`tool_errors` — stable codes
  (`RETRIEVAL_FAILED`, `DIAGNOSTIC_TOOL_FAILED`, `CORRELATION_FAILED`,
  `REPORT_GENERATION_FAILED`, ...).
- MCP tool error responses — fixed client messages; the MCP server renders
  unexpected tool failures as `Error executing tool <name>` without exception
  text.

Internal diagnostics (stable code, exception class name, workflow stage,
correlation/request ID, retryable flag) remain available to server-side logging
and exception chaining. They are not part of any persisted or returned field.

### Test baseline

Full backend suite at the end of Phase 26.3.3 (2026-11-26):

```
python -m pytest tests -q --tb=short
1126 passed, 13 skipped, 0 failed, 2 warnings in 501.78s (exit code 0)
```

This replaces the previous 1114-passed baseline: 12 new error-sanitization tests
in `tests/test_error_persistence.py`, no deleted tests and no skipped or xfailed
tests added.

### Known limitations

- MCP authenticated tenant transport is pending; tenant-owned MCP tools still
  fail closed with `tenant context unavailable`.
- ChromaDB tenant filtering/partitioning is pending.
- BM25 tenant partitioning is pending.
- LangGraph checkpoint partitioning is pending; checkpoint contents are not
  tenant-partitioned by this phase.
- A dedicated tenant provisioning command is pending.
- Frontend organization/tenant management is pending.
- Production migration, deployment and rollback procedures are pending.

This project is **not production-ready**. The controls above are development and
test-verified only; production rollout, operational hardening and the pending
items must be completed before tenant isolation can be claimed in production.

## Canonical migration command

There is exactly one migration implementation. Run only during a maintenance
window, with the application stopped:

```
python -m backend.app.storage.migrations --db-path /path/to/opspilot_app.sqlite
```

`scripts/migrate_tenant.py` and `scripts/migrate_tenant_database.py` are thin
compatibility wrappers that delegate directly to the same `main()`. They add no
logic, no alternate defaults and no checks of their own.

The command requires an explicit database file path. `:memory:` and empty paths
are rejected. It never falls back to the default production database path.

## Legacy tenant configuration

If the database contains existing records, set:

```
OPSPILOT_LEGACY_TENANT_ID=<valid tenant id>
```

The value must match `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`. Missing or invalid
values cause the migration to fail closed before any tenant schema change.

An empty database does not receive an invented tenant.

## Backup

Before tenant DDL the command acquires the migration lock (`BEGIN IMMEDIATE`)
and creates a unique, timestamped `.pre-migration-v1-<utc>` backup next to the
database using SQLite's backup API, verifies it with `PRAGMA integrity_check`,
and aborts if backup creation or verification fails.

The destination filename is reserved with `O_CREAT | O_EXCL` **before** any
write. Concurrent migrations or standalone backup attempts therefore cannot
overwrite each other, and existing backup artifacts are never replaced: a
collision retries with a fresh timestamp.

LangGraph checkpoints and ChromaDB are not touched by this migration.

## Tenant identity constraint

`tenants.id` is constrained in SQLite to the same rule as the Phase 26.1 Python
validator (`backend/app/auth/tenant.py`):

- `NOT NULL` and `typeof(id) = 'text'`.
- 1–64 **bytes**.
- No embedded NUL (`instr(CAST(id AS BLOB), x'00') = 0`); `length()` alone is
  never trusted because it truncates at NUL.
- First character `[A-Za-z0-9]`; remaining characters only `[A-Za-z0-9_-]`.
- No spaces, dots, slashes, backslashes, quotes, semicolons, controls or other
  punctuation.

## Immutable tenant ownership and parentage

Every one of the seven tenant-owned tables (`incidents`, `tickets`,
`investigations`, `evidence`, `approvals`, `resolutions`, `incident_events`)
has a `BEFORE INSERT` and a `BEFORE UPDATE` trigger:

- `UPDATE` rejects `NEW.tenant_id IS NOT OLD.tenant_id`.
- `INSERT` also rejects re-inserting an existing primary key with a different
  `tenant_id`. On its own this blocked tenant *reassignment* only; it did not
  stop REPLACE from deleting a row through a different unique target. That gap
  is covered by the unique conflict guards below.
- `investigations.incident_id` is likewise immutable: it cannot change via
  `UPDATE` once the row exists.

**Tenant transfers are not supported by this migration.** Moving a row between
tenants requires a future dedicated, audited, transactional operation; direct
SQL `UPDATE`/`REPLACE` intentionally cannot do it.

## Unique conflict guards (Phase 26.2.1)

SQLite's REPLACE conflict resolution deletes every existing row that conflicts
with the incoming row *while the statement runs*; it does not merely overwrite.
A `BEFORE INSERT` / `BEFORE UPDATE` trigger observes the victim row before that
deletion, so the migration now aborts any write that collides with an existing
row on **any** primary key or UNIQUE target.

The target list is derived from the canonical schema and compared against the
live database: `PRAGMA index_list` for uniqueness/partiality, `PRAGMA
index_xinfo` for the ordered key columns, each key's effective collation and
sort direction (auxiliary `key = 0` rowid entries are ignored), and the exact
`sqlite_master` predicate for partial indexes. Any extra, missing or
redefined unique target fails the migration closed rather than leaving a
target unguarded.

| table | guarded targets |
| --- | --- |
| `incidents` | `id` (PK), `incident_number` |
| `tickets` | `id` (PK), `ticket_number` |
| `investigations` | `id` (PK), `investigation_number`, `thread_id` (partial: `thread_id IS NOT NULL`), `incident_id` (partial: `thread_id IS NOT NULL AND workflow_status IN ('created','running','awaiting_approval','resuming')`) |
| `evidence` | `id` (PK) |
| `approvals` | `id` (PK) |
| `resolutions` | `id` (PK) |
| `incident_events` | `id` (PK) |
| `tenants` | `id` (PK) |

A `BEFORE INSERT` guard rejects a row when its proposed values match an
existing row on any target. This covers same-tenant and cross-tenant victims,
victims with and without dependent children, partial indexes, and the case
where the proposed primary key differs from the victim's primary key
(REPLACE would otherwise delete the victim to satisfy the UNIQUE index).

A `BEFORE UPDATE` guard rejects an update when `NEW` values match a *different*
existing row. It excludes the row being updated by primary key, applies the
exact partial-index predicates on both sides, and leaves legitimate updates
that collide with nothing unaffected (including `UPDATE OR REPLACE`).

### Collation and key metadata (Phase 26.2.2)

v1 supports only the canonical BINARY, ascending unique-index semantics used by
the application schema. Effective collation is read from `PRAGMA index_xinfo`
and is never normalized to BINARY: an index declared `COLLATE NOCASE` (or
`RTRIM`) on a guarded column is a different target from its BINARY counterpart,
so it can neither be hidden behind another index on the same columns nor
disappear through set deduplication. The same applies to `DESC` key ordering
and to expression indexes (`lower(column)` and similar), which the triggers
cannot reproduce.

The preflight runs immediately after baseline-schema preparation, before the
pre-migration backup or any tenant DDL, and rejects any unique index whose
effective collation is not BINARY or whose key order is descending (expression
keys also fail closed). It covers the seven baseline tables and any
pre-existing `tenants` table, so a NOCASE (or otherwise non-BINARY) tenant
primary key cannot reach the backup or DDL phase. Missing or extra BINARY targets are caught by the full
target-set comparison after DDL, which keeps their more specific diagnostics.
An unsupported-collation schema therefore leaves rows, table/index definitions
and `schema_migrations` exactly as they were. The checksum covers these
guarantees (`validate=unique-index-key-order`,
`validate=unique-index-collation`).

`tenants` is a security boundary as well as a table. `INSERT OR REPLACE` cannot
replace an existing tenant, `UPDATE` cannot change a tenant's primary-key
identity, and `UPDATE OR REPLACE` cannot delete another tenant row. Ordinary
status updates remain possible.

Trigger errors are generic: `conflict: primary key already exists` or
`conflict: unique value already exists`. They never include tenant IDs, record
IDs or business identifiers.

### Behavior and API compatibility impact

SQLite triggers cannot distinguish `INSERT OR REPLACE` from an ordinary
`INSERT`. Consequences to be aware of:

- A conflicting ordinary `INSERT`/`UPDATE` now fails with a trigger
  `sqlite3.IntegrityError` (the generic message above) instead of the native
  `UNIQUE constraint failed` error. Both are `IntegrityError`; callers already
  treat them as a conflict.
- `INSERT OR IGNORE` and upserts (`INSERT ... ON CONFLICT ... DO UPDATE`) that
  collide are rejected too. They no longer silently skip or update. Application
  code must not rely on upsert semantics for these tables; the repository uses
  plain `INSERT` with UUID-generated identifiers.
- `INSERT OR REPLACE` / `UPDATE OR REPLACE` are no longer usable as upserts on
these tables. Use an explicit read-modify-write transaction instead.
- Statements that conflict with nothing behave exactly as before.

### DELETE and identifier reuse

The guards reject only conflicts with rows that currently exist. `DELETE`
releases a childless primary key, and a later `INSERT` with the same identifier
creates a new record rather than transferring ownership (the pre-existing
`ON DELETE RESTRICT` foreign keys still prevent deleting rows with children).
Application-created identifiers are UUIDs, so accidental reuse is not expected.
Strict, permanent identifier ownership would require a separate append-only
identity registry / tombstone design; that is deliberately out of scope for
this phase and is not implemented here.

The enforcement triggers are created **after** a successful backfill. During
backfill the migration is the only writer and must be able to populate
`tenant_id`; afterwards ordinary statements are locked out.

## Existing partial schemas

Before applying changes v1 inspects every tenant table with
`PRAGMA foreign_key_list`:

- A pre-existing `tenant_id` column without
  `REFERENCES tenants(id)` fails closed with an actionable error. v1 does not
  rebuild tables, so it cannot safely repair such a schema, and it must not
  mark the migration complete over it.
- A pre-existing `tenant_id` with non-`TEXT` affinity fails closed.
- A pre-existing `tenants` table is validated behaviorally: it must reject the
  full invalid-ID matrix and accept a valid ID. A weaker (e.g. unconstrained)
  table fails closed.

All of these checks run inside the migration transaction; failure rolls back
everything and leaves the data untouched.

## Post-migration schema validation

An applied v1 is only considered complete when all of the following exist:
the seven `tenant_id` columns, a foreign key from each to `tenants.id`, the
expected tenant indexes, all INSERT/UPDATE triggers (with their immutability
and conflict-guard clauses still present), the two `tenants` identity triggers,
the original indexes, both partial unique investigation indexes with their
exact columns and predicates, the global UNIQUE numbering constraints, the
exact canonical unique-conflict target set (ordered key columns, BINARY
collation, ascending direction and partial predicates), and the baseline
parent foreign keys. Trigger bodies are also compared against the canonical definitions after
whitespace normalization, so a weakened body that keeps the marker text is
rejected. A dropped or altered object fails closed rather than being silently
repaired.

## Checksums

The recorded checksum is SHA-256 over a canonical definition built from the
ordered SQL statements the migration executes (including the partial-index
definitions, every trigger with its conflict and identity guards, the
unique-conflict target list, and the BINARY/ascending key-metadata
guarantees), the version/name identifier, the backfill step order and the
validation guarantees. It does not depend on source formatting.
Changed migration material changes the checksum; a mismatch with
`schema_migrations` aborts. Because v1 has not been deployed, its definition is
updated in place for this branch; databases recorded against an earlier,
incompatible definition fail closed on the checksum comparison.

## Verification

After migration, verify:

```
sqlite3 /path/to/opspilot_app.sqlite "PRAGMA integrity_check;"
sqlite3 /path/to/opspilot_app.sqlite "PRAGMA foreign_key_check;"
```

And confirm `schema_migrations` contains version 1 with a matching checksum.

## Rollback

The migration is transactional: on failure all DDL/DML is rolled back and the
pre-migration backup remains. To roll back manually, stop the application and
restore the pre-migration backup using the existing backup/restore procedure.
Never overwrite or restore automatically.

## Why migrations are not automatic at startup

Tenant migrations are security-sensitive and require an explicit legacy tenant
decision. Running them automatically during FastAPI or MCP startup could silently
invent or mis-assign tenant ownership. Operators must invoke them explicitly.

## Tenant isolation is not complete

This migration adds tenant ownership columns, consistency triggers and
immutability guards only. Full tenant isolation still requires API, service,
repository, RAG, checkpoint and MCP enforcement in later phases.

Known limitations:

- `tenant_id` columns remain nullable at the schema level (v1 avoids table
  rebuilds). New writes are forced non-null by the INSERT triggers and all
  existing rows are validated after backfill.
- A `DELETE` followed by a fresh `INSERT` of the same primary key is a new
  record, not an ownership transfer; the restored baseline foreign keys
  (`ON DELETE RESTRICT`) prevent deleting rows that still have children.
- Guards are implemented as triggers. An operator who can drop or replace
  triggers can bypass them; post-migration validation detects missing or
  weakened triggers on the next migration run, not during normal operation.
- A UNIQUE index added *after* the migration is not automatically guarded.
  Re-running the migration fails closed (`conflict targets` mismatch) and a new
  guarded migration is required before such an index can be relied on. This
  includes an index on the same columns with a different effective collation,
  key order or sort direction.
- The guards cover unique targets only; they do not make every column
  immutable, and `tenants` status updates remain possible by design.
- The UPDATE guard prevents a *collision* with another row, but a childless
  row's primary key can still be renamed by a non-conflicting `UPDATE` (rows
  with children are protected by the restored foreign keys). Only `tenants.id`
  is fully immutable.
- Upsert/`INSERT OR IGNORE` support is intentionally lost for these tables (see
the compatibility impact above).

## Phase 26.3.1a status and remaining work

Phase 26.3.1a implements authenticated tenant propagation for **incident
creation only**: `POST /api/v1/incidents` takes its tenant from the verified
`TenantContext`, the service requires that context per call, and
`IncidentRepository.create_incident()` requires an explicit keyword-only
`tenant_id`. A read-only readiness probe rejects a database that has not been
migrated, and SQLite constraint failures are translated into fixed, sanitized
exceptions.

Still required before tenant isolation can be claimed:

- Tenant propagation for the other six repository create paths (`tickets`,
  `investigations`, `evidence`, `approvals`, `resolutions`, `incident_events`).
  On a migrated database those INSERT triggers currently reject writes that do
  not supply `tenant_id`, so investigation, ticket, approval and evaluation
  flows are not usable end-to-end yet.
- Tenant scoping for all repository read/list/count/update/delete operations
  and the approval-decisions raw SQL.
- Tenant context for investigation orchestration and its incident callers.
- RAG retrieval tenant isolation and LangGraph checkpoint partitioning.
- An authenticated MCP tenant model; `create_incident` fails closed with
  `tenant context unavailable` until then.
- An operator command for explicit tenant provisioning.
- Frontend tenant selection and the production database migration rollout.

Operational note: an existing v0 database rejects `POST /api/v1/incidents` with
`503 service temporarily unavailable` until the v1 migration is applied and the
acting tenant exists in `tenants`.

## Stage 6 — Controlled tenant provisioning (2026-11-27)

Tenant provisioning is a trusted operator operation, not a public registration
feature. There is no public self-service endpoint, no MCP tool for arbitrary
authenticated users, no automatic tenant creation during authentication and no
automatic migration during provisioning.

### Provisioning command

```
python scripts/provision_tenant.py --db-path /path/to/opspilot_app.sqlite --tenant-id acme
```

Optional arguments:

```
python scripts/provision_tenant.py --db-path /path/to/opspilot_app.sqlite \
    --tenant-id acme --status active
```

The command requires an explicit `--db-path` and `--tenant-id`. It never selects
a default database path and never reads a tenant identifier from the
environment. `:memory:` and empty paths are rejected.

### Required operator privileges

The command is intended to be run by a trusted operator with direct filesystem
access to the migrated application database. It is not exposed through the
FastAPI application, the MCP server or any frontend route.

### Database readiness requirements

The target database must already be at the verified v1 tenant-ownership
migration version with a matching checksum and intact schema objects. The command
refuses to provision when:

- the database file is missing;
- the database is unmigrated;
- `schema_migrations` does not contain version 1;
- the recorded checksum does not match this build;
- any expected tenant table, index, trigger or foreign key is missing or
  weakened.

The command never runs a migration.

### Idempotency behaviour

Repeating an identical provisioning request succeeds and does not duplicate the
tenant row. The second and later calls report that the tenant already existed
and leave all metadata unchanged.

### Conflict behaviour

Reusing an existing tenant ID with conflicting metadata (for example a different
status) fails safely. Existing tenant metadata, including `created_at`, is never
silently overwritten. Concurrent provisioning attempts are serialized by SQLite
(`BEGIN IMMEDIATE`) and cannot create duplicate or inconsistent records.

### Authentication integration

A verified principal may access tenant-owned resources only when its tenant
identity corresponds to a provisioned tenant. Unknown tenants fail closed: writes
for an unprovisioned tenant raise `UnknownTenantError` ("tenant not
provisioned") and persist nothing. Tenant identity continues to come only from
the verified JWT claim or server-side development configuration; it is never
inferred from client-supplied request data, and `require_tenant` is unchanged.

### Operational safeguards

- Input validation runs before any write.
- The insert runs in an atomic database transaction with rollback on failure.
- Existing uniqueness constraints and tenant triggers are not weakened.
- No production database is touched by the test suite; use temporary
  file-backed SQLite databases for verification.

### Verifying a newly provisioned tenant

```
sqlite3 /path/to/opspilot_app.sqlite "SELECT id, status, created_at FROM tenants WHERE id = 'acme';"
```

Confirm the principal's trusted tenant claim matches the provisioned tenant ID
and that tenant-scoped operations succeed for that tenant.

### What is still not production-ready

- ChromaDB tenant filtering/partitioning is pending.
- BM25 tenant filtering is pending.
- LangGraph checkpoint isolation is pending.
- Frontend organization/tenant management is pending.
- Production migration, deployment and rollback procedures are pending.
