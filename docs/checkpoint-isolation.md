# OpsPilot Checkpoint Isolation

Per-tenant LangGraph checkpoint architecture for Phase 26.5 Stage 3. Every
validated tenant receives its own SQLite checkpoint database, its own managed
`SqliteSaver`, and its own compiled LangGraph investigation graph.

## Architecture

### Per-tenant checkpoint layout

Each tenant's checkpoint database is stored at:

```
{CHECKPOINT_ROOT}/{sha256(tenant_id)}.sqlite
```

The raw tenant ID is **never** used in a filename. SHA-256 produces a fixed-length
hex digest that cannot be reversed to recover the tenant ID. The root directory is
configured via `OPSPILOT_CHECKPOINT_DIR` (default: `data/checkpoints`).

### Components

| Component | File | Responsibility |
|-----------|------|----------------|
| `TenantCheckpointerManager` | `backend/app/agent/tenant_checkpoints.py` | Lazily manages one `SQLiteCheckpointer` per tenant. Thread-safe lazy initialization. `get_checkpointer()`, `close_tenant()`, `close_all()`. |
| `TenantGraphManager` | `backend/app/agent/tenant_graph.py` | Compiles and caches one LangGraph `StateGraph` per tenant, bound to that tenant's managed `SqliteSaver`. Validates tenant lifecycle via `TenantRegistry`. |
| `ThreadOwnershipResolver` | `backend/app/agent/thread_ownership.py` | Resolves a caller-supplied thread ID against the authenticated `TenantContext` using tenant-scoped SQL: `SELECT thread_id FROM investigations WHERE thread_id = ? AND tenant_id = ?`. Fail-closed. |
| `OpsPilotAgent` | `backend/app/agent/agent.py` | Uses `TenantGraphManager` to resolve the correct tenant-specific graph before any checkpoint access. `investigate()` and `resume()` both validate tenant context and thread ownership before invoking the graph. |

### Graph lifecycle

1. `TenantGraphManager.get_graph(tenant, ...)` validates the `TenantContext`
2. Verifies tenant lifecycle eligibility via `TenantRegistry.require_active()` (when a registry is configured)
3. Retrieves the tenant's managed `SqliteSaver` from `TenantCheckpointerManager`
4. Compiles a graph bound to that saver via `build_investigation_graph()`
5. Caches the compiled graph by tenant ID; repeats reuse the cached instance
6. Concurrent calls for the same tenant compile only one graph (double-checked locking)

## Investigation creation path

1. Orchestration service validates `TenantContext` before any agent access
2. Creates the investigation row in the tenant-scoped SQL database (thread ID persisted)
3. Calls `OpsPilotAgent.investigate()` with the verified tenant and thread ID
4. Agent validates tenant context, optionally resolves thread ownership
5. Agent resolves the tenant-specific compiled graph from `TenantGraphManager`
6. Agent builds a fresh invocation-local `InvestigationContext`
7. Agent invokes the graph with the canonical thread ID

## Resume path

1. Agent validates `TenantContext` via `require_tenant_scope()`
2. Agent resolves thread ownership via `ThreadOwnershipResolver.resolve()` — rejected before any graph or checkpoint access
3. Agent obtains the canonical persisted thread ID from the resolver
4. Agent resolves the correct tenant-specific graph and saver
5. Agent constructs a fresh invocation-local `InvestigationContext`
6. Agent resumes using `graph.invoke(Command(resume=payload), ...)`

## Thread ownership validation order

```
require_tenant_scope(tenant)
    → resolver.resolve(thread_id, tenant)     [fail closed: not configured / not found / foreign / ambiguous]
    → TenantGraphManager.get_graph(tenant)     [tenant-specific saver]
    → InvestigationContext(tenant=verified)     [fresh, invocation-local]
    → graph.invoke(...)                         [only after all checks pass]
```

## Application lifecycle

The `TenantGraphManager` is owned by the application lifecycle component:

1. Created through explicit dependency wiring in `InvestigationOrchestrationService`
2. Stored in `app.state.graph_manager` by `main.py`
3. Shutdown closes all tenant graph/saver resources via `close_all()`
4. Graph-cache cleanup and saver shutdown are deterministic (cache cleared first, then checkpointers closed)
5. Partial startup failure does not leak connections (double-checked locking, no partial cache entries)
6. One tenant's close failure does not prevent other tenant savers from closing
7. Repeated shutdown is safe
8. No automatic database creation for unknown tenants (registry check fails closed)
9. Existing file permissions are retained (`restrict_file_permissions` on checkpoint root and DB files)

## Test/evaluation storage injection

Evaluation and unit-test paths use explicitly injected dependencies:

- `InMemoryThreadOwnershipResolver` — for test/evaluation agents without SQL-backed investigations
- `in_memory=True` — uses `InMemorySaver` instead of SQLite
- `TenantCheckpointerManager(root_dir=tmp_path)` — temporary checkpoint directory
- `TenantGraphManager(checkpointer_manager=...)` — temporary graph manager

These dependencies are explicit and isolated — no implicit fallback to the legacy shared saver.

## Existing shared database

The existing shared checkpoint database (`data/opspilot_checkpoints.sqlite` or `OPSPILOT_CHECKPOINT_DB`) remains **untouched**. It is kept available for a later explicit migration/recovery operation. No production graph operation falls back to it.

## Deployment constraint

Single-worker SQLite deployment constraint is preserved. Each tenant's SQLite database is accessed by one process at a time.

---

# Phase 26.5 Stage 4: Shared Checkpoint Migration Tooling

## Migration Tool Overview

The `scripts/checkpoint_migration.py` utility migrates checkpoint threads from the legacy shared checkpoint database to per-tenant checkpoint databases based on trusted SQL ownership from the `investigations` table.

### Key Principles

1. **Source database is never modified** — opened read-only throughout
2. **Trusted ownership only** — thread-to-tenant mapping comes exclusively from `investigations` table
3. **Fail-closed classification** — every thread classified as: `verified`, `ambiguous`, `orphaned`, `invalid_owner`, or `unrecognized_schema`
4. **Quarantine for unresolved** — non-verified threads preserved in isolated quarantine database
5. **Deterministic operation IDs** — SHA-256 of input paths enables idempotent retries
6. **Integrity verification** — row-level hashes verify byte-for-byte fidelity
7. **Rollback support** — manifests enable safe removal of migration artifacts

### Supported Checkpoint Schema

The tool explicitly supports `langgraph-checkpoint-sqlite==3.1.3` with tables:
- `checkpoints` — columns: `thread_id`, `checkpoint_ns`, `checkpoint_id`, `parent_checkpoint_id`, `type`, `checkpoint`, `metadata`
- `writes` — columns: `thread_id`, `checkpoint_ns`, `checkpoint_id`, `task_id`, `task_path`, `idx`, `channel`, `type`, `value`

Unknown tables or schema versions cause immediate abort.

## CLI Usage

### Read-only Inventory (Dry Run)

```bash
python scripts/checkpoint_migration.py \
    --source-db data/opspilot_checkpoints.sqlite \
    --app-db data/opspilot_app.sqlite \
    --checkpoint-dir data/checkpoints \
    [--tenant-registry-db data/tenant_registry.sqlite] \
    [--json]
```

Reports:
- Schema version and table structure
- Total distinct threads, checkpoint records, write records
- Ownership classification counts
- Per-tenant checkpoint counts
- Missing checkpoint threads (investigations with thread_id but no checkpoints)
- Target database paths per tenant
- Quarantine inventory
- Migration eligibility
- Integrity hashes

### Execute Migration

```bash
python scripts/checkpoint_migration.py \
    --source-db data/opspilot_checkpoints.sqlite \
    --app-db data/opspilot_app.sqlite \
    --checkpoint-dir data/checkpoints \
    [--tenant-registry-db data/tenant_registry.sqlite] \
    --execute \
    [--manifest-output path/to/manifest.json] \
    [--json]
```

Creates:
- Per-tenant SQLite databases at `{checkpoint_dir}/{sha256(tenant_id)}.sqlite`
- Quarantine database at `{checkpoint_dir}/quarantine_{op_id[:8]}.sqlite` (if needed)
- Main manifest at `{checkpoint_dir}/migration_manifest_{op_id[:8]}.json`
- Per-tenant manifests at `{tenant_db}.manifest.json` for idempotency

### Verify Resume Compatibility

```bash
python scripts/checkpoint_migration.py \
    --verify data/checkpoints/migration_manifest_abc123.json \
    --checkpoint-dir data/checkpoints \
    [--json]
```

Validates that migrated checkpoints are readable by `SqliteSaver` and have correct structure.

### Rollback Migration

```bash
python scripts/checkpoint_migration.py \
    --rollback data/checkpoints/migration_manifest_abc123.json \
    --checkpoint-dir data/checkpoints \
    [--json]
```

Removes only databases and manifests created by that specific migration operation.

## Ownership Classification

Every distinct checkpoint `thread_id` is classified using the `investigations` table:

| Classification | Criteria | Action |
|----------------|----------|--------|
| `verified` | Exactly one investigation row with valid, active tenant | Migrated to tenant database |
| `ambiguous` | Multiple investigations share same `thread_id` | Quarantined |
| `orphaned` | No investigation row for `thread_id` | Quarantined |
| `invalid_owner` | Investigation found but tenant not in registry (or inactive) | Quarantined |
| `unrecognized_schema` | `investigations` table missing `tenant_id` column | Quarantined, migration aborted |

**Inactive tenants**: Historical checkpoint data is preserved under verified owner but remains inaccessible through runtime authorization (tenant registry check fails closed).

## Migration Process

### Per-tenant Migration (Transactional)

For each verified tenant:
1. Open source database read-only
2. Open/create target database
3. Initialize target schema (identical to source)
4. Copy checkpoint rows for tenant's threads
5. Copy write rows for tenant's threads
6. Commit transaction
7. Verify row counts and integrity hashes match source

### Quarantine Database

Non-verified threads are written to a separate SQLite database:
- `quarantine_threads` — thread_id, classification, reason, counts, operation_id
- `quarantine_checkpoints` — full checkpoint rows
- `quarantine_writes` — full write rows

Never attached to tenant graphs; not accessible through normal application paths.

## Migration Manifest

Machine-readable JSON manifest includes:

- Operation ID (deterministic SHA-256 of source_db|app_db|checkpoint_dir)
- Timestamp, schema versions, package versions
- Source database path and file hash
- App database path and schema version
- Ownership mapping hash
- Target checkpoint root
- Per-tenant plans (target path, thread IDs, counts)
- Migrated thread IDs
- Total checkpoint/write counts
- Quarantined thread inventory
- Verification status
- Per-thread integrity hashes

## Idempotency and Recovery

- **Deterministic operation ID** — Same input paths always produce same operation ID
- **Per-tenant manifests** — Enable detection of previous migration
- **Idempotent retry** — Re-running with same parameters verifies integrity, skips data insertion
- **Conflict detection** — Aborts if target exists from different operation
- **Rollback** — Removes only operation-owned artifacts; preserves unrelated databases

## Resume Compatibility Verification

Post-migration verification confirms:
1. `SqliteSaver` can open each tenant database
2. `list()` and `get_tuple()` return checkpoints for migrated threads
3. Checkpoint structure intact (`v`, `ts`, `id`, `channel_values`, `channel_versions`, `versions_seen`)
4. Metadata preserved (`thread_id`, `namespace`, `step`, `source`, `parents`)
5. Checkpoint IDs and namespaces match source
6. Cross-tenant access rejected before saver access

## Production Execution Requirements

Before running against production data:

1. **Backup** — Snapshot source checkpoint database and app database
2. **Dry run** — Execute inventory mode, review classification counts
3. **Validate** — Confirm verified thread count matches expectations
4. **Quarantine review** — Inspect ambiguous/orphaned/invalid_owner threads
5. **Maintenance window** — Schedule migration during low-traffic period
6. **Monitor** — Watch for integrity verification failures
7. **Verify** — Run `--verify` on manifest post-migration
8. **Cutover** — Update application config to use per-tenant checkpoint directory
9. **Retain** — Keep shared database and manifests for rollback window

## Migration Work Complete

Migration of existing checkpoint records from the shared database to per-tenant databases is implemented in Stage 4. The tooling provides safe, reversible migration with full integrity verification and rollback capability.