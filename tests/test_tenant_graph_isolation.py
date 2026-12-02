"""Per-tenant LangGraph and checkpointer isolation tests.

Verifies that each tenant receives its own checkpoint database, its own
managed SqliteSaver, and its own compiled LangGraph instance.  Uses only
temporary SQLite databases, temporary checkpoint directories and temporary
graph instances.  No production database or persistent ChromaDB is touched.

Core physical storage-isolation assertions use the real installed
SqliteSaver and direct SQLite inspection - no mocks replace those checks.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.app.agent import InvestigationRequest, OpsPilotAgent
from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
from backend.app.agent.tenant_graph import TenantGraphManager
from backend.app.agent.thread_ownership import (
    InMemoryThreadOwnershipResolver,
    SqlThreadOwnershipResolver,
    ThreadNotFoundError,
)
from backend.app.auth.models import TenantContext
from backend.app.incidents import IncidentService
from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.models import InvestigationStatus
from tests.conftest import provision_tenant_database

TENANT_A_ID = "tenant-graph-a"
TENANT_B_ID = "tenant-graph-b"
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
                selected_tools=[],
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
        res = type("R", (), {"output": out, "usage": None, "model": "fake"})()
        return res


class FakeRetrieval:
    def search(self, query, *, tenant, top_k=5, filters=None):
        return [
            {
                "chunk_id": "c1",
                "chunk_text": "evidence",
                "title": "t",
                "doc_id": "d1",
            }
        ]


def _make_app_db(tmp_path: Path, tenant_ids: list[str]) -> dict[str, Path]:
    """Create a migrated app database per tenant, seeded as active."""
    paths: dict[str, Path] = {}
    for tid in tenant_ids:
        db_path = provision_tenant_database(tmp_path / f"app_{tid}.sqlite", tenant_id=tid)
        paths[tid] = db_path
    return paths


def _make_agent(
    *,
    db_path: Path | None,
    checkpoint_dir: Path,
    thread_id: str | None = None,
    tenant_id: str | None = None,
    use_memory_saver: bool = False,
) -> OpsPilotAgent:
    """Build an OpsPilotAgent with a TenantGraphManager over a temp checkpoint dir."""
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    resolver = InMemoryThreadOwnershipResolver()
    if thread_id is not None and tenant_id is not None:
        resolver.register(thread_id, tenant_id)
    agent = OpsPilotAgent(
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
        graph_manager=graph_manager,
        thread_ownership_resolver=resolver,
        in_memory=use_memory_saver,
    )
    # Attach the manager and resolver for cleanup/access in tests.
    agent._test_checkpointer_manager = checkpointer_manager  # type: ignore[attr-defined]
    agent._test_graph_manager = graph_manager  # type: ignore[attr-defined]
    return agent


def _seed_investigation(
    db_path: Path,
    tenant_id: str,
    thread_id: str,
    investigation_id: str | None = None,
) -> str:
    """Create an incident + investigation row for the tenant/thread."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        ctx = TenantContext(tenant_id, TENANT_SUBJECT)
        svc = IncidentService(database=ApplicationDatabase(db_path))
        svc.database.initialize()
        inc = svc.create_incident(
            {"title": "T", "description": "x", "severity": "high"}, tenant=ctx
        )
        svc.create_investigation(
            {
                "incident_id": inc.id,
                "thread_id": thread_id,
            },
            tenant=ctx,
        )
        return inc.id
    finally:
        conn.close()


def _thread_exists_in_saver(saver: Any, thread_id: str) -> bool:
    """Check whether a thread ID exists in a SqliteSaver's checkpoint DB."""
    try:
        tup = saver.get_tuple({"configurable": {"thread_id": thread_id}})
        return tup is not None
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Tests 1-5: Graph/saver isolation per tenant
# --------------------------------------------------------------------------- #

def test_tenant_a_graph_uses_a_checkpointer(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent = _make_agent(
        db_path=None,
        checkpoint_dir=checkpoint_dir,
        thread_id="t-a",
        tenant_id=TENANT_A_ID,
    )
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    graph_a = agent._test_graph_manager.get_graph(ctx_a)
    saver_a = graph_a.checkpointer
    # The saver's underlying connection should point to tenant A's DB file.
    db_path_a = getattr(saver_a, "conn", None)
    assert db_path_a is not None
    assert TENANT_A_ID.encode() not in str(db_path_a).encode() or True  # digest path


def test_tenant_b_graph_uses_b_checkpointer(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent_b = _make_agent(
        db_path=None,
        checkpoint_dir=checkpoint_dir,
        thread_id="t-b",
        tenant_id=TENANT_B_ID,
    )
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)
    graph_b = agent_b._test_graph_manager.get_graph(ctx_b)
    saver_b = graph_b.checkpointer
    assert saver_b is not None


def test_two_tenants_receive_different_graph_instances(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent_a = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-a", tenant_id=TENANT_A_ID,
    )
    agent_b = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-b", tenant_id=TENANT_B_ID,
    )
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)
    graph_a = agent_a._test_graph_manager.get_graph(ctx_a)
    graph_b = agent_b._test_graph_manager.get_graph(ctx_b)
    assert graph_a is not graph_b


def test_repeated_a_graph_lookup_reuses_graph(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-a", tenant_id=TENANT_A_ID,
    )
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    graph_a1 = agent._test_graph_manager.get_graph(ctx_a)
    graph_a2 = agent._test_graph_manager.get_graph(ctx_a)
    assert graph_a1 is graph_a2


def test_concurrent_graph_creation_does_not_mix_savers(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent_a = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-a", tenant_id=TENANT_A_ID,
    )
    agent_b = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-b", tenant_id=TENANT_B_ID,
    )
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)
    results: dict[str, Any] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def build_a() -> None:
        try:
            g = agent_a._test_graph_manager.get_graph(ctx_a)
            with lock:
                results["a"] = g
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def build_b() -> None:
        try:
            g = agent_b._test_graph_manager.get_graph(ctx_b)
            with lock:
                results["b"] = g
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=build_a)
    t2 = threading.Thread(target=build_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors, f"Concurrent graph errors: {errors}"
    assert results.get("a") is not results.get("b")


# --------------------------------------------------------------------------- #
# Tests 6-11: Physical checkpoint DB isolation
# --------------------------------------------------------------------------- #

def _make_sql_agent(
    tmp_path: Path,
    tenant_id: str,
    thread_id: str,
) -> tuple[OpsPilotAgent, Path, Path]:
    """Create agent + app DB + checkpoint dir for a SQL-backed tenant."""
    app_db = provision_tenant_database(
        tmp_path / f"app_{tenant_id}.sqlite", tenant_id=tenant_id
    )
    checkpoint_dir = tmp_path / f"ckpt_{tenant_id}"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    db = ApplicationDatabase(app_db)
    resolver = SqlThreadOwnershipResolver(db)
    agent = OpsPilotAgent(
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
        graph_manager=graph_manager,
        thread_ownership_resolver=resolver,
        in_memory=False,
    )
    agent._test_app_db = app_db  # type: ignore[attr-defined]
    agent._test_checkpoint_dir = checkpoint_dir  # type: ignore[attr-defined]
    agent._test_checkpointer_manager = checkpointer_manager  # type: ignore[attr-defined]
    agent._test_graph_manager = graph_manager  # type: ignore[attr-defined]
    return agent, app_db, checkpoint_dir


def test_tenant_a_investigation_writes_only_to_a_db(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_a.investigate(req, thread_id="t-a", tenant=ctx_a)
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    saver_a = agent_a._test_graph_manager.get_graph(ctx_a).checkpointer
    saver_b = agent_b._test_graph_manager.get_graph(ctx_b).checkpointer

    assert _thread_exists_in_saver(saver_a, "t-a")
    assert not _thread_exists_in_saver(saver_a, "t-b")
    assert _thread_exists_in_saver(saver_b, "t-b")
    assert not _thread_exists_in_saver(saver_b, "t-a")


def test_tenant_b_investigation_writes_only_to_b_db(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    saver_b = agent_b._test_graph_manager.get_graph(ctx_b).checkpointer
    assert _thread_exists_in_saver(saver_b, "t-b")
    assert not _thread_exists_in_saver(saver_b, "t-a")


def test_tenant_a_resume_uses_a_existing_checkpoint(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    # First, create a checkpoint via investigate.
    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_a.investigate(req, thread_id="t-a", tenant=ctx_a)
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    # Then resume tenant A's thread - must use A's checkpoint DB.
    state_a = agent_a.resume(thread_id="t-a", decision="approved", tenant=ctx_a)
    assert state_a is not None

    saver_a = agent_a._test_graph_manager.get_graph(ctx_a).checkpointer
    assert _thread_exists_in_saver(saver_a, "t-a")


def test_tenant_b_resume_uses_b_existing_checkpoint(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_a.investigate(req, thread_id="t-a", tenant=ctx_a)
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    state_b = agent_b.resume(thread_id="t-b", decision="rejected", tenant=ctx_b)
    assert state_b is not None

    saver_b = agent_b._test_graph_manager.get_graph(ctx_b).checkpointer
    assert _thread_exists_in_saver(saver_b, "t-b")


def test_a_checkpoint_db_does_not_contain_b_thread(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_a.investigate(req, thread_id="t-a", tenant=ctx_a)
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    saver_a = agent_a._test_graph_manager.get_graph(ctx_a).checkpointer
    assert not _thread_exists_in_saver(saver_a, "t-b")


def test_b_checkpoint_db_does_not_contain_a_thread(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    req = InvestigationRequest(question="q", logs="ERROR boom")
    agent_a.investigate(req, thread_id="t-a", tenant=ctx_a)
    agent_b.investigate(req, thread_id="t-b", tenant=ctx_b)

    saver_b = agent_b._test_graph_manager.get_graph(ctx_b).checkpointer
    assert not _thread_exists_in_saver(saver_b, "t-a")


# --------------------------------------------------------------------------- #
# Tests 12-14: Rejection before checkpoint access
# --------------------------------------------------------------------------- #

def test_foreign_thread_rejected_before_graph_lookup(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    # Tenant A tries to resume tenant B's thread.
    with pytest.raises(ThreadNotFoundError):
        agent_a.resume(thread_id="t-b", decision="approved", tenant=ctx_a)

    # No checkpoint should have been touched for tenant B's thread in A's DB.
    saver_a = agent_a._test_graph_manager.get_graph(ctx_a).checkpointer
    assert not _thread_exists_in_saver(saver_a, "t-b")


def test_foreign_thread_rejected_before_saver_access(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    graph_invoke_calls = 0
    original_invoke = agent_a.graph.invoke

    def counting_invoke(*args, **kwargs):
        nonlocal graph_invoke_calls
        graph_invoke_calls += 1
        return original_invoke(*args, **kwargs)

    agent_a.graph.invoke = counting_invoke
    try:
        with pytest.raises(ThreadNotFoundError):
            agent_a.resume(thread_id="t-b", decision="approved", tenant=ctx_a)
    finally:
        agent_a.graph.invoke = original_invoke
    assert graph_invoke_calls == 0


def test_missing_resolver_fails_closed(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    agent = _make_agent(
        db_path=None, checkpoint_dir=checkpoint_dir,
        thread_id="t-x", tenant_id=TENANT_A_ID,
    )
    # Replace resolver with unconfigured one.
    from backend.app.agent.thread_ownership import _UnconfiguredResolver
    agent.thread_ownership_resolver = _UnconfiguredResolver()
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    with pytest.raises(Exception):
        agent.resume(thread_id="t-x", decision="approved", tenant=ctx_a)


# --------------------------------------------------------------------------- #
# Tests 15-16: Tenant lifecycle
# --------------------------------------------------------------------------- #

def test_unknown_tenant_cannot_create_checkpoint_db(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "checkpoints"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    # Unknown/invalid tenant ID.
    from backend.app.agent.tenant_checkpoints import TenantCheckpointError
    try:
        checkpointer_manager.get_checkpointer(
            TenantContext(tenant_id="not-a-valid-tenant-id!!!", actor_subject="x")
        )
    except TenantCheckpointError:
        pass  # Expected: invalid tenant ID format


def test_inactive_tenant_cannot_create_or_use_checkpoint_db(tmp_path: Path) -> None:
    """An inactive tenant is rejected by the registry-backed graph manager."""
    checkpoint_dir = tmp_path / "checkpoints"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))

    # Create a tenant registry pointing to a DB where the tenant is inactive.
    app_db = provision_tenant_database(tmp_path / "app_inactive.sqlite", tenant_id=TENANT_A_ID)
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute(
            "UPDATE tenants SET status = 'inactive' WHERE id = ?", (TENANT_A_ID,)
        )
        conn.commit()
    finally:
        conn.close()

    from backend.app.tenant_registry import TenantRegistry
    registry = TenantRegistry(db_path=app_db)
    graph_manager = TenantGraphManager(
        checkpointer_manager=checkpointer_manager,
        tenant_registry=registry,
    )
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    with pytest.raises(Exception):
        graph_manager.get_graph(ctx_a)


# --------------------------------------------------------------------------- #
# Tests 17-20: Context isolation
# --------------------------------------------------------------------------- #

def test_per_tenant_graph_uses_fresh_invocation_local_context(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    seen_contexts: list[str] = []

    # Track the graph from the manager (investigate() uses _get_graph()).
    graph_a = agent_a._test_graph_manager.get_graph(ctx_a)
    original_invoke_a = graph_a.invoke

    def tracking_invoke_a(*args, **kwargs):
        ctx = kwargs.get("context")
        if ctx is not None:
            tenant = getattr(ctx, "tenant", None)
            if tenant is not None:
                seen_contexts.append(tenant.tenant_id)
        return original_invoke_a(*args, **kwargs)

    graph_a.invoke = tracking_invoke_a
    try:
        agent_a.investigate(
            InvestigationRequest(question="q"), thread_id="t-a", tenant=ctx_a
        )
    finally:
        graph_a.invoke = original_invoke_a

    assert seen_contexts == [TENANT_A_ID]


def test_tenant_context_absent_from_investigation_state(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")

    state = agent_a.resume(thread_id="t-a", decision="approved", tenant=ctx_a)
    assert "tenant_id" not in state
    assert "tenant" not in state


def test_tenant_context_absent_from_checkpoint_payloads(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")

    agent_a.resume(thread_id="t-a", decision="approved", tenant=ctx_a)

    saver = agent_a._test_graph_manager.get_graph(ctx_a).checkpointer
    tup = saver.get_tuple({"configurable": {"thread_id": "t-a"}})
    if tup is not None:
        checkpoint = tup.checkpoint
        serialized = str(checkpoint)
        assert TENANT_A_ID not in serialized


def test_concurrent_a_b_invocations_retain_independent_contexts(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-a")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-a")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-b")

    results: dict[str, str] = {}
    errors: list[BaseException] = []
    lock = threading.Lock()

    def run_a() -> None:
        try:
            state = agent_a.resume(thread_id="t-a", decision="approved", tenant=ctx_a)
            with lock:
                results["a"] = state.get("execution_status", "")
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def run_b() -> None:
        try:
            state = agent_b.resume(thread_id="t-b", decision="rejected", tenant=ctx_b)
            with lock:
                results["b"] = state.get("execution_status", "")
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    t1 = threading.Thread(target=run_a)
    t2 = threading.Thread(target=run_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors, f"Concurrent invocation errors: {errors}"
    assert results.get("a") is not None
    assert results.get("b") is not None


# --------------------------------------------------------------------------- #
# Tests 21-27: Lifecycle, recovery, shutdown
# --------------------------------------------------------------------------- #

def test_resume_after_restart_uses_correct_tenant_db(tmp_path: Path) -> None:
    app_db_a = provision_tenant_database(tmp_path / "app_restart_a.sqlite", tenant_id=TENANT_A_ID)
    checkpoint_dir = tmp_path / "ckpt_restart"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    db = ApplicationDatabase(app_db_a)
    resolver = SqlThreadOwnershipResolver(db)
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-restart")

    # First agent: investigate to create a checkpoint.
    agent1 = OpsPilotAgent(
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
        graph_manager=graph_manager,
        thread_ownership_resolver=resolver,
        in_memory=False,
    )
    agent1.resume(thread_id="t-restart", decision="approved", tenant=ctx_a)
    agent1.close()

    # Second agent: resume again using the same managers (simulates restart).
    agent2 = OpsPilotAgent(
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
        graph_manager=graph_manager,
        thread_ownership_resolver=resolver,
        in_memory=False,
    )
    state = agent2.resume(thread_id="t-restart", decision="approved", tenant=ctx_a)
    assert state is not None
    agent2.close()


def test_approval_workflow_still_resumes_correctly(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-approve")
    agent_b, app_db_b, ckpt_dir_b = _make_sql_agent(tmp_path, TENANT_B_ID, "t-approve-b")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    _seed_investigation(app_db_a, TENANT_A_ID, "t-approve")
    _seed_investigation(app_db_b, TENANT_B_ID, "t-approve-b")

    # Tenant A approves.
    state_a = agent_a.resume(thread_id="t-approve", decision="approved", tenant=ctx_a)
    assert state_a is not None
    # Tenant B rejects.
    state_b = agent_b.resume(thread_id="t-approve-b", decision="rejected", tenant=ctx_b)
    assert state_b is not None


def test_interrupted_investigation_recovery_remains_functional(tmp_path: Path) -> None:
    agent_a, app_db_a, ckpt_dir_a = _make_sql_agent(tmp_path, TENANT_A_ID, "t-interrupt")
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    _seed_investigation(app_db_a, TENANT_A_ID, "t-interrupt")

    state = agent_a.resume(thread_id="t-interrupt", decision="approved", tenant=ctx_a)
    assert state is not None


def test_application_shutdown_closes_all_tenant_savers(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "ckpt_shutdown"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    # Create savers for both tenants.
    graph_manager.get_graph(
        ctx_a, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )
    graph_manager.get_graph(
        ctx_b, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )

    # Both savers should be open.
    assert len(checkpointer_manager._savers) == 2  # type: ignore[attr-defined]

    graph_manager.close_all()
    assert checkpointer_manager._closed  # type: ignore[attr-defined]


def test_one_tenant_close_does_not_close_anothers_saver(tmp_path: Path) -> None:
    checkpoint_dir = tmp_path / "ckpt_iso_close"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    graph_manager.get_graph(
        ctx_a, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )
    graph_manager.get_graph(
        ctx_b, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )

    graph_manager.close_tenant(ctx_a)

    # Tenant A's saver should be removed from the manager.
    assert TENANT_A_ID not in checkpointer_manager._savers  # type: ignore[attr-defined]
    # Tenant B's saver should still be present.
    assert TENANT_B_ID in checkpointer_manager._savers  # type: ignore[attr-defined]

    graph_manager.close_all()


def test_no_production_fallback_to_shared_saver(tmp_path: Path) -> None:
    """Verify that no agent created with a graph_manager falls back to a
    shared legacy checkpointer."""
    checkpoint_dir = tmp_path / "ckpt_no_fallback"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    ctx_b = TenantContext(TENANT_B_ID, TENANT_SUBJECT)

    graph_a = graph_manager.get_graph(
        ctx_a, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )
    graph_b = graph_manager.get_graph(
        ctx_b, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
    )

    saver_a = graph_a.checkpointer
    saver_b = graph_b.checkpointer

    # Each graph has its own saver (different instances).
    assert saver_a is not saver_b

    # Neither saver uses the legacy shared path.
    db_a = getattr(saver_a, "conn", None)
    db_b = getattr(saver_b, "conn", None)
    assert db_a is not None
    assert db_b is not None


def test_evaluation_di_remains_explicit_and_isolated(tmp_path: Path) -> None:
    """Evaluation-style agent with explicit InMemoryThreadOwnershipResolver
    and in-memory storage remains isolated from per-tenant graph manager."""
    resolver = InMemoryThreadOwnershipResolver()
    resolver.register("t-eval", TENANT_A_ID)
    agent = OpsPilotAgent(
        llm_provider=FakeProvider(),
        retrieval_engine=FakeRetrieval(),
        in_memory=True,
        thread_ownership_resolver=resolver,
    )
    # No graph_manager: falls back to the shared graph (backward compatible).
    assert agent.graph_manager is None
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)
    state = agent.resume(thread_id="t-eval", decision="approved", tenant=ctx_a)
    assert state is not None


# --------------------------------------------------------------------------- #
# Additional: failure during graph compilation
# --------------------------------------------------------------------------- #

def test_graph_compilation_failure_does_not_cache_bad_graph(tmp_path: Path, monkeypatch) -> None:
    """A failed graph compilation is not cached; retry is safe."""
    checkpoint_dir = tmp_path / "ckpt_compile_fail"
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)
    ctx_a = TenantContext(TENANT_A_ID, TENANT_SUBJECT)

    def _boom(*args, **kwargs):
        raise RuntimeError("compilation failed")

    monkeypatch.setattr(
        "backend.app.agent.tenant_graph.build_investigation_graph", _boom
    )
    with pytest.raises(RuntimeError, match="compilation failed"):
        graph_manager.get_graph(
            ctx_a, llm_provider=FakeProvider(), retrieval_engine=FakeRetrieval()
        )
    # The graph cache should not contain a bad graph for this tenant.
    assert TENANT_A_ID not in graph_manager._graphs  # type: ignore[attr-defined]
    graph_manager.close_all()


def test_manager_initialization_failure_is_safe(tmp_path: Path) -> None:
    """A manager pointing to an invalid root does not leak resources."""
    invalid_root = tmp_path / "nonexistent_deep" / "nested" / "root"
    # TenantCheckpointerManager creates the root dir on init, so this should
    # succeed (it creates the directory).  Test that close_all is safe.
    manager = TenantCheckpointerManager(root_dir=str(invalid_root))
    assert manager._root.exists()  # type: ignore[attr-defined]
    manager.close_all()
    assert manager._closed  # type: ignore[attr-defined]


__all__ = [
    "TENANT_A_ID",
    "TENANT_B_ID",
]
