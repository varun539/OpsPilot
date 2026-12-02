"""Read-only tenant lifecycle authority for indexing and retrieval.

Phase 26.4 Stage 3 needs one answer before any knowledge write or read: is this
tenant provisioned *and* active right now? The registry is the ``tenants`` table
created by the Phase 26.2 migration; this module reads it without ever creating
a tenant, changing a status, running a migration or caching an answer beyond a
single call. Avoidable caching matters here: a tenant that is suspended must stop
retrieving immediately, not when a process restarts.

Two rules hold:

* Only the exactly-permitted :data:`ACTIVE_TENANT_STATUS` value authorises
  knowledge access. Any other value (including a future/unknown one) fails
  closed instead of being interpreted optimistically.
* Status is read from the database, never inferred from a JWT claim, a request
  body or configuration.

Errors subclass the canonical boundary error so the existing sanitized error
contract maps them to ``TENANT_BOUNDARY_VIOLATION`` without a new code. Messages
never echo a tenant identifier or a path.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.app.auth.models import TenantContext
from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.exceptions import TenantBoundaryError
from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    TENANT_RETRIEVAL_NOT_READY,
    RetrievalIsolationGate,
    require_tenant_scope,
)
from backend.app.storage.settings import get_storage_settings

#: The only tenant status permitted to index or retrieve knowledge.
ACTIVE_TENANT_STATUS = "active"

#: Stable, sanitized reason codes for readiness surfaces.
TENANT_NOT_PROVISIONED = "tenant_not_provisioned"
TENANT_INACTIVE = "tenant_inactive"
TENANT_REGISTRY_UNAVAILABLE = "tenant_registry_unavailable"
TENANT_KNOWLEDGE_EMPTY = "tenant_knowledge_empty"
TENANT_RETRIEVAL_DISABLED = "tenant_retrieval_disabled"


class TenantLifecycleError(TenantBoundaryError):
    """Raised when a tenant is missing, inactive or of unknown status."""


class TenantRegistryUnavailableError(TenantLifecycleError):
    """Raised when the tenant registry database cannot be read at all."""


@dataclass(frozen=True, slots=True)
class TenantRecord:
    """One row of the ``tenants`` authority table."""

    tenant_id: str
    status: str

    @property
    def active(self) -> bool:
        return self.status == ACTIVE_TENANT_STATUS


@dataclass(frozen=True, slots=True)
class TenantReadiness:
    """Whether one tenant may retrieve its own knowledge right now."""

    tenant_id: str
    status: str | None
    active: bool
    record_count: int
    gate_open: bool
    ready: bool
    reason: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "status": self.status,
            "active": self.active,
            "record_count": int(self.record_count),
            "gate_open": self.gate_open,
            "ready": self.ready,
            "reason": self.reason,
        }


def current_registry_path() -> str:
    """Return the configured application database path for tenant lookups."""
    return get_storage_settings().app_db_path


def _open_read_only(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


class TenantRegistry:
    """File-backed, uncached, read-only view of the tenant authority table.

    ``path`` is resolved once at construction, but the *status* is read on every
    call: an operator deactivating a tenant takes effect on the next retrieval
    rather than after a restart or cache expiry.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else Path(current_registry_path())

    def get(self, tenant_id: Any) -> TenantRecord | None:
        """Return the tenant record, or ``None`` when it is not provisioned.

        A missing database is reported as no record rather than as an active
        tenant, so callers fail closed even before the schema exists.
        """
        if not is_valid_tenant_id(tenant_id):
            return None
        try:
            connection = _open_read_only(self.db_path)
        except sqlite3.Error:
            return None
        try:
            row = connection.execute(
                "SELECT id, status FROM tenants WHERE id = ?", (tenant_id,)
            ).fetchone()
        except sqlite3.Error:
            # Missing table / not migrated: no trustworthy tenant authority.
            return None
        finally:
            connection.close()
        if row is None:
            return None
        return TenantRecord(tenant_id=str(row["id"]), status=str(row["status"]))

    def require_active(self, tenant: TenantContext) -> TenantRecord:
        """Return the tenant record or raise :class:`TenantLifecycleError`."""
        tenant = require_tenant_scope(tenant)
        record = self.get(tenant.tenant_id)
        if record is None:
            raise TenantLifecycleError("tenant is not provisioned")
        if not record.active:
            # Covers suspended, deactivated and every unknown future status.
            raise TenantLifecycleError("tenant is not active")
        return record


def require_active_tenant(
    tenant: TenantContext, registry: TenantRegistry | None
) -> TenantRecord | None:
    """Enforce lifecycle when a registry is configured.

    ``None`` is reserved for explicitly synthetic, ephemeral corpora (tests and
    offline evaluation) that have no tenant database. Production assembly always
    supplies a registry; the production isolation gate stays closed regardless.
    """
    if registry is None:
        return None
    return registry.require_active(tenant)


def evaluate_tenant_readiness(
    tenant: TenantContext,
    *,
    registry: TenantRegistry | None,
    store: Any,
    gate_open: bool,
    settings_service: Any = None,
) -> TenantReadiness:
    """Return tenant-specific readiness without a global-corpus inference.

    A non-zero global ChromaDB count never makes a tenant ready: the count must
    be of records owned by that tenant. An inactive, unprovisioned or unknown
    tenant is never ready, even when its old records still exist.

    If settings_service is provided, the tenant's retrieval_enabled setting is
    also checked. Missing settings default to disabled.
    """
    tenant = require_tenant_scope(tenant)

    record: TenantRecord | None = None
    if registry is not None:
        record = registry.get(tenant.tenant_id)

    status = record.status if record is not None else None
    active = bool(record is not None and record.active)

    record_count = 0
    try:
        counter = getattr(store, "count_tenant", None)
        if callable(counter):
            record_count = int(counter(tenant.tenant_id))
    except Exception:
        # An unreadable store is "no verified records", never "ready".
        record_count = 0

    if registry is None:
        # A registry-less runtime is permitted only for an explicitly open
        # synthetic corpus. Production retrieval always uses the closed gate.
        if not gate_open or settings_service is not None:
            reason = TENANT_REGISTRY_UNAVAILABLE
        elif record_count <= 0:
            reason = TENANT_KNOWLEDGE_EMPTY
        else:
            reason = None
    elif record is None:
        reason = TENANT_NOT_PROVISIONED
    elif not active:
        reason = TENANT_INACTIVE
    elif not gate_open:
        reason = TENANT_RETRIEVAL_NOT_READY
    else:
        # Check persistent tenant retrieval setting (defaults to disabled).
        # Only check if settings_service is provided; otherwise skip this check.
        if settings_service is not None:
            try:
                settings = settings_service.get_settings(tenant, registry=registry)
                retrieval_enabled = settings.retrieval_enabled
            except Exception:
                # Any error reading settings = fail closed (disabled).
                retrieval_enabled = False

            if not retrieval_enabled:
                reason = TENANT_RETRIEVAL_DISABLED
            elif record_count <= 0:
                reason = TENANT_KNOWLEDGE_EMPTY
            else:
                reason = None
        else:
            # No settings service provided - legacy behavior, only check record count.
            if record_count <= 0:
                reason = TENANT_KNOWLEDGE_EMPTY
            else:
                reason = None

    ready = reason is None
    return TenantReadiness(
        tenant_id=tenant.tenant_id,
        status=status,
        active=active,
        record_count=record_count,
        gate_open=bool(gate_open),
        ready=ready,
        reason=reason,
    )


@dataclass(frozen=True, slots=True)
class TenantReadinessGate:
    """Per-tenant readiness gate combining global kill-switch and tenant lifecycle.

    The gate is open for a specific tenant only when:
    1. The global production isolation gate is enabled.
    2. The tenant exists in the trusted tenant registry.
    3. The tenant is active.
    4. The tenant has at least one verified tenant-owned indexed record.
    5. The tenant's persistent retrieval setting is enabled.

    This gate does not cache results; readiness is evaluated on every call.
    """

    registry: TenantRegistry | None
    store: Any
    settings_service: Any = None
    production_gate: RetrievalIsolationGate = PRODUCTION_ISOLATION_GATE

    def is_open(self, tenant: TenantContext) -> bool:
        """Return True if the tenant may retrieve its own knowledge right now."""
        readiness = evaluate_tenant_readiness(
            tenant,
            registry=self.registry,
            store=self.store,
            gate_open=self.production_gate.enabled,
            settings_service=self.settings_service,
        )
        return readiness.ready

    def readiness(self, tenant: TenantContext) -> TenantReadiness:
        """Return the full readiness breakdown for a tenant."""
        return evaluate_tenant_readiness(
            tenant,
            registry=self.registry,
            store=self.store,
            gate_open=self.production_gate.enabled,
            settings_service=self.settings_service,
        )


__all__ = [
    "ACTIVE_TENANT_STATUS",
    "TENANT_NOT_PROVISIONED",
    "TENANT_INACTIVE",
    "TENANT_REGISTRY_UNAVAILABLE",
    "TENANT_KNOWLEDGE_EMPTY",
    "TENANT_RETRIEVAL_DISABLED",
    "TenantLifecycleError",
    "TenantRegistryUnavailableError",
    "TenantRecord",
    "TenantReadiness",
    "TenantReadinessGate",
    "TenantRegistry",
    "current_registry_path",
    "require_active_tenant",
    "evaluate_tenant_readiness",
]
