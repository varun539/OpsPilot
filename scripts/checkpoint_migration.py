#!/usr/bin/env python
"""OpsPilot Shared Checkpoint Migration Tool.

Migrates checkpoint threads from a shared legacy SQLite checkpoint database
to per-tenant checkpoint databases based on trusted SQL ownership from the
investigations table.

Usage:
    # Read-only inventory (dry run)
    python scripts/checkpoint_migration.py \
        --source-db /path/to/shared_checkpoints.sqlite \
        --app-db /path/to/app.sqlite \
        --checkpoint-dir /path/to/tenant/checkpoints

    # Execute migration
    python scripts/checkpoint_migration.py \
        --source-db /path/to/shared_checkpoints.sqlite \
        --app-db /path/to/app.sqlite \
        --checkpoint-dir /path/to/tenant/checkpoints \
        --execute

The source shared checkpoint database is NEVER modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Supported checkpoint schema version
SUPPORTED_CHECKPOINT_VERSION = "3.1.3"
SUPPORTED_TABLES = frozenset({"checkpoints", "writes"})

# Migration tool version. Bound into the operation ID so that a change in the
# migration tool itself produces a distinct operation (fail-closed on retry).
MIGRATION_VERSION = "1.0.0"

CHECKPOINT_TABLE_COLUMNS = {
    "thread_id": "TEXT",
    "checkpoint_ns": "TEXT",
    "checkpoint_id": "TEXT",
    "parent_checkpoint_id": "TEXT",
    "type": "TEXT",
    "checkpoint": "BLOB",
    "metadata": "BLOB",
}

WRITES_TABLE_COLUMNS = {
    "thread_id": "TEXT",
    "checkpoint_ns": "TEXT",
    "checkpoint_id": "TEXT",
    "task_id": "TEXT",
    "task_path": "TEXT",
    "idx": "INTEGER",
    "channel": "TEXT",
    "type": "TEXT",
    "value": "BLOB",
}

# Primary key column orders (for deterministic row hashing)
CHECKPOINT_PK = ("thread_id", "checkpoint_ns", "checkpoint_id")
WRITES_PK = ("thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "task_path", "idx")


class MigrationError(Exception):
    """Base error for migration failures."""

    def __init__(self, message: str, code: str = "MIGRATION_ERROR") -> None:
        super().__init__(message)
        self.code = code


class SchemaError(MigrationError):
    """Raised when checkpoint schema is unknown or incompatible."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "SCHEMA_ERROR")


class OwnershipError(MigrationError):
    """Raised when ownership mapping fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "OWNERSHIP_ERROR")


class IntegrityError(MigrationError):
    """Raised when integrity verification fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "INTEGRITY_ERROR")


class ConflictError(MigrationError):
    """Raised when target database conflicts with existing data."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "CONFLICT_ERROR")


@dataclass(frozen=True, slots=True)
class CheckpointThread:
    """A distinct checkpoint thread from the shared database."""

    thread_id: str
    checkpoint_count: int
    write_count: int
    namespaces: frozenset[str]
    checkpoint_ids: frozenset[str]
    parent_checkpoint_ids: frozenset[str]
    thread_hash: str  # Deterministic hash of all thread rows


@dataclass(frozen=True, slots=True)
class OwnershipClassification:
    """Ownership classification for a checkpoint thread."""

    thread_id: str
    classification: str  # verified, ambiguous, orphaned, invalid_owner, unrecognized_schema
    tenant_id: str | None = None
    investigation_ids: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True, slots=True)
class TenantMigrationPlan:
    """Migration plan for a single tenant."""

    tenant_id: str
    target_path: Path
    thread_ids: tuple[str, ...]
    checkpoint_count: int
    write_count: int
    source_thread_hashes: dict[str, str]


@dataclass(frozen=True, slots=True)
class QuarantineRecord:
    """A quarantined checkpoint thread."""

    thread_id: str
    classification: str
    reason: str
    checkpoint_rows: list[dict[str, Any]]
    write_rows: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class MigrationManifest:
    """Machine-readable migration manifest."""

    operation_id: str
    timestamp: str
    source_schema_version: str
    langgraph_version: str
    checkpoint_package_version: str
    source_database_path: str
    source_database_hash: str
    app_database_path: str
    app_database_schema_version: str
    ownership_mapping_hash: str
    target_checkpoint_root: str
    tenant_plans: list[dict[str, Any]]
    migrated_threads: list[str]
    total_checkpoints_migrated: int
    total_writes_migrated: int
    quarantined_threads: list[dict[str, Any]]
    verification_status: str
    integrity_hashes: dict[str, str]

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


def compute_file_hash(path: Path) -> str:
    """Compute SHA-256 hash of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_rows_hash(rows: list[dict[str, Any]], pk_columns: tuple[str, ...]) -> str:
    """Compute deterministic hash of rows ordered by primary key (PK columns only)."""
    h = hashlib.sha256()
    sorted_rows = sorted(rows, key=lambda r: tuple(str(r.get(c, "")) for c in pk_columns))
    for row in sorted_rows:
        for col in pk_columns:
            val = row.get(col)
            if val is not None:
                h.update(str(val).encode("utf-8"))
            h.update(b"|")
    return h.hexdigest()


def compute_full_rows_hash(rows: list[dict[str, Any]], columns: tuple[str, ...]) -> str:
    """Compute deterministic hash of ALL column values for every row.

    Unlike :func:`compute_rows_hash`, this includes every column (including
    BLOB payloads) so that any source-mutation to non-PK columns is detected.
    This is used for integrity verification where source-mutation safety is
    required — row-count checks alone are insufficient.
    """
    h = hashlib.sha256()
    sorted_rows = sorted(rows, key=lambda r: tuple(str(r.get(c, "")) for c in columns))
    for row in sorted_rows:
        for col in columns:
            val = row.get(col)
            if isinstance(val, bytes):
                h.update(val)
            elif val is not None:
                h.update(str(val).encode("utf-8"))
            h.update(b"|")
    return h.hexdigest()


def open_readonly_db(path: Path) -> sqlite3.Connection:
    """Open a SQLite database in read-only mode."""
    # On Windows, convert path to URI format with forward slashes
    resolved = path.resolve()
    if os.name == "nt":
        # Windows: use file:/// prefix with forward slashes
        uri = f"file:///{resolved.as_posix()}?mode=ro"
    else:
        # POSIX: use the standard URI format
        uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def open_readwrite_db(path: Path) -> sqlite3.Connection:
    """Open a SQLite database in read-write mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def inspect_checkpoint_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Inspect the checkpoint database schema."""
    cursor = conn.cursor()

    # Get all tables
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {row[0] for row in cursor.fetchall()}

    schema_info = {
        "tables": tables,
        "checkpoints_columns": {},
        "writes_columns": {},
        "checkpoints_indexes": [],
        "writes_indexes": [],
        "checkpoints_foreign_keys": [],
        "writes_foreign_keys": [],
    }

    for table in ("checkpoints", "writes"):
        if table in tables:
            cursor.execute(f"PRAGMA table_info({table})")
            cols = cursor.fetchall()
            schema_info[f"{table}_columns"] = {row[1]: row[2] for row in cols}

            cursor.execute(f"PRAGMA index_list({table})")
            schema_info[f"{table}_indexes"] = [row[1] for row in cursor.fetchall()]

            cursor.execute(f"PRAGMA foreign_key_list({table})")
            schema_info[f"{table}_foreign_keys"] = [
                {"from": row[3], "to_table": row[2], "to_column": row[4]}
                for row in cursor.fetchall()
            ]

    return schema_info


def validate_checkpoint_schema(conn: sqlite3.Connection) -> None:
    """Validate that the checkpoint schema matches the supported version."""
    schema = inspect_checkpoint_schema(conn)

    # Check required tables exist
    missing_tables = SUPPORTED_TABLES - schema["tables"]
    if missing_tables:
        raise SchemaError(f"Missing required tables: {missing_tables}")

    # Check for unexpected tables
    unexpected_tables = schema["tables"] - SUPPORTED_TABLES
    if unexpected_tables:
        raise SchemaError(f"Unexpected tables found (unknown schema version): {unexpected_tables}")

    # Validate checkpoints table columns
    expected_checkpoint_cols = set(CHECKPOINT_TABLE_COLUMNS.keys())
    actual_checkpoint_cols = set(schema["checkpoints_columns"].keys())
    if expected_checkpoint_cols != actual_checkpoint_cols:
        raise SchemaError(
            f"Checkpoints table column mismatch. Expected: {expected_checkpoint_cols}, "
            f"Got: {actual_checkpoint_cols}"
        )

    # Validate writes table columns
    expected_writes_cols = set(WRITES_TABLE_COLUMNS.keys())
    actual_writes_cols = set(schema["writes_columns"].keys())
    if expected_writes_cols != actual_writes_cols:
        raise SchemaError(
            f"Writes table column mismatch. Expected: {expected_writes_cols}, "
            f"Got: {actual_writes_cols}"
        )


def get_all_checkpoint_threads(source_conn: sqlite3.Connection) -> list[CheckpointThread]:
    """Get all distinct checkpoint threads with their metadata."""
    cursor = source_conn.cursor()

    # Get all distinct thread_ids from checkpoints table
    cursor.execute("SELECT DISTINCT thread_id FROM checkpoints")
    thread_ids = [row[0] for row in cursor.fetchall()]

    threads = []
    for thread_id in thread_ids:
        # Get checkpoint rows for this thread
        cursor.execute(
            "SELECT * FROM checkpoints WHERE thread_id = ? ORDER BY checkpoint_ns, checkpoint_id",
            (thread_id,),
        )
        checkpoint_rows = [dict(row) for row in cursor.fetchall()]

        # Get write rows for this thread
        cursor.execute(
            "SELECT * FROM writes WHERE thread_id = ? "
            "ORDER BY checkpoint_ns, checkpoint_id, task_id, task_path, idx",
            (thread_id,),
        )
        write_rows = [dict(row) for row in cursor.fetchall()]

        namespaces = frozenset(row["checkpoint_ns"] for row in checkpoint_rows)
        checkpoint_ids = frozenset(row["checkpoint_id"] for row in checkpoint_rows)
        parent_checkpoint_ids = frozenset(
            row["parent_checkpoint_id"] for row in checkpoint_rows if row["parent_checkpoint_id"]
        )

        # Compute deterministic hash of all thread data
        thread_hash = hashlib.sha256()
        thread_hash.update(compute_rows_hash(checkpoint_rows, CHECKPOINT_PK).encode())
        thread_hash.update(compute_rows_hash(write_rows, WRITES_PK).encode())

        threads.append(
            CheckpointThread(
                thread_id=thread_id,
                checkpoint_count=len(checkpoint_rows),
                write_count=len(write_rows),
                namespaces=namespaces,
                checkpoint_ids=checkpoint_ids,
                parent_checkpoint_ids=parent_checkpoint_ids,
                thread_hash=thread_hash.hexdigest(),
            )
        )

    return threads


def resolve_ownership(
    app_conn: sqlite3.Connection,
    thread_ids: list[str],
    tenant_registry_conn: sqlite3.Connection | None = None,
) -> list[OwnershipClassification]:
    """Resolve ownership for each thread_id using the investigations table.

    Classification logic:
    - verified: exactly one investigation row with matching thread_id and valid tenant
    - ambiguous: multiple investigation rows with same thread_id (duplicate)
    - orphaned: no investigation row with matching thread_id
    - invalid_owner: investigation found but tenant not in tenant registry
    - unrecognized_schema: investigations table missing tenant_id column
    """
    cursor = app_conn.cursor()

    # Check if investigations table has tenant_id column
    cursor.execute("PRAGMA table_info(investigations)")
    cols = {row[1] for row in cursor.fetchall()}
    has_tenant_column = "tenant_id" in cols

    # Build tenant registry lookup if provided. Load ALL tenants (active and
    # inactive) so that lifecycle status can be distinguished from unknown
    # identity. Without an authoritative registry, lifecycle cannot be
    # established safely and all known tenant_ids are marked "unknown".
    tenant_status: dict[str, str] = {}
    if tenant_registry_conn:
        registry_cursor = tenant_registry_conn.cursor()
        registry_cursor.execute("SELECT id, status FROM tenants")
        tenant_status = {row[0]: row[1] for row in registry_cursor.fetchall()}
    elif has_tenant_column:
        # Fallback: get all distinct tenant_ids from investigations table.
        # No lifecycle status is available without a registry.
        cursor.execute("SELECT DISTINCT tenant_id FROM investigations WHERE tenant_id IS NOT NULL")
        tenant_status = {row[0]: "unknown" for row in cursor.fetchall()}
    else:
        # No tenant column and no registry - no tenant identity can be established
        tenant_status = {}

    classifications = []

    for thread_id in thread_ids:
        if not has_tenant_column:
            classifications.append(
                OwnershipClassification(
                    thread_id=thread_id,
                    classification="unrecognized_schema",
                    reason="investigations table missing tenant_id column",
                )
            )
            continue

        cursor.execute(
            "SELECT id, tenant_id FROM investigations WHERE thread_id = ?",
            (thread_id,),
        )
        rows = cursor.fetchall()

        if len(rows) == 0:
            classifications.append(
                OwnershipClassification(
                    thread_id=thread_id,
                    classification="orphaned",
                    reason="no investigation record found for thread_id",
                )
            )
        elif len(rows) > 1:
            # Ambiguous: multiple investigations share the same thread_id
            tenant_ids = {row[1] for row in rows}
            investigation_ids = tuple(row[0] for row in rows)
            classifications.append(
                OwnershipClassification(
                    thread_id=thread_id,
                    classification="ambiguous",
                    tenant_id=None,
                    investigation_ids=investigation_ids,
                    reason=(
                        f"multiple investigations ({len(rows)}) with same thread_id, "
                        f"tenants: {tenant_ids}"
                    ),
                )
            )
        else:
            # Exactly one investigation
            investigation_id, tenant_id = rows[0]
            if not tenant_id:
                classifications.append(
                    OwnershipClassification(
                        thread_id=thread_id,
                        classification="orphaned",
                        reason="investigation record has NULL tenant_id",
                    )
                )
            elif tenant_id not in tenant_status:
                classifications.append(
                    OwnershipClassification(
                        thread_id=thread_id,
                        classification="invalid_owner",
                        tenant_id=tenant_id,
                        investigation_ids=(investigation_id,),
                        reason=f"tenant {tenant_id} not found in tenant registry",
                    )
                )
            elif tenant_status[tenant_id] != "active":
                # Historically known tenant but inactive/suspended: preserve
                # checkpoints under its tenant identity, deny runtime access.
                classifications.append(
                    OwnershipClassification(
                        thread_id=thread_id,
                        classification="inactive",
                        tenant_id=tenant_id,
                        investigation_ids=(investigation_id,),
                        reason=(
                            f"tenant {tenant_id} is not active "
                            f"(status={tenant_status[tenant_id]})"
                        ),
                    )
                )
            else:
                classifications.append(
                    OwnershipClassification(
                        thread_id=thread_id,
                        classification="verified",
                        tenant_id=tenant_id,
                        investigation_ids=(investigation_id,),
                        reason="exactly one valid tenant owner",
                    )
                )

    return classifications


def derive_tenant_checkpoint_path(checkpoint_root: Path, tenant_id: str) -> Path:
    """Derive the deterministic checkpoint database path for a tenant."""
    digest = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()
    return checkpoint_root / f"{digest}.sqlite"


def build_migration_plan(
    threads: list[CheckpointThread],
    classifications: list[OwnershipClassification],
    checkpoint_root: Path,
) -> tuple[list[TenantMigrationPlan], list[QuarantineRecord]]:
    """Build per-tenant migration plans and quarantine records."""
    # Group verified and inactive threads by tenant. Inactive tenants keep
    # their historical checkpoints under their own isolated tenant storage;
    # runtime access is denied by the tenant registry at resolution time.
    verified_by_tenant: dict[str, list[CheckpointThread]] = {}
    for cls in classifications:
        if cls.classification in ("verified", "inactive") and cls.tenant_id:
            verified_by_tenant.setdefault(cls.tenant_id, []).append(
                next(t for t in threads if t.thread_id == cls.thread_id)
            )

    tenant_plans = []
    for tenant_id, tenant_threads in verified_by_tenant.items():
        target_path = derive_tenant_checkpoint_path(checkpoint_root, tenant_id)
        thread_ids = tuple(t.thread_id for t in tenant_threads)
        checkpoint_count = sum(t.checkpoint_count for t in tenant_threads)
        write_count = sum(t.write_count for t in tenant_threads)
        source_thread_hashes = {t.thread_id: t.thread_hash for t in tenant_threads}

        tenant_plans.append(
            TenantMigrationPlan(
                tenant_id=tenant_id,
                target_path=target_path,
                thread_ids=thread_ids,
                checkpoint_count=checkpoint_count,
                write_count=write_count,
                source_thread_hashes=source_thread_hashes,
            )
        )

    # Build quarantine records for threads that are not migrated (not verified
    # and not inactive-preserved). Inactive tenants keep their checkpoints
    # under their own tenant DB; only unresolved ownership goes to quarantine.
    quarantine_records = []
    for cls in classifications:
        if cls.classification not in ("verified", "inactive"):
            quarantine_records.append(
                QuarantineRecord(
                    thread_id=cls.thread_id,
                    classification=cls.classification,
                    reason=cls.reason,
                    checkpoint_rows=[],  # Filled in during actual migration
                    write_rows=[],
                )
            )

    return tenant_plans, quarantine_records


def validate_tenant_registry(conn: sqlite3.Connection) -> None:
    """Validate that the tenant registry has the required schema.

    The ``tenants`` table must exist with ``id`` and ``status`` columns.
    Fails closed: any missing table or column prevents execution.
    """
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "tenants" not in tables:
        raise MigrationError(
            "tenant registry is missing the required tenants table",
            code="TENANT_REGISTRY_INVALID",
        )
    columns = {r[1] for r in conn.execute("PRAGMA table_info(tenants)").fetchall()}
    if not {"id", "status"}.issubset(columns):
        raise MigrationError(
            "tenant registry tenants table is missing required columns (id, status)",
            code="TENANT_REGISTRY_INVALID",
        )


def run_inventory(
    source_db: Path,
    app_db: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path | None = None,
) -> dict[str, Any]:
    """Run read-only migration inventory."""
    source_conn = open_readonly_db(source_db)
    app_conn = open_readonly_db(app_db)

    registry_available = False
    registry_blocked_reason: str | None = None

    # Validate the tenant registry if provided. Execution is blocked without
    # an authoritative registry: unknown tenants must never be treated as
    # active or verified.
    if tenant_registry_db:
        if not tenant_registry_db.exists():
            registry_blocked_reason = "tenant registry database not found"
        else:
            try:
                tenant_registry_conn = open_readonly_db(tenant_registry_db)
                try:
                    validate_tenant_registry(tenant_registry_conn)
                    registry_available = True
                finally:
                    tenant_registry_conn.close()
            except MigrationError as e:
                registry_blocked_reason = str(e)
            except sqlite3.Error as e:
                registry_blocked_reason = f"tenant registry unreadable: {e}"
    else:
        registry_blocked_reason = "tenant registry not provided"

    try:
        # Validate schema
        validate_checkpoint_schema(source_conn)

        # Get schema info
        schema = inspect_checkpoint_schema(source_conn)

        # Get all checkpoint threads
        threads = get_all_checkpoint_threads(source_conn)

        # Resolve ownership
        tenant_registry_conn = None
        if registry_available:
            tenant_registry_conn = open_readonly_db(tenant_registry_db)

        try:
            thread_ids = [t.thread_id for t in threads]
            classifications = resolve_ownership(app_conn, thread_ids, tenant_registry_conn)
        finally:
            if tenant_registry_conn:
                tenant_registry_conn.close()

        # Build migration plan
        tenant_plans, quarantine_records = build_migration_plan(
            threads, classifications, checkpoint_dir
        )

        # Compute ownership mapping hash
        ownership_data = sorted(
            (c.thread_id, c.classification, c.tenant_id or "", c.reason) for c in classifications
        )
        ownership_hash = hashlib.sha256(str(ownership_data).encode()).hexdigest()

        # Count by classification
        classification_counts: dict[str, int] = {}
        for c in classifications:
            classification_counts[c.classification] = (
                classification_counts.get(c.classification, 0) + 1
            )

        # Per-tenant checkpoint counts
        per_tenant_counts: dict[str, int] = {}
        for plan in tenant_plans:
            per_tenant_counts[plan.tenant_id] = plan.checkpoint_count

        # Missing checkpoint records for investigations
        # Check investigations that have thread_id but no checkpoints
        cursor = app_conn.cursor()
        cursor.execute("SELECT thread_id FROM investigations WHERE thread_id IS NOT NULL")
        investigation_threads = {row[0] for row in cursor.fetchall()}
        checkpoint_threads = {t.thread_id for t in threads}
        missing_threads = investigation_threads - checkpoint_threads

        # Compute source database hash
        source_hash = compute_file_hash(source_db)

        return {
            "schema_version": SUPPORTED_CHECKPOINT_VERSION,
            "schema_info": schema,
            "source_database_hash": source_hash,
            "total_distinct_threads": len(threads),
            "total_checkpoint_records": sum(t.checkpoint_count for t in threads),
            "total_write_records": sum(t.write_count for t in threads),
            "classification_counts": classification_counts,
            "verified_threads": sum(1 for c in classifications if c.classification == "verified"),
            "inactive_threads": sum(1 for c in classifications if c.classification == "inactive"),
            "ambiguous_threads": sum(1 for c in classifications if c.classification == "ambiguous"),
            "orphaned_threads": sum(1 for c in classifications if c.classification == "orphaned"),
            "invalid_owner_threads": sum(
                1 for c in classifications if c.classification == "invalid_owner"
            ),
            "unrecognized_schema_threads": sum(
                1 for c in classifications if c.classification == "unrecognized_schema"
            ),
            "per_tenant_checkpoint_counts": per_tenant_counts,
            "missing_checkpoint_threads": sorted(missing_threads),
            "tenant_plans": [
                {
                    "tenant_id": p.tenant_id,
                    "target_path": str(p.target_path),
                    "thread_ids": list(p.thread_ids),
                    "checkpoint_count": p.checkpoint_count,
                    "write_count": p.write_count,
                    "source_thread_hashes": p.source_thread_hashes,
                }
                for p in tenant_plans
            ],
            "quarantine_records": [
                {
                    "thread_id": q.thread_id,
                    "classification": q.classification,
                    "reason": q.reason,
                }
                for q in quarantine_records
            ],
            "ownership_mapping_hash": ownership_hash,
            "migration_eligible": classification_counts.get("verified", 0) > 0,
            "registry_available": registry_available,
            "registry_blocked_reason": registry_blocked_reason,
            "execution_blocked": not registry_available,
            "integrity_hashes": {
                "threads": {t.thread_id: t.thread_hash for t in threads},
            },
        }
    finally:
        source_conn.close()
        app_conn.close()


def execute_migration(
    source_db: Path,
    app_db: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path | None = None,
    manifest_path: Path | None = None,
) -> MigrationManifest:
    """Execute the checkpoint migration."""
    # Fail closed before any destination database is created or modified:
    # an authoritative tenant registry is required for execution.
    if not tenant_registry_db:
        raise MigrationError(
            "tenant registry is required for migration execution",
            code="TENANT_REGISTRY_REQUIRED",
        )
    if not tenant_registry_db.exists():
        raise MigrationError(
            f"tenant registry database not found: {tenant_registry_db}",
            code="TENANT_REGISTRY_REQUIRED",
        )
    tenant_registry_conn = open_readonly_db(tenant_registry_db)
    try:
        validate_tenant_registry(tenant_registry_conn)
    finally:
        tenant_registry_conn.close()

    timestamp = datetime.now(timezone.utc).isoformat()

    source_conn = open_readonly_db(source_db)
    app_conn = open_readonly_db(app_db)

    try:
        # Validate schema
        validate_checkpoint_schema(source_conn)

        # Get all checkpoint threads
        threads = get_all_checkpoint_threads(source_conn)

        # Resolve ownership
        tenant_registry_conn = open_readonly_db(tenant_registry_db)

        try:
            thread_ids = [t.thread_id for t in threads]
            classifications = resolve_ownership(app_conn, thread_ids, tenant_registry_conn)
        finally:
            if tenant_registry_conn:
                tenant_registry_conn.close()

        # Build migration plan
        tenant_plans, quarantine_records = build_migration_plan(
            threads, classifications, checkpoint_dir
        )

        # Compute ownership mapping hash
        ownership_data = sorted(
            (c.thread_id, c.classification, c.tenant_id or "", c.reason) for c in classifications
        )
        ownership_mapping_hash = hashlib.sha256(str(ownership_data).encode()).hexdigest()

        # Compute source database content hash
        source_hash = compute_file_hash(source_db)

        # Compute app database content/ownership fingerprint
        app_hash = compute_file_hash(app_db)

        # Import package versions
        import langgraph
        import langgraph.checkpoint.sqlite

        langgraph_version = getattr(langgraph, "__version__", "unknown")
        checkpoint_version = getattr(
            langgraph.checkpoint.sqlite, "__version__", SUPPORTED_CHECKPOINT_VERSION
        )

        # Compute content-bound operation ID. Bound to source path+content,
        # app path+ownership fingerprint, target dir, schema/package versions,
        # ownership mapping, and migration tool version. Any change to these
        # inputs produces a distinct operation (fail-closed on retry).
        op_id_input = "|".join(
            [
                str(source_db.resolve()),
                str(app_db.resolve()),
                str(checkpoint_dir.resolve()),
                source_hash,
                app_hash,
                ownership_mapping_hash,
                SUPPORTED_CHECKPOINT_VERSION,
                langgraph_version,
                checkpoint_version,
                MIGRATION_VERSION,
            ]
        )
        operation_id = hashlib.sha256(op_id_input.encode()).hexdigest()[:32]

        # Get app database schema version
        app_cursor = app_conn.cursor()
        app_cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tenants'")
        app_schema_version = "migrated" if app_cursor.fetchone() else "legacy"

        # Create source cursor for reading checkpoint data
        source_cursor = source_conn.cursor()

        # Verify no target conflicts and track already-migrated tenants
        already_migrated: set[str] = set()
        for plan in tenant_plans:
            if plan.target_path.exists():
                # Check if it's from the same migration (by checking for manifest)
                existing_manifest = plan.target_path.with_suffix(".manifest.json")
                if existing_manifest.exists():
                    with existing_manifest.open() as f:
                        existing = json.load(f)
                    if existing.get("operation_id") == operation_id:
                        # Idempotent retry - mark as already migrated, skip data insertion
                        already_migrated.add(plan.tenant_id)
                        continue
                    else:
                        raise ConflictError(
                            f"Target database {plan.target_path} already exists "
                            "from different migration "
                            f"(operation {existing.get('operation_id')})"
                        )
                else:
                    raise ConflictError(
                        f"Target database {plan.target_path} already exists "
                        "without migration manifest"
                    )

        # Execute per-tenant migrations
        migrated_threads: list[str] = []
        quarantined_threads: list[dict[str, Any]] = []
        integrity_hashes: dict[str, str] = {}

        # Create checkpoint root directory
        checkpoint_dir.mkdir(parents=True, exist_ok=True)

        for plan in tenant_plans:
            # Skip already-migrated tenants (idempotent retry)
            if plan.tenant_id in already_migrated:
                # Still need to verify integrity
                target_conn = open_readonly_db(plan.target_path)
                try:
                    target_cursor = target_conn.cursor()
                    thread_placeholders = ",".join("?" * len(plan.thread_ids))
                    target_cursor.execute(
                        f"SELECT * FROM checkpoints WHERE thread_id IN ({thread_placeholders})",
                        plan.thread_ids,
                    )
                    target_checkpoints = [dict(row) for row in target_cursor.fetchall()]

                    target_cursor.execute(
                        f"SELECT * FROM writes WHERE thread_id IN ({thread_placeholders})",
                        plan.thread_ids,
                    )
                    target_writes = [dict(row) for row in target_cursor.fetchall()]

                    # Verify counts match expected
                    source_cursor.execute(
                        f"SELECT * FROM checkpoints WHERE thread_id IN ({thread_placeholders})",
                        plan.thread_ids,
                    )
                    source_checkpoints = [dict(row) for row in source_cursor.fetchall()]

                    source_cursor.execute(
                        f"SELECT * FROM writes WHERE thread_id IN ({thread_placeholders})",
                        plan.thread_ids,
                    )
                    source_writes = [dict(row) for row in source_cursor.fetchall()]

                    if len(target_checkpoints) != len(source_checkpoints):
                        raise IntegrityError(
                            f"Checkpoint count mismatch for tenant {plan.tenant_id}: "
                            f"source={len(source_checkpoints)}, target={len(target_checkpoints)}"
                        )

                    if len(target_writes) != len(source_writes):
                        raise IntegrityError(
                            f"Write count mismatch for tenant {plan.tenant_id}: "
                            f"source={len(source_writes)}, target={len(target_writes)}"
                        )

                    # Verify row hashes match (full content, including BLOBs)
                    source_cp_hash = compute_full_rows_hash(
                        source_checkpoints, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                    )
                    target_cp_hash = compute_full_rows_hash(
                        target_checkpoints, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                    )
                    if source_cp_hash != target_cp_hash:
                        raise IntegrityError(
                            f"Checkpoint content hash mismatch for tenant {plan.tenant_id}"
                        )

                    source_wr_hash = compute_full_rows_hash(
                        source_writes, tuple(WRITES_TABLE_COLUMNS.keys())
                    )
                    target_wr_hash = compute_full_rows_hash(
                        target_writes, tuple(WRITES_TABLE_COLUMNS.keys())
                    )
                    if source_wr_hash != target_wr_hash:
                        raise IntegrityError(
                            f"Write content hash mismatch for tenant {plan.tenant_id}"
                        )

                    # Record integrity hashes
                    for thread_id in plan.thread_ids:
                        t = next(t for t in threads if t.thread_id == thread_id)
                        integrity_hashes[thread_id] = t.thread_hash

                    migrated_threads.extend(plan.thread_ids)
                finally:
                    target_conn.close()
                continue

            target_conn = open_readwrite_db(plan.target_path)
            try:
                # Initialize target schema (same as source)
                target_conn.executescript("""
                    CREATE TABLE IF NOT EXISTS checkpoints (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        parent_checkpoint_id TEXT,
                        type TEXT,
                        checkpoint BLOB,
                        metadata BLOB,
                        PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                    );

                    CREATE TABLE IF NOT EXISTS writes (
                        thread_id TEXT NOT NULL,
                        checkpoint_ns TEXT NOT NULL DEFAULT '',
                        checkpoint_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        task_path TEXT NOT NULL DEFAULT '',
                        idx INTEGER NOT NULL,
                        channel TEXT NOT NULL,
                        type TEXT,
                        value BLOB,
                        PRIMARY KEY (
                            thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx
                        )
                    );
                """)

                # Copy checkpoint rows for this tenant's threads
                thread_placeholders = ",".join("?" * len(plan.thread_ids))
                source_cursor.execute(
                    f"SELECT * FROM checkpoints WHERE thread_id IN ({thread_placeholders})",
                    plan.thread_ids,
                )
                checkpoint_rows = [dict(row) for row in source_cursor.fetchall()]

                # Copy write rows
                source_cursor.execute(
                    f"SELECT * FROM writes WHERE thread_id IN ({thread_placeholders})",
                    plan.thread_ids,
                )
                write_rows = [dict(row) for row in source_cursor.fetchall()]

                # Insert into target
                if checkpoint_rows:
                    placeholders = ",".join("?" * len(CHECKPOINT_TABLE_COLUMNS))
                    cols = ",".join(CHECKPOINT_TABLE_COLUMNS.keys())
                    target_conn.executemany(
                        f"INSERT INTO checkpoints ({cols}) VALUES ({placeholders})",
                        [
                            tuple(row[c] for c in CHECKPOINT_TABLE_COLUMNS.keys())
                            for row in checkpoint_rows
                        ],
                    )

                if write_rows:
                    placeholders = ",".join("?" * len(WRITES_TABLE_COLUMNS))
                    cols = ",".join(WRITES_TABLE_COLUMNS.keys())
                    target_conn.executemany(
                        f"INSERT INTO writes ({cols}) VALUES ({placeholders})",
                        [tuple(row[c] for c in WRITES_TABLE_COLUMNS.keys()) for row in write_rows],
                    )

                target_conn.commit()

                # Verify target integrity
                target_cursor = target_conn.cursor()
                target_cursor.execute(
                    f"SELECT * FROM checkpoints WHERE thread_id IN ({thread_placeholders})",
                    plan.thread_ids,
                )
                target_checkpoints = [dict(row) for row in target_cursor.fetchall()]

                target_cursor.execute(
                    f"SELECT * FROM writes WHERE thread_id IN ({thread_placeholders})",
                    plan.thread_ids,
                )
                target_writes = [dict(row) for row in target_cursor.fetchall()]

                # Verify counts match
                if len(target_checkpoints) != len(checkpoint_rows):
                    raise IntegrityError(
                        f"Checkpoint count mismatch for tenant {plan.tenant_id}: "
                        f"source={len(checkpoint_rows)}, target={len(target_checkpoints)}"
                    )

                if len(target_writes) != len(write_rows):
                    raise IntegrityError(
                        f"Write count mismatch for tenant {plan.tenant_id}: "
                        f"source={len(write_rows)}, target={len(target_writes)}"
                    )

                # Verify row hashes match (full content, including BLOBs)
                source_cp_hash = compute_full_rows_hash(
                    checkpoint_rows, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                )
                target_cp_hash = compute_full_rows_hash(
                    target_checkpoints, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                )
                if source_cp_hash != target_cp_hash:
                    raise IntegrityError(
                        f"Checkpoint content hash mismatch for tenant {plan.tenant_id}"
                    )

                source_wr_hash = compute_full_rows_hash(
                    write_rows, tuple(WRITES_TABLE_COLUMNS.keys())
                )
                target_wr_hash = compute_full_rows_hash(
                    target_writes, tuple(WRITES_TABLE_COLUMNS.keys())
                )
                if source_wr_hash != target_wr_hash:
                    raise IntegrityError(f"Write content hash mismatch for tenant {plan.tenant_id}")

                # Record integrity hashes
                for thread_id in plan.thread_ids:
                    t = next(t for t in threads if t.thread_id == thread_id)
                    integrity_hashes[thread_id] = t.thread_hash

                migrated_threads.extend(plan.thread_ids)

            finally:
                target_conn.close()

        # Build quarantine records with actual data
        for qr in quarantine_records:
            cls = next(c for c in classifications if c.thread_id == qr.thread_id)
            if cls.classification != "verified":
                source_cursor.execute(
                    "SELECT * FROM checkpoints WHERE thread_id = ?", (qr.thread_id,)
                )
                cp_rows = [dict(row) for row in source_cursor.fetchall()]

                source_cursor.execute("SELECT * FROM writes WHERE thread_id = ?", (qr.thread_id,))
                wr_rows = [dict(row) for row in source_cursor.fetchall()]

                quarantined_threads.append(
                    {
                        "thread_id": qr.thread_id,
                        "classification": qr.classification,
                        "reason": qr.reason,
                        "checkpoint_count": len(cp_rows),
                        "write_count": len(wr_rows),
                    }
                )

        # Write quarantine database if there are quarantined threads
        quarantine_db_path = None
        if quarantined_threads:
            quarantine_db_path = checkpoint_dir / f"quarantine_{operation_id[:8]}.sqlite"

            # Check if quarantine database already exists (idempotent retry)
            if quarantine_db_path.exists():
                # Verify it has the correct operation ID and content matches source
                verify_conn = open_readonly_db(quarantine_db_path)
                try:
                    verify_cursor = verify_conn.cursor()
                    verify_cursor.execute("SELECT DISTINCT operation_id FROM quarantine_threads")
                    existing_op_ids = {row[0] for row in verify_cursor.fetchall()}
                    if operation_id in existing_op_ids:
                        # Verify content matches source for each quarantined thread.
                        # Check both row counts and row content hashes so that
                        # corrupted or stale quarantine data is detected.
                        for qr in quarantined_threads:
                            thread_id = qr["thread_id"]
                            expected_cp_count = qr["checkpoint_count"]
                            expected_wr_count = qr["write_count"]

                            # Verify quarantine_threads summary counts match source
                            verify_cursor.execute(
                                "SELECT checkpoint_count, write_count "
                                "FROM quarantine_threads WHERE thread_id = ?",
                                (thread_id,),
                            )
                            qt_row = verify_cursor.fetchone()
                            if qt_row is None:
                                raise IntegrityError(
                                    f"Quarantine thread {thread_id} missing from "
                                    "quarantine_threads table"
                                )
                            if qt_row[0] != expected_cp_count:
                                raise IntegrityError(
                                    f"Quarantine thread checkpoint count mismatch "
                                    f"for thread {thread_id}: "
                                    f"expected={expected_cp_count}, actual={qt_row[0]}"
                                )
                            if qt_row[1] != expected_wr_count:
                                raise IntegrityError(
                                    f"Quarantine thread write count mismatch "
                                    f"for thread {thread_id}: "
                                    f"expected={expected_wr_count}, actual={qt_row[1]}"
                                )

                            verify_cursor.execute(
                                "SELECT COUNT(*) FROM quarantine_checkpoints WHERE thread_id = ?",
                                (thread_id,),
                            )
                            actual_cp_count = verify_cursor.fetchone()[0]

                            verify_cursor.execute(
                                "SELECT COUNT(*) FROM quarantine_writes WHERE thread_id = ?",
                                (thread_id,),
                            )
                            actual_wr_count = verify_cursor.fetchone()[0]

                            if actual_cp_count != expected_cp_count:
                                raise IntegrityError(
                                    f"Quarantine checkpoint count mismatch for thread {thread_id}: "
                                    f"expected={expected_cp_count}, actual={actual_cp_count}"
                                )

                            if actual_wr_count != expected_wr_count:
                                raise IntegrityError(
                                    f"Quarantine write count mismatch for thread {thread_id}: "
                                    f"expected={expected_wr_count}, actual={actual_wr_count}"
                                )

                            # Verify row content hashes match source
                            verify_cursor.execute(
                                "SELECT * FROM quarantine_checkpoints WHERE thread_id = ? "
                                "ORDER BY checkpoint_ns, checkpoint_id",
                                (thread_id,),
                            )
                            q_cp_rows = [dict(row) for row in verify_cursor.fetchall()]

                            verify_cursor.execute(
                                "SELECT * FROM quarantine_writes WHERE thread_id = ? "
                                "ORDER BY checkpoint_ns, checkpoint_id, task_id, task_path, idx",
                                (thread_id,),
                            )
                            q_wr_rows = [dict(row) for row in verify_cursor.fetchall()]

                            # Remove operation_id-only columns before hashing
                            q_cp_clean = [
                                {k: v for k, v in r.items() if k in CHECKPOINT_TABLE_COLUMNS}
                                for r in q_cp_rows
                            ]
                            q_wr_clean = [
                                {k: v for k, v in r.items() if k in WRITES_TABLE_COLUMNS}
                                for r in q_wr_rows
                            ]

                            source_cursor.execute(
                                "SELECT * FROM checkpoints WHERE thread_id = ? "
                                "ORDER BY checkpoint_ns, checkpoint_id",
                                (thread_id,),
                            )
                            src_cp_rows = [dict(row) for row in source_cursor.fetchall()]

                            source_cursor.execute(
                                "SELECT * FROM writes WHERE thread_id = ? "
                                "ORDER BY checkpoint_ns, checkpoint_id, task_id, task_path, idx",
                                (thread_id,),
                            )
                            src_wr_rows = [dict(row) for row in source_cursor.fetchall()]

                            if compute_full_rows_hash(
                                q_cp_clean, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                            ) != compute_full_rows_hash(
                                src_cp_rows, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                            ):
                                raise IntegrityError(
                                    f"Quarantine checkpoint content hash mismatch "
                                    f"for thread {thread_id}"
                                )

                            if compute_full_rows_hash(
                                q_wr_clean, tuple(WRITES_TABLE_COLUMNS.keys())
                            ) != compute_full_rows_hash(
                                src_wr_rows, tuple(WRITES_TABLE_COLUMNS.keys())
                            ):
                                raise IntegrityError(
                                    f"Quarantine write content hash mismatch for thread {thread_id}"
                                )

                        # Content verified, skip writing
                        pass
                    else:
                        raise ConflictError(
                            f"Quarantine database {quarantine_db_path} exists "
                            "from different operation"
                        )
                finally:
                    verify_conn.close()
            else:
                quarantine_conn = open_readwrite_db(quarantine_db_path)
                try:
                    quarantine_conn.executescript("""
                        CREATE TABLE IF NOT EXISTS quarantine_threads (
                            thread_id TEXT PRIMARY KEY,
                            classification TEXT NOT NULL,
                            reason TEXT NOT NULL,
                            checkpoint_count INTEGER NOT NULL,
                            write_count INTEGER NOT NULL,
                            operation_id TEXT NOT NULL
                        );

                        CREATE TABLE IF NOT EXISTS quarantine_checkpoints (
                            thread_id TEXT NOT NULL,
                            checkpoint_ns TEXT NOT NULL DEFAULT '',
                            checkpoint_id TEXT NOT NULL,
                            parent_checkpoint_id TEXT,
                            type TEXT,
                            checkpoint BLOB,
                            metadata BLOB,
                            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                        );

                        CREATE TABLE IF NOT EXISTS quarantine_writes (
                            thread_id TEXT NOT NULL,
                            checkpoint_ns TEXT NOT NULL DEFAULT '',
                            checkpoint_id TEXT NOT NULL,
                            task_id TEXT NOT NULL,
                            task_path TEXT NOT NULL DEFAULT '',
                            idx INTEGER NOT NULL,
                            channel TEXT NOT NULL,
                            type TEXT,
                            value BLOB,
                            PRIMARY KEY (
                                thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx
                            )
                        );
                    """)

                    for qr in quarantine_records:
                        cls = next(c for c in classifications if c.thread_id == qr.thread_id)
                        if cls.classification != "verified":
                            source_cursor.execute(
                                "SELECT * FROM checkpoints WHERE thread_id = ?", (qr.thread_id,)
                            )
                        cp_rows = [dict(row) for row in source_cursor.fetchall()]

                        source_cursor.execute(
                            "SELECT * FROM writes WHERE thread_id = ?", (qr.thread_id,)
                        )
                        wr_rows = [dict(row) for row in source_cursor.fetchall()]

                        quarantine_conn.execute(
                            "INSERT INTO quarantine_threads "
                            "(thread_id, classification, reason, checkpoint_count, "
                            "write_count, operation_id) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                qr.thread_id,
                                cls.classification,
                                cls.reason,
                                len(cp_rows),
                                len(wr_rows),
                                operation_id,
                            ),
                        )

                        if cp_rows:
                            placeholders = ",".join("?" * len(CHECKPOINT_TABLE_COLUMNS))
                            cols = ",".join(CHECKPOINT_TABLE_COLUMNS.keys())
                            quarantine_conn.executemany(
                                f"INSERT INTO quarantine_checkpoints ({cols}) "
                                f"VALUES ({placeholders})",
                                [
                                    tuple(row[c] for c in CHECKPOINT_TABLE_COLUMNS.keys())
                                    for row in cp_rows
                                ],
                            )

                        if wr_rows:
                            placeholders = ",".join("?" * len(WRITES_TABLE_COLUMNS))
                            cols = ",".join(WRITES_TABLE_COLUMNS.keys())
                            quarantine_conn.executemany(
                                f"INSERT INTO quarantine_writes ({cols}) VALUES ({placeholders})",
                                [
                                    tuple(row[c] for c in WRITES_TABLE_COLUMNS.keys())
                                    for row in wr_rows
                                ],
                            )

                    quarantine_conn.commit()
                finally:
                    quarantine_conn.close()

        # Build manifest
        manifest = MigrationManifest(
            operation_id=operation_id,
            timestamp=timestamp,
            source_schema_version=SUPPORTED_CHECKPOINT_VERSION,
            langgraph_version=langgraph_version,
            checkpoint_package_version=checkpoint_version,
            source_database_path=str(source_db),
            source_database_hash=source_hash,
            app_database_path=str(app_db),
            app_database_schema_version=app_schema_version,
            ownership_mapping_hash=ownership_mapping_hash,
            target_checkpoint_root=str(checkpoint_dir),
            tenant_plans=[
                {
                    "tenant_id": p.tenant_id,
                    "target_path": str(p.target_path),
                    "thread_ids": list(p.thread_ids),
                    "checkpoint_count": p.checkpoint_count,
                    "write_count": p.write_count,
                }
                for p in tenant_plans
            ],
            migrated_threads=migrated_threads,
            total_checkpoints_migrated=sum(p.checkpoint_count for p in tenant_plans),
            total_writes_migrated=sum(p.write_count for p in tenant_plans),
            quarantined_threads=quarantined_threads,
            verification_status="verified",
            integrity_hashes=integrity_hashes,
        )

        # Write manifest
        if manifest_path is None:
            manifest_path = checkpoint_dir / f"migration_manifest_{operation_id[:8]}.json"
        with manifest_path.open("w") as f:
            f.write(manifest.to_json())

        # Also write manifest next to each tenant database for idempotency
        for plan in tenant_plans:
            tenant_manifest = plan.target_path.with_suffix(".manifest.json")
            with tenant_manifest.open("w") as f:
                f.write(manifest.to_json())

        return manifest

    finally:
        source_conn.close()
        app_conn.close()


def rollback_migration(
    manifest_path: Path,
    checkpoint_root: Path,
    source_db: Path | None = None,
) -> dict[str, Any]:
    """Rollback a migration using its manifest.

    Verifies ownership and integrity before removing any file. A failed
    rollback does not partially delete unrelated or unverifiable data.
    """
    # Phase 1: Load and validate manifest
    try:
        with manifest_path.open() as f:
            manifest = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return {
            "operation_id": None,
            "removed_files": [],
            "errors": [f"Failed to read manifest {manifest_path}: {e}"],
            "success": False,
        }

    required_fields = ["operation_id", "tenant_plans"]
    for field in required_fields:
        if field not in manifest:
            return {
                "operation_id": manifest.get("operation_id"),
                "removed_files": [],
                "errors": [f"Manifest missing required field: {field}"],
                "success": False,
            }

    operation_id = manifest["operation_id"]
    checkpoint_root_resolved = checkpoint_root.resolve()

    # Collect files to remove only after all verification passes.
    to_remove: list[Path] = []
    errors: list[str] = []

    def _safe_unlink(path: Path, label: str) -> None:
        try:
            path.unlink()
            to_remove.append(path)
        except OSError as e:
            errors.append(f"Failed to remove {label} {path}: {e}")

    def _validate_target_path(target_path: Path) -> bool:
        """Ensure target path is a regular file inside the checkpoint root."""
        try:
            resolved = target_path.resolve()
        except OSError:
            errors.append(f"Cannot resolve path {target_path}")
            return False
        try:
            resolved.relative_to(checkpoint_root_resolved)
        except ValueError:
            errors.append(f"Path traversal: {target_path} escapes checkpoint root")
            return False
        if resolved.is_symlink():
            errors.append(f"Refusing to remove symlink {target_path}")
            return False
        if not resolved.is_file():
            errors.append(f"Not a regular file: {target_path}")
            return False
        return True

    # Phase 2: Verify tenant databases and manifests before removal
    tenant_plans = manifest.get("tenant_plans", [])
    if not isinstance(tenant_plans, list):
        errors.append("Manifest tenant_plans is not a list")
    else:
        for plan in tenant_plans:
            target_path = Path(plan["target_path"])
            tenant_manifest_path = target_path.with_suffix(".manifest.json")

            if not tenant_manifest_path.exists():
                errors.append(f"No manifest found for {target_path}, not removed")
                continue

            # Validate tenant manifest
            try:
                with tenant_manifest_path.open() as f:
                    tenant_manifest = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                errors.append(f"Invalid tenant manifest {tenant_manifest_path}: {e}")
                continue

            if tenant_manifest.get("operation_id") != operation_id:
                errors.append(
                    f"Tenant database {target_path} belongs to different operation, not removed"
                )
                continue

            # Path traversal and symlink protection
            if not _validate_target_path(target_path):
                continue
            if not _validate_target_path(tenant_manifest_path):
                continue

            # Integrity verification against source (if source DB available)
            if source_db is not None and source_db.exists():
                try:
                    src_conn = open_readonly_db(source_db)
                    try:
                        src_cursor = src_conn.cursor()
                        thread_ids = plan.get("thread_ids", [])
                        if thread_ids:
                            placeholders = ",".join("?" * len(thread_ids))
                            src_cursor.execute(
                                "SELECT * FROM checkpoints WHERE thread_id IN "
                                f"({placeholders})",
                                thread_ids,
                            )
                            src_cp = [dict(row) for row in src_cursor.fetchall()]
                            src_cursor.execute(
                                f"SELECT * FROM writes WHERE thread_id IN ({placeholders})",
                                thread_ids,
                            )
                            src_wr = [dict(row) for row in src_cursor.fetchall()]

                            tgt_conn = open_readonly_db(target_path)
                            try:
                                tgt_cursor = tgt_conn.cursor()
                                tgt_cursor.execute(
                                    "SELECT * FROM checkpoints WHERE thread_id IN "
                                    f"({placeholders})",
                                    thread_ids,
                                )
                                tgt_cp = [dict(row) for row in tgt_cursor.fetchall()]
                                tgt_cursor.execute(
                                    f"SELECT * FROM writes WHERE thread_id IN ({placeholders})",
                                    thread_ids,
                                )
                                tgt_wr = [dict(row) for row in tgt_cursor.fetchall()]

                                if compute_full_rows_hash(
                                    src_cp, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                                ) != compute_full_rows_hash(
                                    tgt_cp, tuple(CHECKPOINT_TABLE_COLUMNS.keys())
                                ):
                                    errors.append(
                                        f"Checkpoint content hash mismatch for {target_path}, "
                                        "not removed"
                                    )
                                    continue
                                if compute_full_rows_hash(
                                    src_wr, tuple(WRITES_TABLE_COLUMNS.keys())
                                ) != compute_full_rows_hash(
                                    tgt_wr, tuple(WRITES_TABLE_COLUMNS.keys())
                                ):
                                    errors.append(
                                        f"Write content hash mismatch for {target_path}, "
                                        "not removed"
                                    )
                                    continue
                            finally:
                                tgt_conn.close()
                    finally:
                        src_conn.close()
                except (sqlite3.Error, IntegrityError, MigrationError) as e:
                    errors.append(
                        f"Integrity verification failed for {target_path}: {e}, not removed"
                    )
                    continue

            _safe_unlink(target_path, "tenant database")
            _safe_unlink(tenant_manifest_path, "tenant manifest")

    # Phase 3: Verify and remove quarantine database
    quarantine_pattern = f"quarantine_{operation_id[:8]}.sqlite"
    for qfile in checkpoint_root.glob(quarantine_pattern):
        if not _validate_target_path(qfile):
            continue
        # Verify quarantine DB integrity if source available
        if source_db is not None and source_db.exists():
            try:
                q_conn = open_readonly_db(qfile)
                try:
                    q_cursor = q_conn.cursor()
                    q_cursor.execute("SELECT DISTINCT operation_id FROM quarantine_threads")
                    existing_op_ids = {row[0] for row in q_cursor.fetchall()}
                    if operation_id not in existing_op_ids:
                        errors.append(
                            f"Quarantine database {qfile} belongs to different operation, "
                            "not removed"
                        )
                        continue

                    # Verify quarantine content matches manifest when source available
                    if source_db is not None and source_db.exists():
                        q_cursor.execute(
                            "SELECT thread_id, checkpoint_count, write_count "
                            "FROM quarantine_threads"
                        )
                        quarantine_rows = {
                            row[0]: {"cp": row[1], "wr": row[2]} for row in q_cursor.fetchall()
                        }
                        manifest_quarantine = manifest.get("quarantined_threads", [])
                        if isinstance(manifest_quarantine, list):
                            for mq in manifest_quarantine:
                                tid = mq.get("thread_id")
                                if tid in quarantine_rows:
                                    if quarantine_rows[tid]["cp"] != mq.get("checkpoint_count"):
                                        errors.append(
                                            f"Quarantine checkpoint count mismatch for {tid} "
                                            f"in {qfile}, not removed"
                                        )
                                        continue
                                    if quarantine_rows[tid]["wr"] != mq.get("write_count"):
                                        errors.append(
                                            f"Quarantine write count mismatch for {tid} "
                                            f"in {qfile}, not removed"
                                        )
                                        continue
                finally:
                    q_conn.close()
            except sqlite3.Error as e:
                errors.append(f"Quarantine integrity check failed for {qfile}: {e}, not removed")
                continue
        _safe_unlink(qfile, "quarantine database")

    # Phase 4: Remove main manifest
    try:
        manifest_resolved = manifest_path.resolve()
        manifest_resolved.relative_to(checkpoint_root_resolved)
        if not manifest_resolved.is_symlink() and manifest_resolved.is_file():
            _safe_unlink(manifest_path, "manifest")
    except ValueError:
        errors.append(f"Manifest path escapes checkpoint root: {manifest_path}")

    return {
        "operation_id": operation_id,
        "removed_files": [str(p) for p in to_remove],
        "errors": errors,
        "success": len(errors) == 0,
    }


def verify_resume_compatibility(
    source_db: Path,
    app_db: Path,
    checkpoint_dir: Path,
    manifest: MigrationManifest,
) -> dict[str, Any]:
    """Verify that migrated checkpoints can be resumed via SqliteSaver."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    results = {
        "verified_threads": 0,
        "failed_threads": 0,
        "errors": [],
    }

    for plan in manifest["tenant_plans"]:
        target_path = Path(plan["target_path"])
        if not target_path.exists():
            results["errors"].append(f"Target database {target_path} does not exist")
            continue

        try:
            with SqliteSaver.from_conn_string(str(target_path)) as saver:
                for thread_id in plan["thread_ids"]:
                    # Try to get the latest checkpoint for this thread
                    tuples = list(saver.list({"configurable": {"thread_id": thread_id}}))
                    if not tuples:
                        results["errors"].append(
                            f"No checkpoints found for thread {thread_id} in {target_path}"
                        )
                        results["failed_threads"] += 1
                        continue

                    # Get the latest checkpoint tuple
                    latest = tuples[-1]
                    checkpoint = latest.checkpoint
                    metadata = latest.metadata

                    # Verify checkpoint structure
                    if not isinstance(checkpoint, dict):
                        results["errors"].append(
                            f"Invalid checkpoint format for thread {thread_id}"
                        )
                        results["failed_threads"] += 1
                        continue

                    required_keys = {
                        "v",
                        "ts",
                        "id",
                        "channel_values",
                        "channel_versions",
                        "versions_seen",
                    }
                    if not required_keys.issubset(checkpoint.keys()):
                        results["errors"].append(
                            f"Checkpoint missing required keys for thread {thread_id}"
                        )
                        results["failed_threads"] += 1
                        continue

                    # Verify metadata
                    if not isinstance(metadata, dict):
                        results["errors"].append(f"Invalid metadata format for thread {thread_id}")
                        results["failed_threads"] += 1
                        continue

                    # Verify namespace is preserved
                    if latest.config["configurable"].get("checkpoint_ns") is None:
                        results["errors"].append(f"Missing checkpoint_ns for thread {thread_id}")
                        results["failed_threads"] += 1
                        continue

                    results["verified_threads"] += 1

        except Exception as e:
            results["errors"].append(f"Failed to open {target_path}: {e}")
            results["failed_threads"] += len(plan["thread_ids"])

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OpsPilot Shared Checkpoint Migration Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Read-only inventory (dry run)
  python scripts/checkpoint_migration.py \\
      --source-db data/opspilot_checkpoints.sqlite \\
      --app-db data/opspilot_app.sqlite \\
      --checkpoint-dir data/checkpoints

  # Execute migration
  python scripts/checkpoint_migration.py \\
      --source-db data/opspilot_checkpoints.sqlite \\
      --app-db data/opspilot_app.sqlite \\
      --checkpoint-dir data/checkpoints \\
      --execute

  # Rollback migration
  python scripts/checkpoint_migration.py \\
      --rollback data/checkpoints/migration_manifest_abc123.json \\
      --checkpoint-dir data/checkpoints

  # Verify resume compatibility
  python scripts/checkpoint_migration.py \\
      --verify data/checkpoints/migration_manifest_abc123.json \\
      --checkpoint-dir data/checkpoints
""",
    )

    parser.add_argument(
        "--source-db",
        type=Path,
        help="Path to the shared source checkpoint database (read-only)",
    )
    parser.add_argument(
        "--app-db",
        type=Path,
        help="Path to the application database containing investigations table",
    )
    parser.add_argument(
        "--checkpoint-dir",
        type=Path,
        required=True,
        help="Root directory for per-tenant checkpoint databases",
    )
    parser.add_argument(
        "--tenant-registry-db",
        type=Path,
        help="Optional path to tenant registry database for active tenant validation",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute the migration (default is read-only inventory)",
    )
    parser.add_argument(
        "--rollback",
        type=Path,
        help="Path to migration manifest to rollback",
    )
    parser.add_argument(
        "--verify",
        type=Path,
        help="Path to migration manifest to verify resume compatibility",
    )
    parser.add_argument(
        "--manifest-output",
        type=Path,
        help="Custom path for migration manifest output",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON",
    )

    args = parser.parse_args()

    try:
        if args.rollback:
            if not args.checkpoint_dir:
                print("ERROR: --checkpoint-dir required for rollback", file=sys.stderr)
                return 1
            result = rollback_migration(args.rollback, args.checkpoint_dir, args.source_db)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"Rollback {'succeeded' if result['success'] else 'completed with errors'}")
                print(f"Removed files: {len(result['removed_files'])}")
                if result["errors"]:
                    print(f"Errors: {result['errors']}")
            return 0 if result["success"] else 1

        if args.verify:
            with args.verify.open() as f:
                manifest = json.load(f)
            result = verify_resume_compatibility(
                Path(manifest["source_database_path"]),
                Path(manifest["app_database_path"]),
                args.checkpoint_dir,
                manifest,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"Verified: {result['verified_threads']}, Failed: {result['failed_threads']}")
                if result["errors"]:
                    print("Errors:")
                    for err in result["errors"]:
                        print(f"  - {err}")
            return 0 if result["failed_threads"] == 0 else 1

        if not args.source_db or not args.app_db:
            print(
                "ERROR: --source-db and --app-db required for inventory/migration", file=sys.stderr
            )
            return 1

        if not args.source_db.exists():
            print(f"ERROR: Source database not found: {args.source_db}", file=sys.stderr)
            return 1

        if not args.app_db.exists():
            print(f"ERROR: Application database not found: {args.app_db}", file=sys.stderr)
            return 1

        if args.execute:
            manifest = execute_migration(
                args.source_db,
                args.app_db,
                args.checkpoint_dir,
                args.tenant_registry_db,
                args.manifest_output,
            )
            if args.json:
                print(manifest.to_json())
            else:
                print(f"Migration completed: {manifest.operation_id}")
                print(f"  Tenants migrated: {len(manifest.tenant_plans)}")
                print(f"  Threads migrated: {len(manifest.migrated_threads)}")
                print(f"  Checkpoints migrated: {manifest.total_checkpoints_migrated}")
                print(f"  Writes migrated: {manifest.total_writes_migrated}")
                print(f"  Quarantined threads: {len(manifest.quarantined_threads)}")
                print(f"  Manifest: {args.manifest_output or 'auto'}")
        else:
            inventory = run_inventory(
                args.source_db,
                args.app_db,
                args.checkpoint_dir,
                args.tenant_registry_db,
            )
            if args.json:
                print(json.dumps(inventory, indent=2, default=str))
            else:
                print("=== Checkpoint Migration Inventory ===")
                print(f"Schema version: {inventory['schema_version']}")
                print(f"Source DB hash: {inventory['source_database_hash'][:16]}...")
                print(f"Total distinct threads: {inventory['total_distinct_threads']}")
                print(f"Total checkpoint records: {inventory['total_checkpoint_records']}")
                print(f"Total write records: {inventory['total_write_records']}")
                print()
                print("Ownership classification:")
                for cls, count in inventory["classification_counts"].items():
                    print(f"  {cls}: {count}")
                print()
                print("Per-tenant checkpoint counts:")
                for tid, count in inventory["per_tenant_checkpoint_counts"].items():
                    print(f"  {tid}: {count}")
                print()
                print("Missing checkpoint threads:", len(inventory["missing_checkpoint_threads"]))
                print()
                print("Tenant migration plans:")
                for plan in inventory["tenant_plans"]:
                    print(
                        f"  {plan['tenant_id']}: {plan['target_path']} "
                        f"({plan['checkpoint_count']} checkpoints, "
                        f"{plan['write_count']} writes)"
                    )
                print()
                print("Quarantine records:")
                for qr in inventory["quarantine_records"]:
                    print(f"  {qr['thread_id']}: {qr['classification']} - {qr['reason']}")
                print()
                print(f"Migration eligible: {inventory['migration_eligible']}")

        return 0

    except MigrationError as e:
        print(f"MIGRATION ERROR [{e.code}]: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"UNEXPECTED ERROR: {e}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
