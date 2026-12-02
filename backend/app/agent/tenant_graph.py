"""Per-tenant LangGraph compilation and lifecycle management.

Every validated tenant receives its own compiled :class:`StateGraph` bound to a
tenant-owned :class:`SqliteSaver` (via :class:`TenantCheckpointerManager`).
Different tenants never share a graph or a saver; the same tenant reuses its
compiled graph across invocations.

The manager is thread-safe: concurrent :meth:`get_graph` calls for the same
tenant compile only one graph; concurrent calls for different tenants compile
independently.  No mutable :class:`TenantContext` is stored in shared state —
cache keys are validated tenant ID strings only.
"""

from __future__ import annotations

from threading import Lock
from typing import Any

from backend.app.agent.graph import build_investigation_graph
from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import MissingTenantContextError, require_tenant_scope
from backend.app.tenant_registry import TenantRegistry


class TenantGraphError(Exception):
    """Raised when tenant graph resolution fails.

    Messages are fixed and never echo tenant IDs, paths or checkpoint
    contents.
    """


class GraphManagerShutDownError(TenantGraphError):
    """Raised when the manager has been shut down."""


class TenantGraphManager:
    """Compile and cache one LangGraph investigation graph per tenant.

    Each tenant's graph is bound to that tenant's managed
    :class:`SqliteSaver`, guaranteeing physical checkpoint isolation.
    """

    def __init__(
        self,
        checkpointer_manager: TenantCheckpointerManager,
        tenant_registry: TenantRegistry | None = None,
    ) -> None:
        self._checkpointer_manager = checkpointer_manager
        self._tenant_registry = tenant_registry
        self._graphs: dict[str, Any] = {}
        self._lock = Lock()
        self._closed = False

    def get_graph(
        self,
        tenant: TenantContext,
        *,
        llm_provider: Any = None,
        retrieval_engine: Any = None,
        rag_service: Any = None,
    ) -> Any:
        """Return the compiled graph for ``tenant``.

        Compiles a tenant-specific graph on first access; repeats reuse the
        cached instance.  Raises :class:`TenantGraphError` if the tenant is
        unknown, inactive, or the manager is shut down.
        """
        try:
            ctx = require_tenant_scope(tenant)
        except MissingTenantContextError as exc:
            raise TenantGraphError("tenant context is required") from exc

        tenant_id = ctx.tenant_id

        # Verify tenant lifecycle eligibility before opening any checkpoint DB.
        if self._tenant_registry is not None:
            self._tenant_registry.require_active(ctx)

        if self._closed:
            raise GraphManagerShutDownError()

        # Fast path: reuse the cached compiled graph.
        existing = self._graphs.get(tenant_id)
        if existing is not None:
            return existing

        with self._lock:
            # Re-check inside the lock: another thread may have compiled it.
            existing = self._graphs.get(tenant_id)
            if existing is not None:
                return existing

            # Retrieve the tenant's managed saver.  This validates the tenant
            # again and lazily opens a tenant-owned SQLite database.
            checkpointer = self._checkpointer_manager.get_checkpointer(ctx)

            graph = build_investigation_graph(
                llm_provider=llm_provider,
                retrieval_engine=retrieval_engine,
                rag_service=rag_service,
                checkpointer=checkpointer,
            )

            self._graphs[tenant_id] = graph
            return graph

    def close_tenant(self, tenant: TenantContext) -> None:
        """Release the compiled graph and close the saver for one tenant."""
        try:
            ctx = require_tenant_scope(tenant)
        except MissingTenantContextError:
            return
        tenant_id = ctx.tenant_id
        with self._lock:
            self._graphs.pop(tenant_id, None)
        try:
            self._checkpointer_manager.close_tenant(ctx)
        except Exception:
            # A close failure must not leave other tenants in a bad state.
            pass

    def close_all(self) -> None:
        """Close every tenant graph/saver and mark the manager shut down."""
        with self._lock:
            self._graphs.clear()
            self._closed = True
        try:
            self._checkpointer_manager.close_all()
        except Exception:
            # One tenant's close failure must not prevent closing others.
            pass

    def reopen(self) -> None:
        """Reopen the manager after shutdown."""
        with self._lock:
            if not self._closed:
                return
            self._closed = False

    def __enter__(self) -> "TenantGraphManager":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close_all()


__all__ = [
    "TenantGraphError",
    "GraphManagerShutDownError",
    "TenantGraphManager",
]
