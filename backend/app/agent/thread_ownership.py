"""Thread ownership resolution for agent-level checkpoint access.

The authoritative mapping between a thread ID and its tenant lives in the
tenant-scoped SQL investigations table:

    SELECT thread_id FROM investigations WHERE thread_id = ? AND tenant_id = ?

Thread IDs are not an authorization mechanism: ownership is established only
by combining the caller-supplied thread ID with the authenticated TenantContext
and verifying the persisted record.

This module defines a resolver protocol and a SQL-backed implementation backed
by the existing IncidentRepository.  OpsPilotAgent receives the resolver via
dependency injection and never creates a second SQL repository.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from backend.app.auth.models import TenantContext
from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.repository import IncidentRepository
from backend.app.retrieval_scope import MissingTenantContextError, require_tenant_scope


class ThreadOwnershipError(Exception):
    """Base error for thread ownership resolution failures.

    Messages are fixed and never echo thread IDs, tenant IDs or database
    contents.
    """


class ResolverNotConfiguredError(ThreadOwnershipError):
    """Raised when no thread ownership resolver is configured on the agent."""

    def __init__(self) -> None:
        super().__init__("thread ownership resolver is not configured")


class ThreadNotFoundError(ThreadOwnershipError):
    """Raised when a thread ID has no persisted investigation record."""

    def __init__(self) -> None:
        super().__init__("thread not found")


class ThreadForeignTenantError(ThreadOwnershipError):
    """Raised when a thread belongs to a different tenant."""

    def __init__(self) -> None:
        super().__init__("thread belongs to a different tenant")


class ThreadAmbiguousError(ThreadOwnershipError):
    """Raised when multiple investigations share the same thread ID."""

    def __init__(self) -> None:
        super().__init__("ambiguous thread ownership")


@runtime_checkable
class ThreadOwnershipResolver(Protocol):
    """Resolve a caller-supplied thread ID against the authenticated tenant.

    Implementations must fail closed: any uncertainty raises
    :class:`ThreadOwnershipError` and no checkpoint access occurs.
    """

    def resolve(self, thread_id: str, tenant: TenantContext) -> str:
        """Return the canonical persisted thread ID for ``thread_id``/``tenant``.

        Raises :class:`ThreadOwnershipError` if the thread is unknown, belongs
        to a different tenant, or ownership is ambiguous.
        """
        ...


class _UnconfiguredResolver:
    """Resolver that always fails closed.

    Used as the default on :class:`OpsPilotAgent` when no resolver is injected,
    so resume() rejects without any checkpoint access.
    """

    def resolve(self, thread_id: str, tenant: TenantContext) -> str:
        raise ResolverNotConfiguredError()


class SqlThreadOwnershipResolver:
    """SQL-backed thread ownership resolver using the incident repository.

    Queries ``SELECT thread_id FROM investigations WHERE thread_id = ?
    AND tenant_id = ?`` so ownership requires both the caller-supplied thread
    ID and the authenticated TenantContext.
    """

    def __init__(self, database: ApplicationDatabase) -> None:
        self._repository = IncidentRepository(database)

    def resolve(self, thread_id: str, tenant: TenantContext) -> str:
        """Resolve thread ownership via tenant-scoped SQL."""
        if not isinstance(tenant, TenantContext):
            raise ThreadOwnershipError("tenant context is required")
        require_tenant_scope(tenant)
        tenant_id = require_valid_tenant(tenant.tenant_id)
        if not thread_id or not isinstance(thread_id, str):
            raise ThreadNotFoundError()

        # The repository's tenant-scoped lookup is the authoritative source.
        # We use a direct query to avoid loading full investigation objects.
        with self._repository.db.transaction() as conn:
            if not _has_tenant_column(conn, "investigations"):
                raise ThreadNotFoundError()
            rows = conn.execute(
                "SELECT thread_id FROM investigations "
                "WHERE thread_id = ? AND tenant_id = ?",
                (thread_id, tenant_id),
            ).fetchall()

        if len(rows) == 0:
            raise ThreadNotFoundError()
        if len(rows) > 1:
            raise ThreadAmbiguousError()
        return rows[0]["thread_id"]


class InMemoryThreadOwnershipResolver:
    """In-memory thread ownership resolver for tests and in-memory agents.

    Stores explicit ``thread_id -> tenant_id`` mappings.  Not for production
    use: use :class:`SqlThreadOwnershipResolver` with a real database.
    """

    def __init__(self) -> None:
        self._mappings: dict[str, str] = {}

    def register(self, thread_id: str, tenant_id: str) -> None:
        self._mappings[thread_id] = tenant_id

    def resolve(self, thread_id: str, tenant: TenantContext) -> str:
        if not isinstance(tenant, TenantContext):
            raise ThreadOwnershipError("tenant context is required")
        require_tenant_scope(tenant)
        require_valid_tenant(tenant.tenant_id)
        if not thread_id or not isinstance(thread_id, str):
            raise ThreadNotFoundError()
        owner = self._mappings.get(thread_id)
        if owner is None:
            raise ThreadNotFoundError()
        if owner != tenant.tenant_id:
            raise ThreadForeignTenantError()
        return thread_id


def require_valid_tenant(tenant_id: Any) -> str:
    """Validate and return a tenant ID string."""
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ThreadOwnershipError("invalid tenant identifier")
    if not is_valid_tenant_id(tenant_id):
        raise ThreadOwnershipError("invalid tenant identifier")
    return tenant_id


def _has_tenant_column(conn: Any, table: str) -> bool:
    """Whether ``table`` has the tenant ownership column."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]) == "tenant_id" for row in rows)


__all__ = [
    "ThreadOwnershipError",
    "ResolverNotConfiguredError",
    "ThreadNotFoundError",
    "ThreadForeignTenantError",
    "ThreadAmbiguousError",
    "ThreadOwnershipResolver",
    "SqlThreadOwnershipResolver",
    "InMemoryThreadOwnershipResolver",
    "require_valid_tenant",
]
