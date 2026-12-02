"""Tenant retrieval settings service.

Provides persistent per-tenant retrieval configuration with strict access control.
All operations require a trusted TenantContext; tenant ID comes exclusively from
the authenticated context.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.app.auth.models import TenantContext
from backend.app.incidents.exceptions import TenantBoundaryError
from backend.app.tenant_registry import TenantRegistry, current_registry_path


@dataclass(frozen=True, slots=True)
class TenantRetrievalSettings:
    """Persistent retrieval configuration for one tenant."""

    tenant_id: str
    retrieval_enabled: bool
    updated_at: str
    updated_by: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "retrieval_enabled": self.retrieval_enabled,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
        }


class TenantRetrievalSettingsError(TenantBoundaryError):
    """Raised when tenant retrieval settings cannot be read or written."""


class TenantRetrievalSettingsNotFoundError(TenantRetrievalSettingsError):
    """Raised when settings row does not exist for a provisioned tenant."""


class InvalidRetrievalSettingsError(TenantRetrievalSettingsError):
    """Raised when input validation fails."""


def _open_read_write(path: Path) -> sqlite3.Connection:
    """Open a read-write connection with foreign keys enabled."""
    connection = sqlite3.connect(str(path), timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


def _open_read_only(path: Path) -> sqlite3.Connection:
    """Open a read-only connection."""
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


class TenantRetrievalSettingsService:
    """Service for managing tenant retrieval settings.

    All operations are scoped to the authenticated tenant. No caller-supplied
    tenant ID may select another tenant. Missing settings resolve to disabled.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(current_registry_path())

    def _verify_tenant_provisioned(
        self, tenant: TenantContext, registry: TenantRegistry | None = None
    ) -> None:
        """Verify tenant is provisioned (exists in registry), regardless of status."""
        if registry is None:
            registry = TenantRegistry(self.db_path)
        record = registry.get(tenant.tenant_id)
        if record is None:
            raise TenantRetrievalSettingsNotFoundError("tenant is not provisioned")

    def _verify_tenant_active(
        self, tenant: TenantContext, registry: TenantRegistry | None = None
    ) -> None:
        """Verify tenant is provisioned and active."""
        if registry is None:
            registry = TenantRegistry(self.db_path)
        registry.require_active(tenant)

    def get_settings(
        self, tenant: TenantContext, registry: TenantRegistry | None = None
    ) -> TenantRetrievalSettings:
        """Return the retrieval settings for the authenticated tenant.

        If no settings row exists, returns a default disabled settings object.
        Missing tenant registry entries fail closed.
        """
        tenant = TenantContext(tenant_id=tenant.tenant_id, actor_subject=tenant.actor_subject)
        self._verify_tenant_provisioned(tenant, registry)

        try:
            connection = _open_read_only(self.db_path)
        except sqlite3.Error as e:
            raise TenantRetrievalSettingsError("cannot read tenant settings database") from e

        try:
            row = connection.execute(
                "SELECT tenant_id, retrieval_enabled, updated_at, updated_by "
                "FROM tenant_retrieval_settings WHERE tenant_id = ?",
                (tenant.tenant_id,),
            ).fetchone()
        except sqlite3.Error as e:
            connection.close()
            raise TenantRetrievalSettingsError("failed to query tenant settings") from e
        finally:
            connection.close()

        if row is None:
            # Default to disabled for provisioned tenants without explicit settings.
            return TenantRetrievalSettings(
                tenant_id=tenant.tenant_id,
                retrieval_enabled=False,
                updated_at=datetime.now(timezone.utc).isoformat(),
                updated_by="system-default",
            )

        return TenantRetrievalSettings(
            tenant_id=str(row["tenant_id"]),
            retrieval_enabled=bool(row["retrieval_enabled"]),
            updated_at=str(row["updated_at"]),
            updated_by=str(row["updated_by"]),
        )

    def update_settings(
        self,
        tenant: TenantContext,
        retrieval_enabled: bool,
        actor_subject: str,
        registry: TenantRegistry | None = None,
    ) -> TenantRetrievalSettings:
        """Update the retrieval setting for the authenticated tenant.

        Requires an explicit boolean value. Rejects any attempt to set another
        tenant's settings. Updates are atomic.
        """
        if not isinstance(retrieval_enabled, bool):
            raise InvalidRetrievalSettingsError("retrieval_enabled must be a boolean")

        tenant = TenantContext(tenant_id=tenant.tenant_id, actor_subject=tenant.actor_subject)
        self._verify_tenant_active(tenant, registry)

        now = datetime.now(timezone.utc).isoformat()

        try:
            connection = _open_read_write(self.db_path)
        except sqlite3.Error as e:
            raise TenantRetrievalSettingsError("cannot open tenant settings database") from e

        try:
            connection.execute("BEGIN IMMEDIATE")

            # Verify tenant exists (FK will enforce this, but check explicitly for clear error)
            tenant_exists = connection.execute(
                "SELECT 1 FROM tenants WHERE id = ?", (tenant.tenant_id,)
            ).fetchone()
            if tenant_exists is None:
                raise TenantRetrievalSettingsNotFoundError("tenant is not provisioned")

            # Upsert the settings row.
            connection.execute(
                """
                INSERT INTO tenant_retrieval_settings (
                    tenant_id, retrieval_enabled, updated_at, updated_by
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    retrieval_enabled = excluded.retrieval_enabled,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (tenant.tenant_id, int(retrieval_enabled), now, actor_subject),
            )

            connection.commit()
        except sqlite3.IntegrityError as e:
            connection.rollback()
            if "FOREIGN KEY constraint failed" in str(e):
                raise TenantRetrievalSettingsNotFoundError("tenant is not provisioned") from e
            raise TenantRetrievalSettingsError(
                "settings update failed due to constraint violation"
            ) from e
        except sqlite3.Error as e:
            connection.rollback()
            raise TenantRetrievalSettingsError("settings update failed") from e
        finally:
            connection.close()

        return TenantRetrievalSettings(
            tenant_id=tenant.tenant_id,
            retrieval_enabled=retrieval_enabled,
            updated_at=now,
            updated_by=actor_subject,
        )


def get_tenant_retrieval_settings_service(
    db_path: str | Path | None = None,
) -> TenantRetrievalSettingsService:
    """Factory for creating a tenant retrieval settings service."""
    return TenantRetrievalSettingsService(db_path)
