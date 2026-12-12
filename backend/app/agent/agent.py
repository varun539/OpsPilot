"""High-level service interface for the OpsPilot agent."""

from __future__ import annotations

import uuid
from typing import Any

from langgraph.types import Command

from backend.app.agent.checkpointer import SQLiteCheckpointer
from backend.app.agent.context import EventRecorder, InvestigationContext
from backend.app.agent.graph import build_investigation_graph
from backend.app.agent.models import InvestigationRequest
from backend.app.agent.state import DEFAULT_STATE
from backend.app.agent.tenant_graph import TenantGraphManager
from backend.app.agent.thread_ownership import (
    ResolverNotConfiguredError,
    ThreadAmbiguousError,
    ThreadForeignTenantError,
    ThreadNotFoundError,
    ThreadOwnershipResolver,
    _UnconfiguredResolver,
)
from backend.app.auth.models import TenantContext
from backend.app.retrieval_scope import require_tenant_scope


class OpsPilotAgent:
    """Bounded, stateful OpsPilot investigation agent."""

    def __init__(
        self,
        *,
        llm_provider: Any = None,
        retrieval_engine: Any = None,
        rag_service: Any = None,
        checkpointer: Any = None,
        db_path: str | None = None,
        in_memory: bool = False,
        thread_ownership_resolver: ThreadOwnershipResolver | None = None,
        graph_manager: TenantGraphManager | None = None,
    ) -> None:
        self.llm_provider = llm_provider
        self.retrieval_engine = retrieval_engine
        self.rag_service = rag_service
        self._owned_sqlite: SQLiteCheckpointer | None = None
        self.graph_manager = graph_manager

        if checkpointer is not None:
            self.checkpointer = checkpointer
        elif db_path is not None:
            self._owned_sqlite = SQLiteCheckpointer(db_path)
            self.checkpointer = self._owned_sqlite.open()
        else:
            from langgraph.checkpoint.memory import InMemorySaver

            self.checkpointer = InMemorySaver()

        self.graph = build_investigation_graph(
            llm_provider=llm_provider,
            retrieval_engine=retrieval_engine,
            rag_service=rag_service,
            checkpointer=self.checkpointer,
        )

        # The resolver is mandatory for resume().  When none is injected the
        # agent defaults to an unconfigured resolver that fails closed on every
        # resume attempt, so no checkpoint can be accessed without explicit
        # ownership resolution.
        self.thread_ownership_resolver: ThreadOwnershipResolver = (
            thread_ownership_resolver or _UnconfiguredResolver()
        )

    def _get_graph(self, tenant: TenantContext) -> Any:
        """Return the compiled graph for ``tenant``.

        Uses the tenant graph manager when available; otherwise falls back to
        the agent's shared graph (backward-compatible path for tests and
        in-memory agents).
        """
        if self.graph_manager is not None:
            return self.graph_manager.get_graph(
                tenant,
                llm_provider=self.llm_provider,
                retrieval_engine=self.retrieval_engine,
                rag_service=self.rag_service,
            )
        return self.graph

    def investigate(
        self,
        request: Any,
        *,
        tenant: TenantContext,
        thread_id: str | None = None,
        investigation_id: str | None = None,
        event_recorder: EventRecorder | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        # Verified tenant scope is mandatory and keyword-only; it is carried by
        # the invocation-local graph context, never by state or request input.
        verified_tenant = require_tenant_scope(tenant)

        # Thread ownership validation (lenient for new threads).  A
        # ThreadNotFoundError means the thread does not yet exist and will be
        # created by this invocation; ThreadForeignTenantError /
        # ThreadAmbiguousError reject before any checkpoint access.
        tid = thread_id or f"thread-{uuid.uuid4().hex}"
        if thread_id is not None:
            try:
                canonical = self.thread_ownership_resolver.resolve(
                    thread_id, verified_tenant
                )
            except ResolverNotConfiguredError:
                # No resolver configured: no ownership check.
                pass
            except ThreadNotFoundError:
                # New thread: will be persisted by this invocation.
                pass
            except (ThreadForeignTenantError, ThreadAmbiguousError):
                # Foreign or ambiguous thread: fail closed.
                raise
            else:
                tid = canonical

        # Resolve the tenant-specific compiled graph before any checkpoint
        # write.  Different tenants never share a graph or a saver.
        graph = self._get_graph(verified_tenant)

        # Build a fresh invocation-local InvestigationContext from the verified
        # tenant only.  Tenant identity never comes from graph state, checkpoint
        # metadata or request input.
        context = InvestigationContext(
            tenant=verified_tenant,
            event_recorder=event_recorder,
            attempt_id=attempt_id,
        )
        if isinstance(request, InvestigationRequest):
            req = request
        else:
            req = InvestigationRequest.model_validate(request)
        state = dict(DEFAULT_STATE)
        state.update(
            {
                "request": req.model_dump(mode="json"),
                "thread_id": tid,
                "investigation_id": investigation_id or f"inv-{uuid.uuid4().hex[:12]}",
            }
        )
        config = {"configurable": {"thread_id": tid}}
        return graph.invoke(state, config=config, context=context)

    def resume(
        self,
        *,
        tenant: TenantContext,
        thread_id: str,
        decision: str,
        reviewer_comment: str | None = None,
        event_recorder: EventRecorder | None = None,
        attempt_id: str | None = None,
    ) -> dict[str, Any]:
        # 1. Validate the authenticated TenantContext before any resolver access.
        verified_tenant = require_tenant_scope(tenant)

        # 2. Resolve thread ownership via the trusted resolver.  This happens
        #    before any graph or checkpoint access: a rejected request never
        #    reads, resumes, modifies or deletes a checkpoint.
        canonical_thread_id = self.thread_ownership_resolver.resolve(
            thread_id, verified_tenant
        )

        # 3. Resolve the tenant-specific compiled graph before any checkpoint
        #    access.  Different tenants never share a graph or a saver.
        graph = self._get_graph(verified_tenant)

        # 4. Build a fresh invocation-local InvestigationContext from the
        #    verified tenant only.  Tenant identity never comes from graph
        #    state, checkpoint metadata or request input.
        context = InvestigationContext(
            tenant=verified_tenant,
            event_recorder=event_recorder,
            attempt_id=attempt_id,
        )

        # 5. Resume using the canonical persisted thread ID returned by the
        #    resolver, never the raw caller-supplied value.
        payload: dict[str, Any] = {"decision": decision}
        if reviewer_comment is not None:
            payload["reviewer_comment"] = reviewer_comment
        config = {"configurable": {"thread_id": canonical_thread_id}}
        return graph.invoke(Command(resume=payload), config=config, context=context)

    def close(self) -> None:
        if self._owned_sqlite is not None:
            self._owned_sqlite.close()
            self._owned_sqlite = None
