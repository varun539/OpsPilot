"""Read-only preflight for operator-driven tenant indexing.

Indexing is a trusted, operator-only operation: the tenant is selected
explicitly on the command line and verified against the *provisioned* tenant
registry before a single vector is written. Nothing here runs a migration,
creates a tenant, selects a default database path or writes to the database.

The checks reuse the Phase 26.2 migration readiness probe and the Phase 26.1
tenant-ID policy, so there is no second schema or identity contract:

1. the database path is explicit and points at an existing file;
2. the tenant-schema migration is applied, intact and at the expected version;
3. the recorded migration checksum matches the shipped definition;
4. the requested tenant exists in the ``tenants`` registry and is active.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.database import ApplicationDatabase
from backend.app.tenant_registry import ACTIVE_TENANT_STATUS
from backend.app.incidents.exceptions import DatabaseWriteError, TenantSchemaNotReadyError
from backend.app.incidents.persistence import ensure_tenant_schema_ready
from backend.app.storage import migrations

#: Fixed, sanitized messages. They never echo the tenant ID, a path or SQL.
_DATABASE_REQUIRED = "database path is required"
_DATABASE_NOT_FOUND = "database file not found"
_INVALID_TENANT = "invalid tenant id"
_SCHEMA_NOT_READY = (
    "tenant database schema is not ready; the required database migration must be applied"
)
_MIGRATION_VERSION_MISMATCH = "database is not at the required migration version"
_MIGRATION_CHECKSUM_MISMATCH = "migration checksum mismatch"
_TENANT_NOT_PROVISIONED = "tenant is not provisioned"
_TENANT_NOT_ACTIVE = "tenant is not active"
_DATABASE_UNAVAILABLE = "database is unavailable"


class IndexingTenantError(RuntimeError):
    """Raised when the indexing target fails a trusted preflight check."""


def _validate_db_path(db_path: object) -> Path:
    if db_path is None or not str(db_path).strip():
        raise IndexingTenantError(_DATABASE_REQUIRED)
    text = str(db_path).strip()
    if text == ":memory:":
        raise IndexingTenantError("in-memory databases are not supported for indexing")
    path = Path(text)
    if not path.is_file():
        raise IndexingTenantError(_DATABASE_NOT_FOUND)
    return path


def _open_read_only(path: Path) -> sqlite3.Connection:
    """Open an existing database file read-only through the SQLite URI interface."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def verify_indexing_target(*, db_path: object, tenant_id: object) -> str:
    """Verify the database and provisioned tenant, then return the tenant ID.

    Read-only: only ``SELECT`` statements and schema introspection run. The
    caller is responsible for having provisioned the tenant beforehand; this
    function never creates one.
    """
    path = _validate_db_path(db_path)
    if not is_valid_tenant_id(tenant_id):
        raise IndexingTenantError(_INVALID_TENANT)

    try:
        ensure_tenant_schema_ready(ApplicationDatabase(str(path)))
    except TenantSchemaNotReadyError as exc:
        raise IndexingTenantError(_SCHEMA_NOT_READY) from exc
    except DatabaseWriteError as exc:
        raise IndexingTenantError(_DATABASE_UNAVAILABLE) from exc

    try:
        connection = _open_read_only(path)
    except sqlite3.Error as exc:
        raise IndexingTenantError(_DATABASE_UNAVAILABLE) from exc

    try:
        # Validate checksums for all recorded migrations (v1 and v2)
        rows = connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        for row in rows:
            version = int(row["version"])
            recorded_checksum = str(row["checksum"])
            expected_checksum = migrations.MIGRATIONS[version].checksum
            if recorded_checksum != expected_checksum:
                raise IndexingTenantError(_MIGRATION_CHECKSUM_MISMATCH)
        
        # Also ensure the required version is present
        latest_row = connection.execute(
            "SELECT version, checksum FROM schema_migrations WHERE version = ?",
            (migrations.MIGRATION_VERSION,),
        ).fetchone()
        if latest_row is None:
            raise IndexingTenantError(_MIGRATION_VERSION_MISMATCH)

        tenant = connection.execute(
            "SELECT status FROM tenants WHERE id = ?", (tenant_id,)
        ).fetchone()
        if tenant is None:
            raise IndexingTenantError(_TENANT_NOT_PROVISIONED)
        if str(tenant["status"]) != ACTIVE_TENANT_STATUS:
            # Suspended/deactivated/unknown status fails closed for indexing,
            # exactly as it does for retrieval.
            raise IndexingTenantError(_TENANT_NOT_ACTIVE)
    except sqlite3.Error as exc:
        raise IndexingTenantError(_DATABASE_UNAVAILABLE) from exc
    finally:
        connection.close()

    return str(tenant_id)


__all__ = ["IndexingTenantError", "verify_indexing_target"]
