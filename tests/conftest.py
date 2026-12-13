"""Shared, explicitly provisioned tenant fixtures for backend tests.

Nothing here is autouse: a test only gets a migrated database when it asks for
one, so existing v0/historical database tests keep their original lifecycle.
All databases and migration backup artifacts stay inside pytest's ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.storage.migrations import MIGRATION_VERSION, run_migration

# Synthetic tenant used by tests that exercise tenant-scoped writes.
TEST_TENANT_ID = "test-tenant-01"
TEST_TENANT_SUBJECT = "test-operator"


def _is_already_migrated(path: Path) -> bool:
    """Return whether ``path`` has already been migrated to this build's version.

    Reusing an already-migrated database (for example across a simulated
    process restart) must not re-run the migration: the migration refuses a
    populated database without a legacy tenant id, which is irrelevant once the
    tenant schema is already in place.
    """
    try:
        connection = sqlite3.connect(str(path))
    except sqlite3.Error:
        return False
    try:
        row = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return False
    finally:
        connection.close()
    return bool(row and row[0] is not None and int(row[0]) >= MIGRATION_VERSION)


def provision_tenant_database(db_path: str | Path, *, tenant_id: str = TEST_TENANT_ID) -> Path:
    """Initialize a v0 database, apply the v1 migration, seed one tenant.

    The sequence is explicit on purpose: the migration is never triggered by
    application startup, and a tenant is never provisioned from a token or a
    request. The migration backup remains next to the temporary database.
    """
    path = Path(db_path)
    ApplicationDatabase(path).initialize()
    if not _is_already_migrated(path):
        run_migration(path)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        exists = connection.execute(
            "SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)
        ).fetchone()
        if exists is None:
            connection.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (tenant_id, "active", datetime.now(timezone.utc).isoformat()),
            )
        connection.commit()
    finally:
        connection.close()
    return path


@pytest.fixture
def migrated_app_db(tmp_path: Path) -> Path:
    """A file-backed, migrated application database with one synthetic tenant."""
    return provision_tenant_database(tmp_path / "app.sqlite")


@pytest.fixture
def tenant_context() -> TenantContext:
    """Verified tenant context matching the seeded ``TEST_TENANT_ID``."""
    return TenantContext(tenant_id=TEST_TENANT_ID, actor_subject=TEST_TENANT_SUBJECT)
