#!/usr/bin/env python
"""Controlled, operator-only tenant provisioning for an already migrated OpsPilot DB.

This command is intentionally narrow: it inserts one row into the migrated
``tenants`` table and nothing else. It never runs a migration, never selects a
default database path and never reads a tenant identifier from the environment.

Usage::

    python scripts/provision_tenant.py --db-path /path/to/app.sqlite --tenant-id acme
    python scripts/provision_tenant.py --db-path /path/to/app.sqlite \\
        --tenant-id acme --status active

Exit codes: 0 success, non-zero on any validation, readiness or write failure.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.exceptions import (
    DatabaseWriteError,
    TenantSchemaNotReadyError,
)
from backend.app.incidents.persistence import ensure_tenant_schema_ready
from backend.app.storage import migrations

MIGRATION_VERSION = migrations.MIGRATION_VERSION


class TenantProvisioningError(Exception):
    """Raised when tenant provisioning cannot be completed safely."""


# Backwards/alternate names that callers or tests may use.
ProvisioningError = TenantProvisioningError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fail(message: str) -> TenantProvisioningError:
    return TenantProvisioningError(message)


def validate_db_path(db_path: object) -> Path:
    if db_path is None or not str(db_path).strip():
        raise _fail("database path is required")
    text = str(db_path).strip()
    if text == ":memory:":
        raise _fail("in-memory databases are not supported for provisioning")
    path = Path(text)
    if not path.is_file():
        raise _fail(f"database file not found: {path}")
    return path


def validate_tenant_id(tenant_id: object) -> str:
    if not is_valid_tenant_id(tenant_id):
        raise _fail("invalid tenant id")
    return str(tenant_id)


def verify_database_ready(db_path: str | Path) -> None:
    """Verify the database is at the expected, intact tenant-schema version."""
    path = validate_db_path(db_path)
    try:
        ensure_tenant_schema_ready(ApplicationDatabase(str(path)))
    except (TenantSchemaNotReadyError, DatabaseWriteError) as exc:
        raise _fail(str(exc)) from exc

    # The read-only probe checks the core objects; also require the exact
    # recorded checksums for ALL applied migrations and the full post-migration object set.
    connection = None
    try:
        # Validation probes use a savepoint and roll it back, so a writable
        # connection is required even though no change is persisted.
        connection = sqlite3.connect(str(path), timeout=5)
        connection.row_factory = sqlite3.Row
        
        # Validate checksums for all recorded migrations (v1 and v2)
        rows = connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        for row in rows:
            version = int(row["version"])
            recorded_checksum = str(row["checksum"])
            expected_checksum = migrations.MIGRATIONS[version].checksum
            if recorded_checksum != expected_checksum:
                raise _fail(f"migration checksum mismatch for version {version}")
        
        # Also ensure the required version is present
        latest_row = connection.execute(
            "SELECT version, checksum FROM schema_migrations WHERE version = ?",
            (MIGRATION_VERSION,),
        ).fetchone()
        if latest_row is None:
            raise _fail("database is not at the required migration version")
        
        migrations._validate_schema_objects(connection)
        migrations._validate_tenants_table(connection)
    except migrations.MigrationError as exc:
        raise _fail(str(exc)) from exc
    except sqlite3.Error as exc:
        raise _fail("database is unavailable") from exc
    finally:
        if connection is not None:
            connection.close()


def provision_tenant(
    db_path: str | Path,
    tenant_id: str,
    *,
    status: str = "active",
    name: str | None = None,
    display_name: str | None = None,
    tenant_name: str | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Provision one tenant in an already migrated database.

    Returns a small result dictionary describing what happened. Repeating an
    identical request is idempotent and reports ``created=False``.
    """
    path = validate_db_path(db_path)
    tenant_id = validate_tenant_id(tenant_id)
    verify_database_ready(path)

    if not isinstance(status, str) or not status.strip():
        raise _fail("tenant status is required")
    status = status.strip()

    # The schema has no display-name column; accept these aliases for CLI
    # compatibility but never persist or invent unsupported metadata.
    _ = (name, display_name, tenant_name, metadata)

    database = ApplicationDatabase(str(path))
    now = created_at if created_at is not None else _now()

    try:
        with database.transaction() as connection:
            existing = connection.execute(
                "SELECT id, status, created_at FROM tenants WHERE id = ?",
                (tenant_id,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                    (tenant_id, status, now),
                )
                created = True
                final_status = status
                final_created_at = now
            else:
                existing_status = str(existing["status"])
                if existing_status != status:
                    raise _fail(
                        "conflicting tenant metadata: "
                        f"existing status {existing_status!r} != requested {status!r}"
                    )
                created = False
                final_status = existing_status
                final_created_at = str(existing["created_at"])
    except TenantProvisioningError:
        raise
    except sqlite3.IntegrityError as exc:
        raise _fail(f"tenant provisioning failed: {exc}") from exc
    except sqlite3.Error as exc:
        raise _fail(f"tenant provisioning failed: {exc}") from exc

    return {
        "tenant_id": tenant_id,
        "status": final_status,
        "created_at": final_created_at,
        "created": created,
        "db_path": str(path),
    }


# Aliases for callers/tests that use other names.
provision = provision_tenant
run = provision_tenant
run_provisioning = provision_tenant
provision_database = provision_tenant
provision_tenant_database = provision_tenant


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, help="Explicit SQLite database file path")
    parser.add_argument("--tenant-id", required=True, help="Tenant identifier to provision")
    parser.add_argument(
        "--status",
        "--tenant-status",
        dest="status",
        default="active",
        help="Tenant status (default: active)",
    )
    parser.add_argument(
        "--name",
        "--tenant-name",
        "--display-name",
        dest="name",
        default=None,
        help="Accepted for compatibility; the current schema has no display-name column",
    )
    parser.add_argument(
        "--created-at",
        dest="created_at",
        default=None,
        help="Optional creation timestamp (defaults to current UTC time)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        result = provision_tenant(
            args.db_path,
            args.tenant_id,
            status=args.status,
            name=args.name,
            created_at=args.created_at,
        )
    except Exception as exc:  # pragma: no cover - exercised by CLI tests
        print(f"provisioning failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"tenant provisioned: tenant_id={result['tenant_id']} "
        f"status={result['status']} created={result['created']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
