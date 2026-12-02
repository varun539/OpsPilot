"""Canonical tenant namespacing and ownership metadata policy for indexing.

Phase 26.4 Stage 2 makes tenant ownership a property of the *write path*, not of
the document. Two rules follow from that and are implemented here once so every
writer (indexer, CLI, evaluation fixture, Chroma store) shares them:

* **Identifiers are tenant-namespaced.** The same source document ID
  (``KB-001``) in two tenants must produce two independent records. The format
  is ``<tenant_id>#<local_id>``; ``#`` cannot appear in a tenant identifier
  (see :func:`backend.app.auth.tenant.is_valid_tenant_id`) or in a document,
  parent-chunk or token-chunk identifier, so the split is unambiguous and the
  format cannot be produced accidentally by a legacy ID such as
  ``KB-001::chunk::0000``.
* **Ownership fields are reserved.** ``tenant_id`` may only be supplied by the
  trusted writer argument. Document frontmatter and ``extra_metadata`` are
  untrusted input and must never be able to set it.

Namespacing is idempotent for the same tenant (re-indexing never double-prefixes
an ID) and fails closed when a caller presents an identifier that already
belongs to a different tenant.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.exceptions import MissingTenantContextError, TenantBoundaryError

#: Separator between the trusted tenant prefix and the local identifier.
#: Deliberately outside the alphabets of tenant IDs (``[A-Za-z0-9_-]``) and
#: document/chunk IDs (``KB-001::chunk::0000::tok::0000``), so parsing is not
#: ambiguous and cannot be spoofed by a legacy identifier.
NAMESPACE_SEPARATOR = "#"

#: Metadata keys only the trusted writer may populate.
RESERVED_TENANT_METADATA_FIELDS = frozenset({"tenant_id"})

#: ``<tenant>#<local>``; the local part may not contain another separator.
_NAMESPACED_ID_RE = re.compile(
    rf"^(?P<tenant>[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}){re.escape(NAMESPACE_SEPARATOR)}"
    rf"(?P<local>[^{re.escape(NAMESPACE_SEPARATOR)}]+)$"
)


class TenantOwnershipError(MissingTenantContextError):
    """Raised when an indexing write has no valid trusted tenant.

    Subclasses the canonical incident-layer error so the existing sanitized
    error contract maps it to ``MISSING_TENANT_CONTEXT``. Messages are fixed and
    never echo the rejected value.
    """


class TenantNamespaceError(TenantBoundaryError):
    """Raised when an identifier or metadata field crosses a tenant boundary.

    Subclasses the canonical boundary error so it maps to
    ``TENANT_BOUNDARY_VIOLATION`` without a new error code.
    """


def require_trusted_tenant_id(tenant_id: Any) -> str:
    """Return a validated tenant identifier supplied by a trusted caller.

    Reuses the single canonical tenant-ID policy; it never reads a default and
    never derives ownership from document content.
    """
    if tenant_id is None or (isinstance(tenant_id, str) and not tenant_id.strip()):
        raise TenantOwnershipError("tenant context is required")
    if not is_valid_tenant_id(tenant_id):
        raise TenantOwnershipError("tenant context is invalid")
    return tenant_id


def parse_namespaced_id(value: str) -> tuple[str, str] | None:
    """Split ``<tenant>#<local>`` into ``(tenant, local)``, or return ``None``.

    A value that is not namespaced (for example a legacy ``KB-001`` or
    ``KB-001::chunk::0000``) is reported as unnamespaced rather than guessed at.
    """
    if not isinstance(value, str):
        return None
    match = _NAMESPACED_ID_RE.fullmatch(value)
    if match is None:
        return None
    tenant_id = match.group("tenant")
    if not is_valid_tenant_id(tenant_id):
        return None
    return tenant_id, match.group("local")


def is_namespaced_id(value: str) -> bool:
    """True when ``value`` is a well-formed tenant-namespaced identifier."""
    return parse_namespaced_id(value) is not None


def namespace_id(tenant_id: str, local_id: str) -> str:
    """Return the tenant-namespaced form of ``local_id``.

    * an unnamespaced ID is prefixed once with ``tenant_id``;
    * an ID already namespaced for the same tenant is returned unchanged, so
      repeated indexing is deterministic and never double-prefixes;
    * an ID namespaced for another tenant is rejected.
    """
    tenant = require_trusted_tenant_id(tenant_id)
    if not isinstance(local_id, str) or not local_id.strip():
        raise TenantNamespaceError("record identifier is required")
    if NAMESPACE_SEPARATOR in local_id:
        parsed = parse_namespaced_id(local_id)
        if parsed is None:
            # A separator inside a local ID would make the namespace ambiguous.
            raise TenantNamespaceError("record identifier is not namespaced safely")
        existing_tenant, _ = parsed
        if existing_tenant != tenant:
            raise TenantNamespaceError("record identifier belongs to a different tenant")
        return local_id
    return f"{tenant}{NAMESPACE_SEPARATOR}{local_id}"


def local_id_of(value: str) -> str:
    """Return the un-namespaced identifier, or ``value`` when not namespaced."""
    parsed = parse_namespaced_id(value)
    return parsed[1] if parsed is not None else value


def tenant_of(value: str) -> str | None:
    """Return the tenant prefix of a namespaced identifier, else ``None``."""
    parsed = parse_namespaced_id(value)
    return parsed[0] if parsed is not None else None


def ensure_no_reserved_metadata(metadata: Mapping[str, Any] | None) -> None:
    """Reject untrusted metadata that tries to supply a reserved ownership field.

    Nested values are intentionally not flattened into Chroma metadata by any
    writer, so only top-level keys can ever become authorization-relevant.
    """
    if not metadata:
        return
    if RESERVED_TENANT_METADATA_FIELDS.intersection(metadata):
        raise TenantNamespaceError("tenant ownership metadata is reserved")


__all__ = [
    "NAMESPACE_SEPARATOR",
    "RESERVED_TENANT_METADATA_FIELDS",
    "TenantOwnershipError",
    "TenantNamespaceError",
    "require_trusted_tenant_id",
    "parse_namespaced_id",
    "is_namespaced_id",
    "namespace_id",
    "local_id_of",
    "tenant_of",
    "ensure_no_reserved_metadata",
]
