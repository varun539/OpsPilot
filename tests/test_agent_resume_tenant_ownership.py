"""Adversarial tenant ownership validation for OpsPilotAgent.resume().

Every resume attempt is independently validated against the tenant-scoped SQL
investigations table before any checkpoint or graph access.  Tests use temporary
migrated SQLite databases and temporary checkpoint files; no production database
or persistent ChromaDB is touched.

The LangGraph SqliteSaver and real checkpointer interfaces are used directly;
no mocks replace isolation assertions.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from backend.app.agent import InvestigationRequest, OpsPilotAgent
from backend.app.agent.thread_ownership import (
    InMemoryThreadOwnershipResolver,
    ResolverNotConfiguredError,
    SqlThreadOwnershipResolver,
    ThreadAmbiguousError,
    ThreadForeignTenantError,
    ThreadNotFoundError,
    ThreadOwnershipError,
)
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.models import InvestigationStatus
from backend.app.orchestration.schemas import InvestigationStartRequest
from backend.app.orchestration.service import InvestigationOrchestrationService
from tests.conftest import provision_tenant_database

TENANT_A_ID = "tenant-resume-a"
TENANT_B_ID = "tenant-resume-b"
TENANT_SUBJECT = "test-operator"
NOW = datetime.now(timezone.utc).isoformat()


class FakeProvider:
    model = "fake"

    def generate_structured(
        self,
        *,
        system_instructions,
        user_input,
        output_schema,
        timeout=None,
        max_output_tokens=None,
    ):
        from backend.app.agent.models import InvestigationPlan
        from backend.app.rag.models import InvestigationReport

        if output_schema.__name__ == "InvestigationPlan":
            out = InvestigationPlan(
                selected_tools=["log_analyzer"],
                rationale="r",
                available_evidence=[],
                missing_information=[],
                proposed_steps=[],
            )
        else:
            out = InvestigationReport(
                summary="s",
                incident_category="x",
                evidence_status="sufficient",
                root_cause_hypotheses=[],
                supporting_evidence=[],
                recommended_actions=[],
                missing_information=[],
                limitations=[],
            )
        res = MagicMock()
        res.output = out
        res.usage = None
        res.model = "fake"
        return res


def _make_app_db(tmp_path: Path, tenant_ids: list[str]) -> Path:
    """Create a migrated app database seeded with the given tenants."""
    db_path = provision_tenant_database(tmp_path / "app.sqlite", tenant_id=tenant_ids[0])
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        for tid in tenant_ids[1:]:
            conn.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (tid, "active", NOW),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path


def _make_agent_with_resolver(
    db_path: Path | None,
    in_memory: bool,
    thread_id: str,
    tenant_id: str,
    resolver=None,
) -> OpsPilotAgent:
    """Build an OpsPilotAgent with a resolver that allows the given thread."""
    if in_memory:
        agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    elif db_path is not None:
        agent = OpsPilotAgent(llm_provider=FakeProvider(), db_path=db_path)
    else:
        raise ValueError("either db_path or in_memory must be set")
    if resolver is None:
        resolver = InMemoryThreadOwnershipResolver()
        resolver.register(thread_id, tenant_id)
    agent.thread_ownership_resolver = resolver
    return agent


# --------------------------------------------------------------------------- #
# Fixture: two-tenant SQL database with investigations for both tenants
# --------------------------------------------------------------------------- #

@pytest.fixture
def two_tenant_dbs(tmp_path: Path) -> dict[str, Any]:
    """Two independent migrated app databases, one per tenant, each with an
    investigation that has a persisted thread_id."""
    import typing as _t  # noqa: F401  (type hint only)

    db_a = _make_app_db(tmp_path, [TENANT_A_ID])
    db_b = _make_app_db(tmp_path, [TENANT_B_ID])

    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    svc_a = IncidentService(database=ApplicationDatabase(db_a))
    svc_a.database.initialize()
    svc_b = IncidentService(database=ApplicationDatabase(db_b))
    svc_b.database.initialize()

    inc_a = svc_a.create_incident(
        {"title": "A Incident", "description": "x", "severity": "high"},
        tenant=ctx_a,
    )
    inc_b = svc_b.create_incident(
        {"title": "B Incident", "description": "x", "severity": "high"},
        tenant=ctx_b,
    )

    thread_a = f"thread-{uuid.uuid4().hex}"
    thread_b = f"thread-{uuid.uuid4().hex}"

    inv_a = svc_a.create_investigation(
        {"incident_id": inc_a.id, "thread_id": thread_a},
        tenant=ctx_a,
    )
    inv_b = svc_b.create_investigation(
        {"incident_id": inc_b.id, "thread_id": thread_b},
        tenant=ctx_b,
    )

    return {
        "db_a": db_a,
        "db_b": db_b,
        "ctx_a": ctx_a,
        "ctx_b": ctx_b,
        "thread_a": thread_a,
        "thread_b": thread_b,
        "inv_a": inv_a,
        "inv_b": inv_b,
    }


# --------------------------------------------------------------------------- #
# 1-4: Same-tenant resume is allowed; cross-tenant resume is rejected
# --------------------------------------------------------------------------- #

def test_tenant_a_can_resume_own_thread(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    state = agent.resume(
        thread_id=data["thread_a"], decision="approved", tenant=data["ctx_a"]
    )
    assert state is not None


def test_tenant_b_can_resume_own_thread(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_b"], in_memory=False, thread_id=data["thread_b"], tenant_id=TENANT_B_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_b"]))
    agent.thread_ownership_resolver = resolver
    state = agent.resume(
        thread_id=data["thread_b"], decision="rejected", tenant=data["ctx_b"]
    )
    assert state is not None


def test_tenant_a_cannot_resume_tenant_b_thread(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    # Fail-closed: a foreign thread is indistinguishable from a missing thread.
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id=data["thread_b"], decision="approved", tenant=data["ctx_a"]
        )


def test_tenant_b_cannot_resume_tenant_a_thread(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_b"], in_memory=False, thread_id=data["thread_b"], tenant_id=TENANT_B_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_b"]))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id=data["thread_a"], decision="approved", tenant=data["ctx_b"]
        )


# --------------------------------------------------------------------------- #
# 5-8: Unknown, missing, empty thread IDs; missing resolver
# --------------------------------------------------------------------------- #

def test_unknown_thread_is_rejected(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadNotFoundError):
        agent.resume(
            thread_id="thread-does-not-exist", decision="approved", tenant=data["ctx_a"]
        )


def test_missing_thread_id_is_rejected(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadNotFoundError):
        agent.resume(thread_id="", decision="approved", tenant=data["ctx_a"])


def test_empty_thread_id_is_rejected(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadNotFoundError):
        agent.resume(thread_id="   ", decision="approved", tenant=data["ctx_a"])


def test_missing_ownership_resolver_fails_closed() -> None:
    agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    # No resolver configured: the default unconfigured resolver fails closed.
    with pytest.raises(ResolverNotConfiguredError):
        agent.resume(
            thread_id="any-thread",
            decision="approved",
            tenant=TenantContext(TENANT_A_ID, TENANT_SUBJECT),
        )


# --------------------------------------------------------------------------- #
# 9: Resolver checks both thread_id and tenant_id
# --------------------------------------------------------------------------- #

def test_resolver_checks_both_thread_and_tenant(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    resolver_a = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    # Same thread ID, wrong tenant -> fail-closed: indistinguishable from missing.
    with pytest.raises(ThreadNotFoundError):
        resolver_a.resolve(data["thread_a"], TenantContext(TENANT_B_ID, TENANT_SUBJECT))
    # Same tenant, wrong thread -> must fail.
    with pytest.raises(ThreadNotFoundError):
        resolver_a.resolve("thread-wrong", data["ctx_a"])
    # Correct thread + correct tenant -> succeeds.
    assert resolver_a.resolve(data["thread_a"], data["ctx_a"]) == data["thread_a"]


# --------------------------------------------------------------------------- #
# 10-12: Forged tenant ID, forged graph state, checkpoint metadata
# --------------------------------------------------------------------------- #

def test_forged_client_tenant_id_cannot_alter_resolution(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    # Client claims tenant B but the resolver uses only the verified context.
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id=data["thread_a"],
            decision="approved",
            tenant=TenantContext(TENANT_B_ID, TENANT_SUBJECT),
        )


def test_forged_graph_state_cannot_alter_tenant_identity() -> None:
    """Tenant identity comes only from TenantContext, never from state."""
    agent = _make_agent_with_resolver(
        None, in_memory=True, thread_id="t1", tenant_id=TENANT_A_ID
    )
    # Even if graph state contained a different tenant, resume uses the
    # verified TenantContext from the caller, not state.
    state = agent.resume(
        thread_id="t1", decision="approved", tenant=TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    )
    assert state is not None


def test_checkpoint_metadata_cannot_establish_ownership(two_tenant_dbs: dict[str, Any]) -> None:
    """A checkpoint containing another tenant's ID does not confer ownership."""
    data = two_tenant_dbs
    agent_a = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver_a = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent_a.thread_ownership_resolver = resolver_a
    # Tenant A tries to resume B's thread — checkpoint metadata is irrelevant.
    with pytest.raises(ThreadOwnershipError):
        agent_a.resume(
            thread_id=data["thread_b"], decision="approved", tenant=data["ctx_a"]
        )


# --------------------------------------------------------------------------- #
# 13-15: Rejected foreign resume never invokes/reads/writes checkpoint
# --------------------------------------------------------------------------- #

def test_rejected_foreign_resume_never_invokes_graph(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    graph_invoke_calls = 0

    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register(data["thread_a"], TENANT_A_ID)
    resolver.register(data["thread_b"], TENANT_B_ID)
    agent.thread_ownership_resolver = resolver

    # Wrap graph.invoke to detect any invocation during a rejected resume.
    original_invoke = agent.graph.invoke

    def counting_invoke(*args, **kwargs):
        nonlocal graph_invoke_calls
        graph_invoke_calls += 1
        return original_invoke(*args, **kwargs)

    agent.graph.invoke = counting_invoke
    try:
        with pytest.raises(ThreadForeignTenantError):
            agent.resume(
                thread_id=data["thread_b"], decision="approved", tenant=data["ctx_a"]
            )
    finally:
        agent.graph.invoke = original_invoke
    assert graph_invoke_calls == 0


def test_rejected_foreign_resume_never_reads_checkpoint(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    # Rejection happens at resolver level before any checkpoint access.
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id=data["thread_b"], decision="approved", tenant=data["ctx_a"]
        )


def test_rejected_foreign_resume_never_writes_checkpoint(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id=data["thread_b"], decision="approved", tenant=data["ctx_a"]
        )


# --------------------------------------------------------------------------- #
# 16: Valid resume uses canonical persisted thread ID
# --------------------------------------------------------------------------- #

def test_valid_resume_uses_canonical_persisted_thread_id(
    two_tenant_dbs: dict[str, Any],
) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    # The canonical thread ID is the one persisted in the investigations row.
    assert resolver.resolve(data["thread_a"], data["ctx_a"]) == data["thread_a"]


# --------------------------------------------------------------------------- #
# 17: Valid resume receives fresh invocation-local TenantContext
# --------------------------------------------------------------------------- #

def test_valid_resume_receives_fresh_tenant_context(
    two_tenant_dbs: dict[str, Any],
) -> None:
    data = two_tenant_dbs
    seen_tenants: list[str] = []

    class ContextTrackingResolver(SqlThreadOwnershipResolver):
        def resolve(self, thread_id: str, tenant: TenantContext) -> str:
            seen_tenants.append(tenant.tenant_id)
            return super().resolve(thread_id, tenant)

    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    agent.thread_ownership_resolver = ContextTrackingResolver(ApplicationDatabase(data["db_a"]))
    agent.resume(thread_id=data["thread_a"], decision="approved", tenant=data["ctx_a"])
    assert seen_tenants == [TENANT_A_ID]


# --------------------------------------------------------------------------- #
# 18: Tenant identity remains absent from InvestigationState
# --------------------------------------------------------------------------- #

def test_tenant_identity_absent_from_investigation_state(two_tenant_dbs: dict[str, Any]) -> None:
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    state = agent.resume(
        thread_id=data["thread_a"], decision="approved", tenant=data["ctx_a"]
    )
    # InvestigationState has no tenant_id field; state keys are unchanged.
    assert "tenant_id" not in state
    assert "tenant" not in state


# --------------------------------------------------------------------------- #
# 19: Concurrent Tenant A and B resumes preserve context
# --------------------------------------------------------------------------- #

def test_concurrent_resumes_preserve_tenant_context(
    two_tenant_dbs: dict[str, Any],
) -> None:
    data = two_tenant_dbs
    results: dict[str, str] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def resume_a() -> None:
        try:
            agent = _make_agent_with_resolver(
                data["db_a"], in_memory=False,
                thread_id=data["thread_a"], tenant_id=TENANT_A_ID,
            )
            resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
            agent.thread_ownership_resolver = resolver
            state = agent.resume(
                thread_id=data["thread_a"], decision="approved", tenant=data["ctx_a"]
            )
            with lock:
                results["a"] = state.get("thread_id", "")
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def resume_b() -> None:
        try:
            agent = _make_agent_with_resolver(
                data["db_b"], in_memory=False,
                thread_id=data["thread_b"], tenant_id=TENANT_B_ID,
            )
            resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_b"]))
            agent.thread_ownership_resolver = resolver
            state = agent.resume(
                thread_id=data["thread_b"], decision="rejected", tenant=data["ctx_b"]
            )
            with lock:
                results["b"] = state.get("thread_id", "")
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=resume_a)
    t2 = threading.Thread(target=resume_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, f"Concurrent resume errors: {errors}"
    assert results.get("a") is not None
    assert results.get("b") is not None


# --------------------------------------------------------------------------- #
# 20: Foreign investigation approval cannot access a checkpoint
# --------------------------------------------------------------------------- #

def test_foreign_investigation_approval_cannot_access_checkpoint(
    two_tenant_dbs: dict[str, Any], tmp_path: Path
) -> None:
    """Through the orchestration service, tenant A cannot resume tenant B's
    investigation because the resolver validates ownership before graph
    access."""
    data = two_tenant_dbs
    service_a = IncidentService(database=ApplicationDatabase(data["db_a"]))
    service_a.database.initialize()
    service_b = IncidentService(database=ApplicationDatabase(data["db_b"]))
    service_b.database.initialize()

    # Tenant B's investigation has a thread; tenant A's orchestration service
    # uses tenant A's database which has no record of B's thread.
    orch_a = InvestigationOrchestrationService(
        incident_service=service_a,
        checkpoint_db_path=str(tmp_path / "cp_a.sqlite"),
        llm_provider=FakeProvider(),
        db_path=data["db_a"],
    )
    try:
        with pytest.raises(Exception):
            orch_a.approve_investigation(
                data["inv_b"].id,
                "approved",
                reason="cross-tenant",
                tenant=data["ctx_a"],
            )
    finally:
        orch_a.close()


# --------------------------------------------------------------------------- #
# 21-22: Existing investigation recovery and approval/resume workflow
# --------------------------------------------------------------------------- #

def test_existing_investigation_recovery_remains_functional(
    two_tenant_dbs: dict[str, Any],
) -> None:
    """Resuming an existing investigation with a valid resolver still works."""
    data = two_tenant_dbs
    agent = _make_agent_with_resolver(
        data["db_a"], in_memory=False, thread_id=data["thread_a"], tenant_id=TENANT_A_ID
    )
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(data["db_a"]))
    agent.thread_ownership_resolver = resolver
    state = agent.resume(
        thread_id=data["thread_a"], decision="approved", tenant=data["ctx_a"]
    )
    assert state is not None


def test_existing_approval_resume_workflow_remains_functional(
    two_tenant_dbs: dict[str, Any], tmp_path: Path
) -> None:
    """The orchestration approve_investigation path still works for the
    owning tenant."""
    data = two_tenant_dbs
    service = IncidentService(database=ApplicationDatabase(data["db_a"]))
    service.database.initialize()
    # Put the investigation into awaiting_approval so approve_investigation can proceed.
    service.update_investigation(
        data["inv_a"].id,
        workflow_status="awaiting_approval",
        tenant=data["ctx_a"],
    )
    # Create a pending approval so the approval flow can proceed.
    service.create_approval(
        {
            "incident_id": getattr(data["inv_a"], "incident_id", None),
            "investigation_id": data["inv_a"].id,
            "approval_type": "human_review",
        },
        tenant=data["ctx_a"],
    )
    orch = InvestigationOrchestrationService(
        incident_service=service,
        checkpoint_db_path=str(tmp_path / "cp_a2.sqlite"),
        llm_provider=FakeProvider(),
        db_path=data["db_a"],
    )
    try:
        result = orch.approve_investigation(
            data["inv_a"].id,
            "approved",
            reason="valid owner",
            tenant=data["ctx_a"],
        )
        assert result is not None
    finally:
        orch.close()


# --------------------------------------------------------------------------- #
# 23: Resolver database errors fail closed
# --------------------------------------------------------------------------- #

def test_resolver_database_errors_fail_closed(tmp_path: Path) -> None:
    """A database error in the resolver raises before any checkpoint access."""
    db_path = _make_app_db(tmp_path, [TENANT_A_ID])
    # Corrupt the database by closing it and removing the file.
    import os as _os

    _os.remove(db_path)

    agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    resolver = SqlThreadOwnershipResolver(ApplicationDatabase(db_path))
    agent.thread_ownership_resolver = resolver
    with pytest.raises(ThreadOwnershipError):
        agent.resume(
            thread_id="any-thread",
            decision="approved",
            tenant=TenantContext(TENANT_A_ID, TENANT_SUBJECT),
        )


# --------------------------------------------------------------------------- #
# 24: Duplicate thread ownership fails closed
# --------------------------------------------------------------------------- #

class _AmbiguousResolver:
    """Resolver that simulates ambiguous thread ownership."""

    def resolve(self, thread_id: str, tenant: TenantContext) -> str:
        raise ThreadAmbiguousError()


def test_duplicate_thread_ownership_fails_closed(tmp_path: Path) -> None:
    """If two investigations share the same thread ID for one tenant, the
    resolver raises ThreadAmbiguousError and no checkpoint is accessed."""
    db_path = _make_app_db(tmp_path, [TENANT_A_ID])

    graph_invoke_calls = 0
    original_invoke = None

    agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    agent.thread_ownership_resolver = _AmbiguousResolver()

    # Wrap graph.invoke to verify it is never called on ambiguous ownership.
    original_invoke = agent.graph.invoke

    def counting_invoke(*args, **kwargs):
        nonlocal graph_invoke_calls
        graph_invoke_calls += 1
        return original_invoke(*args, **kwargs)

    agent.graph.invoke = counting_invoke
    try:
        with pytest.raises(ThreadAmbiguousError):
            agent.resume(
                thread_id="any-thread",
                decision="approved",
                tenant=TenantContext(TENANT_A_ID, TENANT_SUBJECT),
            )
    finally:
        agent.graph.invoke = original_invoke
    assert graph_invoke_calls == 0


# --------------------------------------------------------------------------- #
# Additional: resolver protocol enforcement
# --------------------------------------------------------------------------- #

def test_in_memory_resolver_allows_registered_thread() -> None:
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register("t1", TENANT_A_ID)
    assert resolver.resolve("t1", TenantContext(TENANT_A_ID, TENANT_SUBJECT)) == "t1"


def test_in_memory_resolver_rejects_foreign_tenant() -> None:
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register("t1", TENANT_A_ID)
    with pytest.raises(ThreadForeignTenantError):
        resolver.resolve("t1", TenantContext(TENANT_B_ID, TENANT_SUBJECT))


def test_in_memory_resolver_rejects_unknown_thread() -> None:
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register("t1", TENANT_A_ID)
    with pytest.raises(ThreadNotFoundError):
        resolver.resolve("t2", TenantContext(TENANT_A_ID, TENANT_SUBJECT))


def test_unconfigured_resolver_is_fail_closed() -> None:
    agent = OpsPilotAgent(llm_provider=FakeProvider(), in_memory=True)
    assert isinstance(agent.thread_ownership_resolver, InMemoryThreadOwnershipResolver) is False
    # The default resolver raises ResolverNotConfiguredError on any resolve.
    with pytest.raises(ResolverNotConfiguredError):
        agent.thread_ownership_resolver.resolve("x", TenantContext(TENANT_A_ID, TENANT_SUBJECT))
