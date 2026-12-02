"""Invocation-local context for the OpsPilot investigation graph.

The verified tenant context travels with a single graph invocation through
LangGraph's ``context`` runtime object. It is deliberately *not* part of
``InvestigationState``: state is checkpointed to SQLite, and a tenant id stored
there would outlive the request, be replayed into later runs on the same
thread, and become a second, mutable source of authority.

LangGraph injects this object per invocation, so two concurrent investigations
for different tenants each see their own context and cannot overwrite one
another.
"""

from __future__ import annotations

from dataclasses import dataclass

from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import require_tenant_scope


@dataclass(frozen=True, slots=True)
class InvestigationContext:
    """The trusted scope of one graph invocation."""

    tenant: TenantContext


def tenant_from_context(runtime: object) -> TenantContext:
    """Return the verified tenant of ``runtime``, or raise.

    Missing runtime, missing context and missing tenant are all the same
    failure: retrieval must not proceed without a verified scope.
    """
    context = getattr(runtime, "context", None) if runtime is not None else None
    return require_tenant_scope(getattr(context, "tenant", None))


__all__ = ["InvestigationContext", "tenant_from_context"]
