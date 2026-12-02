"""Per-tenant SQLite checkpoint storage factory and lifecycle manager.

Every validated tenant receives an independent SQLite checkpoint database
managed by a dedicated :class:`SQLiteCheckpointer`. The manager owns the
saver lifecycle: callers never close a managed saver directly.

This module does not wire the manager into production graph execution. It is
the reusable foundation for Phase 26.5 Stage 1 only.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from threading import Lock
from typing import Any

from backend.app.agent.checkpointer import SQLiteCheckpointer
from backend.app.auth.models import TenantContext
from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.database import restrict_directory_permissions
from backend.app.incidents.exceptions import MissingTenantContextError
from backend.app.retrieval_scope import require_tenant_scope
from backend.app.storage.settings import get_storage_settings


class TenantCheckpointError(Exception):
    """Raised when tenant checkpoint path or saver resolution fails.

    Messages are fixed and never echo tenant IDs, paths or checkpoint
    contents.
    """


class _ManagedSaver:
    """A single tenant-owned :class:`SQLiteCheckpointer` and its saver."""

    def __init__(self, manager: SQLiteCheckpointer, db_path: Path) -> None:
        self._manager = manager
        self.db_path = db_path
        self.saver = manager.open()

    def close(self) -> None:
        self._manager.close()


def _tenant_digest(tenant_id: str) -> str:
    """Return a deterministic, filesystem-safe opaque identifier for a tenant.

    The raw tenant ID is never used in a filename. SHA-256 produces a fixed
    length hex digest that cannot be reversed to recover the tenant ID.
    """
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


def _validate_root(root: Path) -> Path:
    """Resolve and validate the checkpoint root directory.

    The root must exist or be creatable, must be a directory, and must not
    be a symlink target that escapes the intended location.
    """
    resolved = root.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise TenantCheckpointError("checkpoint root is not a directory")
    if resolved.is_symlink():
        raise TenantCheckpointError("checkpoint root must not be a symlink")
    return resolved


def _validate_target_inside_root(target: Path, root: Path) -> Path:
    """Ensure a resolved target path remains inside the checkpoint root."""
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(root)
    except ValueError as exc:
        raise TenantCheckpointError("checkpoint path escapes root directory") from exc
    return resolved_target


def _verified_tenant(tenant: Any) -> TenantContext:
    """Return a verified TenantContext, or raise :class:`TenantCheckpointError`.

    Wraps :func:`require_tenant_scope` so callers of this module see a single,
    consistent error boundary.
    """
    try:
        return require_tenant_scope(tenant)
    except MissingTenantContextError as exc:
        raise TenantCheckpointError("tenant context is required") from exc


def tenant_checkpoint_path(
    tenant: TenantContext, *, root_dir: str | Path | None = None
) -> Path:
    """Return the deterministic checkpoint database path for a validated tenant.

    The path is derived from a SHA-256 digest of the tenant ID, never the raw
    tenant ID, and always remains inside the configured checkpoint root.
    """
    ctx = _verified_tenant(tenant)
    if not is_valid_tenant_id(ctx.tenant_id):
        raise TenantCheckpointError("invalid tenant identifier")

    if root_dir is None:
        settings = get_storage_settings()
        root_dir = settings.checkpoint_dir

    root = _validate_root(Path(root_dir))
    digest = _tenant_digest(ctx.tenant_id)
    target = root / f"{digest}.sqlite"
    return _validate_target_inside_root(target, root)


class TenantCheckpointerManager:
    """Lazily manages one independent :class:`SQLiteCheckpointer` per tenant.

    Each tenant receives a distinct physical SQLite database file. Repeated
    requests for the same tenant reuse the managed saver; different tenants
    never share an instance.

    The manager owns the saver lifecycle. Application shutdown must call
    :meth:`close_all`. After shutdown, the manager cannot be used until
    :meth:`reopen` is called explicitly.
    """

    def __init__(self, root_dir: str | Path | None = None) -> None:
        if root_dir is None:
            settings = get_storage_settings()
            root_dir = settings.checkpoint_dir
        self._root = _validate_root(Path(root_dir))
        self._root.mkdir(parents=True, exist_ok=True)
        restrict_directory_permissions(self._root)
        self._savers: dict[str, _ManagedSaver] = {}
        self._lock = Lock()
        self._closed = False

    def checkpoint_path(self, tenant: TenantContext) -> Path:
        """Return the checkpoint database path for a validated tenant."""
        ctx = _verified_tenant(tenant)
        digest = _tenant_digest(ctx.tenant_id)
        target = self._root / f"{digest}.sqlite"
        return _validate_target_inside_root(target, self._root)

    def get_checkpointer(self, tenant: TenantContext) -> Any:
        """Return the :class:`SqliteSaver` for a validated tenant.

        Lazily creates a tenant-owned :class:`SQLiteCheckpointer` on first
        access. Repeated calls for the same tenant reuse the managed saver.
        """
        if self._closed:
            raise TenantCheckpointError("checkpointer manager is shut down")

        ctx = _verified_tenant(tenant)
        tenant_id = ctx.tenant_id

        # Fast path: avoid lock contention for the common case.
        existing = self._savers.get(tenant_id)
        if existing is not None:
            return existing.saver

        with self._lock:
            # Re-check inside the lock: another thread may have created it.
            existing = self._savers.get(tenant_id)
            if existing is not None:
                return existing.saver

            db_path = self.checkpoint_path(ctx)
            try:
                manager = SQLiteCheckpointer(db_path)
                managed = _ManagedSaver(manager, db_path)
            except Exception:
                # Partial initialization leaves no registry entry; callers can
                # retry safely.
                raise TenantCheckpointError("failed to open tenant checkpoint database") from None

            self._savers[tenant_id] = managed
            return managed.saver

    def close_tenant(self, tenant: TenantContext) -> None:
        """Close and release the managed saver for one tenant."""
        ctx = _verified_tenant(tenant)
        tenant_id = ctx.tenant_id

        with self._lock:
            managed = self._savers.pop(tenant_id, None)
            if managed is None:
                return
            try:
                managed.close()
            except Exception:
                # A close failure must not leave a stale registry entry or
                # affect other tenants.
                raise TenantCheckpointError("failed to close tenant checkpoint database") from None

    def close_all(self) -> None:
        """Close every managed saver and mark the manager shut down."""
        with self._lock:
            managed_list = list(self._savers.values())
            self._savers.clear()
            self._closed = True

        for managed in managed_list:
            try:
                managed.close()
            except Exception:
                # One tenant's close failure must not prevent closing others.
                pass

    def reopen(self) -> None:
        """Reopen the manager after shutdown so it can be used again."""
        with self._lock:
            if not self._closed:
                return
            self._closed = False

    def __enter__(self) -> "TenantCheckpointerManager":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close_all()