"""Mandatory tenant scope for OpsPilot retrieval.

Phase 26.4 Stage 1 introduces the *contract* only. Indexed records still carry
no tenant ownership metadata (that arrives in Stage 2), so no corpus query may
execute: every retrieval entry point requires a verified
:class:`~backend.app.auth.models.TenantContext` and then refuses to touch
ChromaDB or the BM25 corpus while the isolation gate is closed.

Two rules hold everywhere in this module and in the retrieval engines:

* tenant identity is a separate, mandatory, keyword-only argument. It is never
  read from document metadata, request bodies, graph state, filter dictionaries
  or arbitrary keyword arguments.
* a missing or invalid tenant context fails *before* any vector or lexical
  query, so a caller can never fall back to an unscoped global search.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.app.auth.models import TenantContext
from backend.app.auth.tenant import is_valid_tenant_id
from backend.app.incidents.exceptions import MissingTenantContextError, TenantBoundaryError

#: Stable reason code reported by health/status surfaces while the gate is shut.
TENANT_RETRIEVAL_NOT_READY = "tenant_retrieval_not_ready"

#: Metadata keys that only trusted internal scope may supply. A caller-supplied
#: filter using one of these is rejected instead of being silently ignored.
RESERVED_SCOPE_FIELDS = frozenset({"tenant_id"})


class TenantScopeError(MissingTenantContextError):
    """Raised when retrieval is invoked without a verified tenant context.

    Subclasses the canonical incident-layer error so the existing sanitized
    error contract maps it to ``MISSING_TENANT_CONTEXT`` without a new code.
    Messages are fixed and never echo the rejected value.
    """


class EvidenceTenantError(TenantBoundaryError):
    """Raised when supplied evidence has no verifiable tenant ownership.

    Subclasses the canonical boundary error so the existing sanitized error
    contract maps it to ``TENANT_BOUNDARY_VIOLATION``.
    """


class RetrievalTenantBoundaryError(TenantBoundaryError):
    """Raised when a retrieved record is not owned by the requesting tenant.

    The metadata predicate should already have excluded foreign records inside
    ChromaDB. This is the defence-in-depth check that turns a missing or
    mismatched ownership field into a sanitized boundary failure instead of a
    silently returned document.
    """


def require_tenant_scope(tenant: Any) -> TenantContext:
    """Return ``tenant`` if it is a verified context, else raise.

    Reuses the canonical tenant identifier policy; it deliberately adds no
    second identity abstraction and weakens no authentication rule.
    """
    if not isinstance(tenant, TenantContext):
        raise TenantScopeError("tenant context is required")
    if not is_valid_tenant_id(tenant.tenant_id):
        raise TenantScopeError("tenant context is invalid")
    return tenant


@dataclass(frozen=True, slots=True)
class RetrievalIsolationGate:
    """Whether a retrieval engine may read the corpus at all.

    Closed is the production default: Stage 1 has no trustworthy tenant
    ownership on stored records, so querying anything would be a global,
    unscoped read. Only offline tooling and unit tests over a temporary
    synthetic corpus may construct an open gate.
    """

    enabled: bool = False
    reason: str = TENANT_RETRIEVAL_NOT_READY

    @property
    def closed(self) -> bool:
        return not self.enabled


#: The only gate production code is allowed to use.
PRODUCTION_ISOLATION_GATE = RetrievalIsolationGate()


def synthetic_corpus_gate() -> RetrievalIsolationGate:
    """Return an open gate for temporary, test-only corpora.

    Never used by application assembly: the AI runtime, the MCP server and the
    orchestration service all take the closed production default.
    """
    return RetrievalIsolationGate(enabled=True, reason="synthetic_corpus")


def evidence_tenant_id(item: Any) -> str | None:
    """Return the claimed tenant id on one evidence item, if any.

    Only used to *verify* ownership; a claimed value never establishes it.
    """
    metadata = getattr(item, "metadata", None)
    if metadata is None and isinstance(item, dict):
        metadata = item.get("metadata")
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("tenant_id")
    return value if isinstance(value, str) and value else None


def require_metadata_owner(metadata: Any, tenant: TenantContext) -> None:
    """Reject raw Chroma metadata that is not owned by ``tenant``."""
    if not isinstance(metadata, dict):
        raise RetrievalTenantBoundaryError("retrieved record has no ownership metadata")
    owner = metadata.get("tenant_id")
    if not isinstance(owner, str) or not owner:
        raise RetrievalTenantBoundaryError("retrieved record has no ownership metadata")
    if owner != tenant.tenant_id:
        raise RetrievalTenantBoundaryError("retrieved record belongs to a different tenant")


def require_result_owner(item: Any, tenant: TenantContext) -> None:
    """Reject a retrieval result whose metadata is not owned by ``tenant``."""
    metadata = getattr(item, "metadata", None)
    if metadata is None and isinstance(item, dict):
        metadata = item.get("metadata")
    require_metadata_owner(metadata, tenant)


def require_evidence_owner(item: Any, tenant: TenantContext) -> None:
    """Reject evidence that is not verifiably owned by ``tenant``.

    Evidence is untrusted input: passing it to the RAG service does not make it
    tenant-owned. Missing ownership metadata is as invalid as a mismatch.
    """
    owner = evidence_tenant_id(item)
    if owner is None:
        raise EvidenceTenantError("evidence has no tenant ownership metadata")
    if owner != tenant.tenant_id:
        raise EvidenceTenantError("evidence belongs to a different tenant")


__all__ = [
    "TENANT_RETRIEVAL_NOT_READY",
    "RESERVED_SCOPE_FIELDS",
    "TenantScopeError",
    "EvidenceTenantError",
    "RetrievalTenantBoundaryError",
    "RetrievalIsolationGate",
    "PRODUCTION_ISOLATION_GATE",
    "synthetic_corpus_gate",
    "require_tenant_scope",
    "evidence_tenant_id",
    "require_metadata_owner",
    "require_result_owner",
    "require_evidence_owner",
]
