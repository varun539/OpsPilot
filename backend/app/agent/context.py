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

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import require_tenant_scope

logger = logging.getLogger("opspilot.investigation_timeline")

EventRecorder = Callable[[dict[str, Any]], None]


@dataclass(frozen=True, slots=True)
class InvestigationContext:
    """The trusted scope and optional instrumentation of one invocation.

    ``event_recorder`` is bound to the owning investigation by the orchestration
    service. It is invocation-local and never checkpointed, so concurrent runs
    cannot write into one another's timelines.
    """

    tenant: TenantContext
    event_recorder: EventRecorder | None = None
    # Stable for one graph invocation and reused across a first approval
    # resume. A genuine retry after resume failure receives a new value.
    attempt_id: str | None = None


def record_execution_stage(
    runtime: object,
    *,
    event_type: str,
    stage: str,
    status: str,
    summary: str | None = None,
    metadata: dict[str, Any] | None = None,
    duration_ms: int | None = None,
    evidence_ids: list[str] | None = None,
    dedupe_key: str | None = None,
    attempt_scoped: bool = True,
) -> None:
    """Emit one event when instrumentation is attached; never fail the graph."""
    context = getattr(runtime, "context", None) if runtime is not None else None
    recorder = getattr(context, "event_recorder", None)
    if recorder is None:
        return
    attempt_id = getattr(context, "attempt_id", None)
    event_metadata = dict(metadata or {})
    if attempt_id and attempt_scoped:
        event_metadata.setdefault("attempt_id", attempt_id)
        if dedupe_key:
            # Replays inside one invocation stay idempotent. A new authorized
            # retry gets a new attempt id, so its real stage outcome is kept.
            dedupe_key = f"{attempt_id}:{dedupe_key}"
    try:
        recorder(
            {
                "event_type": event_type,
                "stage": stage,
                "status": status,
                "summary": summary,
                "metadata": event_metadata,
                "duration_ms": duration_ms,
                "evidence_ids": evidence_ids,
                "dedupe_key": dedupe_key,
            }
        )
    except Exception as exc:
        # Observability must never change investigation behaviour or hide the
        # original execution result. Log only a stable event type and the
        # exception class; never the message, metadata or a traceback.
        logger.warning(
            "Investigation execution event recording failed: event_type=%s exception=%s",
            event_type,
            type(exc).__name__,
        )


def tenant_from_context(runtime: object) -> TenantContext:
    """Return the verified tenant of ``runtime``, or raise.

    Missing runtime, missing context and missing tenant are all the same
    failure: retrieval must not proceed without a verified scope.
    """
    context = getattr(runtime, "context", None) if runtime is not None else None
    return require_tenant_scope(getattr(context, "tenant", None))


__all__ = [
    "EventRecorder",
    "InvestigationContext",
    "record_execution_stage",
    "tenant_from_context",
]
