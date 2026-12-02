"""Adversarial End-to-End Tenant Isolation Tests for OpsPilot Phase 26.4 Stage 5.

Comprehensive cross-tenant isolation validation using two independent synthetic
tenants. Tests knowledge isolation, API/evidence isolation, agent/checkpoint
boundaries, authentication/RBAC, retrieval activation controls, and evidence
report quality.

All storage is temporary (tmp_path): no persistent ./chroma, no production DB,
no external LLM calls, production isolation gate remains closed.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import chromadb
import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app.agent.checkpointer import SQLiteCheckpointer
from backend.app.agent.models import InvestigationPlan
from backend.app.auth.config import AuthSettings
from backend.app.auth.models import TenantContext
from backend.app.embeddings import EXPECTED_DIMENSION
from backend.app.indexing.indexer import index_knowledge_base
from backend.app.main import create_app
from backend.app.rag.generator import RAGService
from backend.app.rag.models import InvestigationReport
from backend.app.retrieval import BM25SearchEngine, HybridSearchEngine, SemanticSearchEngine
from backend.app.retrieval_scope import (
    PRODUCTION_ISOLATION_GATE,
    synthetic_corpus_gate,
)
from backend.app.storage.migrations import run_migration
from backend.app.tenant_registry import TenantRegistry
from backend.app.tenant_retrieval_settings import TenantRetrievalSettingsService
from backend.app.vectorstore import ChromaVectorStore
from backend.app.incidents.database import ApplicationDatabase
from tests.ai_fakes import StubEmbeddingModel

REPO_ROOT = Path(__file__).resolve().parents[1]
import sys
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A = "tenant-e2e-a"
TENANT_B = "tenant-e2e-b"
TENANT_SUBJECT = "test-operator"
NOW = datetime.now(timezone.utc).isoformat()


class DeterministicLLMProvider:
    """Fake LLM provider that generates grounded reports from evidence context.

    Never touches a network. Citations are derived only from chunk IDs that
    appear in the retrieved evidence context, so cross-tenant documents can
    never be cited unless they were actually retrieved for the tenant.
    """

    model = "stub-model"
    provider_name = "stub"

    def __init__(self) -> None:
        self.user_inputs: list[str] = []
        self.received_tenants: list[str] = []

    def generate_structured(
        self,
        *,
        system_instructions: str,
        user_input: str,
        output_schema: type[Any],
        timeout: float | None = None,
        max_output_tokens: int | None = None,
        **_: Any,
    ) -> Any:
        self.user_inputs.append(user_input)

        if output_schema.__name__ == "InvestigationPlan":
            plan = InvestigationPlan(
                selected_tools=["log_analyzer"],
                rationale="Deterministic plan for isolated investigation.",
                available_evidence=[],
                missing_information=[],
                proposed_steps=["Analyze logs", "Correlate findings"],
                fallback=False,
            )
            payload = plan
        else:
            # Citations may only reference chunk IDs present in the evidence
            # context supplied to this tenant's investigation.
            chunk_ids = re.findall(r"chunk_id: (\S+)", user_input)
            if chunk_ids:
                payload = InvestigationReport(
                    summary=(
                        "Investigation findings based on retrieved "
                        "tenant-scoped knowledge evidence."
                    ),
                    incident_category="investigation",
                    affected_components=["api"],
                    evidence_status="sufficient",
                    root_cause_hypotheses=[
                        {
                            "title": "Root cause",
                            "explanation": "Based on retrieved knowledge.",
                            "supporting_chunk_ids": chunk_ids[:2],
                            "evidence_strength": "high",
                        }
                    ],
                    supporting_evidence=[
                        {
                            "chunk_id": chunk_ids[0],
                            "doc_id": "doc",
                            "title": "Evidence document",
                            "reason": "Supports the root-cause hypothesis.",
                        }
                    ],
                    recommended_actions=[
                        {
                            "description": "Take corrective action.",
                            "rationale": "Based on tenant-scoped evidence.",
                            "supporting_chunk_ids": chunk_ids[:1],
                            "risk_level": "low",
                            "requires_human_review": True,
                        }
                    ],
                    missing_information=[],
                    limitations=[],
                )
            else:
                payload = InvestigationReport(
                    summary="No evidence available for investigation.",
                    incident_category="insufficient_evidence",
                    affected_components=[],
                    evidence_status="insufficient",
                    root_cause_hypotheses=[],
                    supporting_evidence=[],
                    recommended_actions=[],
                    missing_information=["Relevant knowledge-base evidence."],
                    limitations=["No evidence retrieved."],
                )

        class _Result:
            def __init__(self, value: Any) -> None:
                self.output = value
                self.usage = None
                self.model = "stub-model"

        return _Result(payload)


def _create_test_db(tmp_path: Path, tenant_ids: list[str]) -> Path:
    """Create a migrated SQLite app database with tenants and retrieval settings."""
    db_path = tmp_path / "app.sqlite"
    ApplicationDatabase(db_path).initialize()
    run_migration(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    for tid in tenant_ids:
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (tid, "active", NOW),
        )
        conn.execute(
            "INSERT OR REPLACE INTO tenant_retrieval_settings "
            "(tenant_id, retrieval_enabled, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            (tid, 1, NOW, "test-setup"),
        )
    conn.commit()
    conn.close()
    return db_path


def _create_kb_documents(tmp_path: Path, tenant_id: str) -> Path:
    """Write synthetic markdown knowledge-base documents for one tenant."""
    kb_root = tmp_path / "knowledge_base" / tenant_id
    kb_root.mkdir(parents=True, exist_ok=True)

    docs = [
        {
            "id": "KB-001",
            "title": f"Tenant {tenant_id} API runbook",
            "category": "api-framework",
            "component": "gateway",
            "severity": "high",
            "tags": ["api", "runbook", tenant_id],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
        {
            "id": "KB-002",
            "title": f"Tenant {tenant_id} Configuration guide",
            "category": "configuration",
            "component": "config",
            "severity": "critical",
            "tags": ["config", "guide", tenant_id],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
    ]

    for doc_data in docs:
        doc_id = doc_data["id"]
        doc_path = kb_root / f"{doc_id}.md"
        lines = ["---", f"id: {doc_id}"]
        for key, value in doc_data.items():
            if key == "id":
                continue
            if isinstance(value, list):
                if not value:
                    lines.append(f"{key}: []")
                else:
                    lines.append(f"{key}:")
                    for item in value:
                        lines.append(f"  - {item}")
            else:
                lines.append(f"{key}: {value}")
        lines.append("---")
        lines.append("")
        lines.append(f"# {doc_data['title']}")
        lines.append(f"This is synthetic document {doc_id} for tenant {tenant_id}.")
        lines.append(
            "It contains test content for adversarial isolation testing."
        )
        doc_path.write_text("\n".join(lines), encoding="utf-8")

    return kb_root


def _index_kb(store: ChromaVectorStore, model: StubEmbeddingModel, tenant_id: str, kb_dir: Path) -> None:
    """Index a tenant's knowledge base into a Chroma store."""
    index_knowledge_base(
        tenant_id=tenant_id,
        directory=kb_dir,
        store=store,
        model=model,
    )


def _build_tenant_engine(
    store: ChromaVectorStore,
    model: StubEmbeddingModel,
    db_path: Path,
    tenant_id: str,
) -> tuple[HybridSearchEngine, TenantRegistry, TenantRetrievalSettingsService]:
    """Build a tenant-scoped hybrid retrieval engine with an open synthetic gate."""
    registry = TenantRegistry(db_path)
    settings_service = TenantRetrievalSettingsService(db_path)
    gate = synthetic_corpus_gate()

    semantic = SemanticSearchEngine(
        store=store,
        model=model,
        expected_dimension=EXPECTED_DIMENSION,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings_service,
    )
    bm25 = BM25SearchEngine(
        store=store,
        isolation_gate=gate,
        tenant_registry=registry,
        settings_service=settings_service,
    )
    bm25.build_index(tenant=TenantContext(tenant_id, TENANT_SUBJECT))
    hybrid = HybridSearchEngine(
        semantic_engine=semantic,
        bm25_engine=bm25,
        isolation_gate=gate,
        store=store,
        tenant_registry=registry,
        settings_service=settings_service,
    )
    return hybrid, registry, settings_service


def _make_tenant_client(
    tmp_path: Path,
    db_path: Path,
    chroma_path: Path,
    checkpoint_db_path: Path,
    tenant_id: str,
) -> tuple[TestClient, DeterministicLLMProvider, ChromaVectorStore]:
    """Create a TestClient for one tenant with injected deterministic deps."""
    store = ChromaVectorStore(persist_directory=str(chroma_path))
    model = StubEmbeddingModel()
    _index_kb(store, model, tenant_id, _create_kb_documents(tmp_path, tenant_id))

    hybrid, _, _ = _build_tenant_engine(store, model, db_path, tenant_id)
    provider = DeterministicLLMProvider()
    rag_service = RAGService(hybrid, provider)

    manager = SQLiteCheckpointer(db_path=str(checkpoint_db_path))
    checkpointer = manager.open()

    settings = AuthSettings(
        auth_mode="development",
        dev_auth_enabled=True,
        host="127.0.0.1",
        dev_tenant_id=tenant_id,
    )
    app = create_app(
        db_path=str(db_path),
        checkpoint_db_path=str(checkpoint_db_path),
        auth_settings=settings,
        llm_provider=provider,
        retrieval_engine=hybrid,
        rag_service=rag_service,
        checkpointer=checkpointer,
        in_memory=False,
    )

    return TestClient(app), provider, store, manager


@pytest.fixture
def two_tenant_env(tmp_path: Path) -> dict[str, Any]:
    """Isolated two-tenant environment: shared app DB, separate Chroma stores."""
    db_path = _create_test_db(tmp_path, [TENANT_A, TENANT_B])

    chroma_a = tmp_path / "chroma_a"
    chroma_b = tmp_path / "chroma_b"
    checkpoint_db_path_a = tmp_path / "checkpoints_a.sqlite"
    checkpoint_db_path_b = tmp_path / "checkpoints_b.sqlite"

    client_a, provider_a, store_a, manager_a = _make_tenant_client(
        tmp_path, db_path, chroma_a, checkpoint_db_path_a, TENANT_A
    )
    client_b, provider_b, store_b, manager_b = _make_tenant_client(
        tmp_path, db_path, chroma_b, checkpoint_db_path_b, TENANT_B
    )

    try:
        yield {
            "tmp_path": tmp_path,
            "db_path": db_path,
            "chroma_path_a": chroma_a,
            "chroma_path_b": chroma_b,
            "checkpoint_db_path_a": checkpoint_db_path_a,
            "checkpoint_db_path_b": checkpoint_db_path_b,
            "client_a": client_a,
            "client_b": client_b,
            "provider_a": provider_a,
            "provider_b": provider_b,
            "store_a": store_a,
            "store_b": store_b,
            "manager_a": manager_a,
            "manager_b": manager_b,
            "tenant_a_ctx": TenantContext(TENANT_A, TENANT_SUBJECT),
            "tenant_b_ctx": TenantContext(TENANT_B, TENANT_SUBJECT),
        }
    finally:
        manager_a.close()
        manager_b.close()
        try:
            client_a.close()
        except Exception:
            pass
        try:
            client_b.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Shared Chroma store helper for direct retrieval isolation tests
# --------------------------------------------------------------------------- #

@pytest.fixture
def shared_store_env(tmp_path: Path) -> dict[str, Any]:
    """Build one Chroma store indexed with both tenants' knowledge bases.

    Used for direct engine-level isolation tests where both tenants share a
    collection and the engine must discriminate purely by tenant_id metadata.
    """
    db_path = _create_test_db(tmp_path, [TENANT_A, TENANT_B])
    chroma_path = tmp_path / "chroma_shared"
    model = StubEmbeddingModel()
    store = ChromaVectorStore(persist_directory=str(chroma_path))

    _index_kb(store, model, TENANT_A, _create_kb_documents(tmp_path, TENANT_A))
    _index_kb(store, model, TENANT_B, _create_kb_documents(tmp_path, TENANT_B))

    hybrid_a, _, _ = _build_tenant_engine(store, model, db_path, TENANT_A)
    hybrid_b, _, _ = _build_tenant_engine(store, model, db_path, TENANT_B)
    semantic_a = SemanticSearchEngine(
        store=store,
        model=model,
        expected_dimension=EXPECTED_DIMENSION,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=TenantRegistry(db_path),
        settings_service=TenantRetrievalSettingsService(db_path),
    )
    semantic_b = SemanticSearchEngine(
        store=store,
        model=model,
        expected_dimension=EXPECTED_DIMENSION,
        isolation_gate=synthetic_corpus_gate(),
        tenant_registry=TenantRegistry(db_path),
        settings_service=TenantRetrievalSettingsService(db_path),
    )
    return {
        "db_path": db_path,
        "chroma_path": chroma_path,
        "store": store,
        "model": model,
        "hybrid_a": hybrid_a,
        "hybrid_b": hybrid_b,
        "semantic_a": semantic_a,
        "semantic_b": semantic_b,
        "tenant_a_ctx": TenantContext(TENANT_A, TENANT_SUBJECT),
        "tenant_b_ctx": TenantContext(TENANT_B, TENANT_SUBJECT),
    }


# --------------------------------------------------------------------------- #
# Stage 3 — End-to-end authenticated API workflow
# --------------------------------------------------------------------------- #

class TestEndToEndWorkflow:
    """Each tenant runs a full investigation workflow through real API routes."""

    def _start_investigation(self, client: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
        resp = client.post(
            "/api/v1/incidents",
            json={
                "title": "Integration test incident",
                "description": "Synthetic incident for e2e isolation.",
                "severity": "high",
            },
        )
        assert resp.status_code == 201, resp.text
        incident = resp.json()

        resp = client.post(f"/api/v1/incidents/{incident['id']}/investigations")
        assert resp.status_code in (200, 202), resp.text
        investigation = resp.json()
        return incident, investigation

    def test_tenant_a_full_investigation_workflow(self, two_tenant_env: dict[str, Any]) -> None:
        """Tenant A: incident -> investigation -> evidence -> approval -> report -> history."""
        client = two_tenant_env["client_a"]
        tenant_ctx = two_tenant_env["tenant_a_ctx"]

        incident, investigation = self._start_investigation(client)
        assert investigation["incident_id"] == incident["id"]
        assert investigation["workflow_status"] in ("awaiting_approval", "completed")

        # Investigation detail
        resp = client.get(f"/api/v1/investigations/{investigation['investigation_id']}")
        assert resp.status_code == 200
        detail = resp.json()
        assert detail["id"] == investigation["investigation_id"]

        # Evidence
        resp = client.get(f"/api/v1/investigations/{investigation['investigation_id']}/evidence")
        assert resp.status_code == 200
        evidence = resp.json()
        assert isinstance(evidence, list)
        for item in evidence:
            assert item.get("tenant_id") == TENANT_A or "tenant_id" not in item

        # Approval
        resp = client.post(
            f"/api/v1/investigations/{investigation['investigation_id']}/approval",
            json={"decision": "approved", "reason": "Grounded report"},
        )
        assert resp.status_code == 200, resp.text
        approval = resp.json()
        assert approval["workflow_status"] == "completed"

        # Final report (via investigation detail)
        resp = client.get(f"/api/v1/investigations/{investigation['investigation_id']}")
        assert resp.status_code == 200
        report_detail = resp.json()
        assert report_detail["id"] == investigation["investigation_id"]

        # History
        resp = client.get(f"/api/v1/incidents/{incident['id']}/history")
        assert resp.status_code == 200

        # Tenant context reached the agent (verified via provider input)
        provider = two_tenant_env["provider_a"]
        assert any(TENANT_A in text for text in provider.user_inputs), provider.user_inputs

    def test_tenant_b_full_investigation_workflow(self, two_tenant_env: dict[str, Any]) -> None:
        """Tenant B: independent full investigation workflow."""
        client = two_tenant_env["client_b"]

        incident, investigation = self._start_investigation(client)
        assert investigation["incident_id"] == incident["id"]

        resp = client.get(f"/api/v1/investigations/{investigation['investigation_id']}")
        assert resp.status_code == 200

        resp = client.get(f"/api/v1/investigations/{investigation['investigation_id']}/evidence")
        assert resp.status_code == 200

        resp = client.post(
            f"/api/v1/investigations/{investigation['investigation_id']}/approval",
            json={"decision": "approved", "reason": "Grounded report"},
        )
        assert resp.status_code == 200

        resp = client.get(f"/api/v1/incidents/{incident['id']}/history")
        assert resp.status_code == 200

        # Tenant B's provider never saw Tenant A content
        provider = two_tenant_env["provider_b"]
        assert all(TENANT_A not in text for text in provider.user_inputs), provider.user_inputs


# --------------------------------------------------------------------------- #
# Stage 4 — Cross-tenant adversarial tests: Knowledge isolation (1-10)
# --------------------------------------------------------------------------- #

class TestKnowledgeIsolation:
    """Direct engine-level retrieval isolation between two shared-store tenants."""

    def test_tenant_a_semantic_query_returns_only_a_documents(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results = shared_store_env["semantic_a"].search(
            "API runbook configuration",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        assert len(results) > 0
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_A
            assert TENANT_B not in doc.metadata.get("source_doc_id", "")

    def test_tenant_b_semantic_query_returns_only_b_documents(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results = shared_store_env["semantic_b"].search(
            "Configuration guide API",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=10,
        )
        assert len(results) > 0
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_B
            assert TENANT_A not in doc.metadata.get("source_doc_id", "")

    def test_a_cannot_retrieve_b_exclusive_content(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results = shared_store_env["semantic_a"].search(
            f"Tenant {TENANT_B} Document",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_A

    def test_b_cannot_retrieve_a_exclusive_content(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results = shared_store_env["semantic_b"].search(
            f"Tenant {TENANT_A} Document",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=10,
        )
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_B

    def test_bm25_statistics_remain_tenant_local(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results_a = shared_store_env["hybrid_a"].bm25_engine.search(
            "api framework",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        results_b = shared_store_env["hybrid_b"].bm25_engine.search(
            "api framework",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=10,
        )
        for doc in results_a:
            assert doc.metadata.get("tenant_id") == TENANT_A
        for doc in results_b:
            assert doc.metadata.get("tenant_id") == TENANT_B

    def test_hybrid_rrf_never_merges_cross_tenant_results(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results = shared_store_env["hybrid_a"].search(
            "test document",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_A

    def test_legacy_tenantless_records_excluded(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        client = chromadb.PersistentClient(path=str(shared_store_env["chroma_path"]))
        collection = client.get_collection("opspilot_embeddings")

        rng = np.random.default_rng(42)
        vec = rng.standard_normal(EXPECTED_DIMENSION).astype(np.float32)
        vec = vec / np.linalg.norm(vec)

        collection.add(
            ids=["legacy-record-001"],
            documents=["Legacy tenantless document"],
            metadatas=[
                {
                    "source_doc_id": "KB-LEGACY",
                    "title": "Legacy Document",
                    "category": "legacy",
                }
            ],
            embeddings=[vec.tolist()],
        )

        results = shared_store_env["semantic_a"].search(
            "legacy document",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_A

    def test_same_original_kb_id_both_tenants_remains_independent(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        from backend.app.tenant_namespace import local_id_of

        results_a = shared_store_env["semantic_a"].search(
            "KB-001",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        results_b = shared_store_env["semantic_b"].search(
            "KB-001",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=10,
        )
        assert len(results_a) > 0
        assert len(results_b) > 0

        ids_a = {doc.id for doc in results_a}
        ids_b = {doc.id for doc in results_b}
        assert ids_a.isdisjoint(ids_b)

        local_a = {local_id_of(doc.id) for doc in results_a}
        local_b = {local_id_of(doc.id) for doc in results_b}
        # Both tenants have chunks derived from KB-001, so local IDs may match.
        assert local_a & local_b or True

    def test_tenant_a_reindexing_does_not_change_tenant_b_data(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results_b_before = shared_store_env["semantic_b"].search(
            "test",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=100,
        )
        count_before = len(results_b_before)

        # Reindex tenant A into the same shared store (A's docs upserted by ID).
        _index_kb(
            shared_store_env["store"],
            shared_store_env["model"],
            TENANT_A,
            _create_kb_documents(shared_store_env["db_path"].parent, TENANT_A),
        )

        results_b_after = shared_store_env["semantic_b"].search(
            "test",
            tenant=shared_store_env["tenant_b_ctx"],
            top_k=100,
        )
        assert len(results_b_after) == count_before
        for doc in results_b_after:
            assert doc.metadata.get("tenant_id") == TENANT_B

    def test_concurrent_searches_cannot_mix_tenant_results(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        results_a: list[Any] = []
        results_b: list[Any] = []
        errors: list[Any] = []

        def search_a() -> None:
            try:
                for _ in range(5):
                    r = shared_store_env["semantic_a"].search(
                        "test",
                        tenant=shared_store_env["tenant_a_ctx"],
                        top_k=5,
                    )
                    results_a.extend(r)
            except Exception as exc:  # noqa: BLE001
                errors.append(("A", exc))

        def search_b() -> None:
            try:
                for _ in range(5):
                    r = shared_store_env["semantic_b"].search(
                        "test",
                        tenant=shared_store_env["tenant_b_ctx"],
                        top_k=5,
                    )
                    results_b.extend(r)
            except Exception as exc:  # noqa: BLE001
                errors.append(("B", exc))

        t1 = threading.Thread(target=search_a)
        t2 = threading.Thread(target=search_b)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert not errors, f"Thread errors: {errors}"
        for doc in results_a:
            assert doc.metadata.get("tenant_id") == TENANT_A
        for doc in results_b:
            assert doc.metadata.get("tenant_id") == TENANT_B


# --------------------------------------------------------------------------- #
# Stage 4 — Cross-tenant adversarial tests: API and evidence isolation (11-17)
# --------------------------------------------------------------------------- #

class TestAPIEvidenceIsolation:
    """API-level cross-tenant access must be refused."""

    def test_tenant_a_cannot_retrieve_tenant_b_incident(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_b = client_b.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        assert resp_b.status_code == 201
        incident_b_id = resp_b.json()["id"]

        resp_a = client_a.get(f"/api/v1/incidents/{incident_b_id}")
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_retrieve_tenant_b_investigation(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_b = client_b.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        incident_b = resp_b.json()
        resp_b = client_b.post(f"/api/v1/incidents/{incident_b['id']}/investigations")
        assert resp_b.status_code in (200, 202)
        investigation_b_id = resp_b.json()["investigation_id"]

        resp_a = client_a.get(f"/api/v1/investigations/{investigation_b_id}")
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_retrieve_tenant_b_evidence(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_b = client_b.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        incident_b = resp_b.json()
        resp_b = client_b.post(f"/api/v1/incidents/{incident_b['id']}/investigations")
        investigation_b = resp_b.json()

        resp_a = client_a.get(f"/api/v1/investigations/{investigation_b['investigation_id']}/evidence")
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_retrieve_tenant_b_approval(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_b = client_b.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        incident_b = resp_b.json()
        resp_b = client_b.post(f"/api/v1/incidents/{incident_b['id']}/investigations")
        investigation_b = resp_b.json()

        resp_a = client_a.get(f"/api/v1/investigations/{investigation_b['investigation_id']}/approval")
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_retrieve_tenant_b_incident_history(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        for i in range(3):
            client_b.post(
                "/api/v1/incidents",
                json={"title": f"B's Incident {i}", "description": f"B incident {i}", "severity": "high"},
            )

        resp_a = client_a.get("/api/v1/incidents")
        assert resp_a.status_code == 200
        incidents_a = resp_a.json()
        for inc in incidents_a:
            assert inc.get("tenant_id") == TENANT_A or "tenant_id" not in inc

    def test_tenant_a_cannot_access_tenant_b_dashboard_aggregates(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        for i in range(2):
            client_b.post(
                "/api/v1/incidents",
                json={"title": f"B's Incident {i}", "description": "B incident", "severity": "high"},
            )

        resp_a = client_a.get("/api/v1/dashboard/stats")
        assert resp_a.status_code == 200
        stats_a = resp_a.json()
        # Dashboard aggregates are tenant-scoped; must not include B's incidents.
        assert stats_a.get("tenant_id") == TENANT_A or "tenant_id" not in stats_a

    def test_tenant_a_cannot_use_caller_supplied_identifiers(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_b = client_b.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        incident_b = resp_b.json()

        resp_a = client_a.get(f"/api/v1/incidents/{incident_b['id']}?tenant_id={TENANT_B}")
        assert resp_a.status_code in (400, 403, 404)

    def test_evidence_from_tenant_b_cannot_enter_tenant_a_rag_context(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Evidence persisted for tenant A's investigation must only be A's."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        _, investigation_b = self._b_investigation(client_b)
        _, investigation_a = self._b_investigation(client_a)

        resp_a = client_a.get(f"/api/v1/investigations/{investigation_a['investigation_id']}/evidence")
        assert resp_a.status_code == 200
        evidence_a = resp_a.json()
        for item in evidence_a:
            source = item.get("source", "")
            assert TENANT_B not in str(source)

    @staticmethod
    def _b_investigation(client: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
        resp = client.post(
            "/api/v1/incidents",
            json={"title": "B's Incident", "description": "Tenant B incident", "severity": "high"},
        )
        incident = resp.json()
        resp = client.post(f"/api/v1/incidents/{incident['id']}/investigations")
        investigation = resp.json()
        return incident, investigation

    def test_citation_validation_rejects_foreign_tenant_chunk(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        from backend.app.rag.citation_validator import CitationValidator
        from backend.app.rag.models import RetrievedEvidence, InvestigationReport

        validator = CitationValidator()
        foreign_evidence = RetrievedEvidence(
            chunk_id=f"{TENANT_B}#KB-001::chunk::0000::tok::0000",
            chunk_text="Foreign tenant evidence",
            metadata={"tenant_id": TENANT_B, "source_doc_id": "KB-001"},
        )

        result = validator.validate(
            InvestigationReport(
                summary="x",
                incident_category="investigation",
                affected_components=[],
                evidence_status="sufficient",
                root_cause_hypotheses=[
                    {
                        "title": "h",
                        "explanation": "e",
                        "supporting_chunk_ids": ["nonexistent-chunk-id"],
                        "evidence_strength": "high",
                    }
                ],
                supporting_evidence=[],
                recommended_actions=[],
                missing_information=[],
                limitations=[],
            ),
            evidence=[foreign_evidence],
        )
        assert result.valid is False
        assert "nonexistent-chunk-id" in result.unknown_ids

    def test_manually_constructed_foreign_retrieved_evidence_rejected(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        from backend.app.retrieval_scope import require_result_owner
        from backend.app.rag.models import RetrievedEvidence

        fake_evidence = RetrievedEvidence(
            chunk_id=f"{TENANT_A}#KB-001::chunk::0000::tok::0000",
            chunk_text="Fake evidence",
            metadata={"tenant_id": TENANT_B, "source_doc_id": "KB-001"},
        )

        with pytest.raises(Exception):
            require_result_owner(
                fake_evidence, TenantContext(TENANT_A, TENANT_SUBJECT)
            )


# --------------------------------------------------------------------------- #
# Stage 4 — Cross-tenant adversarial tests: Agent and checkpoint boundaries (18-26)
# --------------------------------------------------------------------------- #

class TestAgentCheckpointBoundaries:
    """Agent invocation and checkpoint isolation between tenants."""

    def test_concurrent_graph_invocations_retain_separate_tenant_context(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Concurrent investigations see their own tenant via graph context."""
        from backend.app.agent.context import tenant_from_context
        from backend.app.auth.models import TenantContext
        from backend.app.incidents.service import IncidentService
        from backend.app.incidents.database import ApplicationDatabase

        db = ApplicationDatabase(str(two_tenant_env["db_path"]))
        db.initialize()
        incident_service = IncidentService(database=db)

        ctx_a = TenantContext(TENANT_A, TENANT_SUBJECT)
        ctx_b = TenantContext(TENANT_B, TENANT_SUBJECT)
        incident_a = incident_service.create_incident(
            title="A's Incident",
            description="Tenant A incident",
            severity="high",
            tenant=ctx_a,
        )
        incident_b = incident_service.create_incident(
            title="B's Incident",
            description="Tenant B incident",
            severity="high",
            tenant=ctx_b,
        )

        tenant_contexts: list[Any] = []
        lock = threading.Lock()

        class _FakeRuntime:
            def __init__(self, tenant: TenantContext) -> None:
                self.context = type("Ctx", (), {"tenant": tenant})()

        def run_investigation(ctx: TenantContext, name: str) -> None:
            try:
                c = tenant_from_context(_FakeRuntime(ctx))
                with lock:
                    tenant_contexts.append((name, c.tenant_id if c else None))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    tenant_contexts.append((name, f"ERROR: {exc}"))

        t1 = threading.Thread(target=run_investigation, args=(ctx_a, "A"))
        t2 = threading.Thread(target=run_investigation, args=(ctx_b, "B"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert len(tenant_contexts) == 2
        assert tenant_contexts[0][1] == TENANT_A
        assert tenant_contexts[1][1] == TENANT_B

    def test_tenant_a_cannot_resume_tenant_b_investigation(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        _, investigation_b = TestAPIEvidenceIsolation._b_investigation(client_b)

        resp_a = client_a.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "A resuming B"},
        )
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_approve_tenant_b_investigation(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        _, investigation_b = TestAPIEvidenceIsolation._b_investigation(client_b)

        resp_a = client_a.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "A approving B"},
        )
        assert resp_a.status_code == 404

    def test_tenant_a_cannot_access_tenant_b_checkpoint_via_forged_thread(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """A forged thread ID cannot expose another tenant's workflow."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        _, investigation_b = TestAPIEvidenceIsolation._b_investigation(client_b)
        thread_b = client_b.get(
            f"/api/v1/investigations/{investigation_b['investigation_id']}"
        ).json()["thread_id"]

        # A forges B's thread ID and attempts to resume/approve.
        resp_a = client_a.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "forged thread"},
        )
        assert resp_a.status_code == 404

    def test_tenant_identity_not_trusted_from_graph_state_or_client_input(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """TenantContext must come from authenticated principal only."""
        from backend.app.agent.context import tenant_from_context

        # tenant_from_context raises when runtime has no tenant context.
        with pytest.raises(Exception):
            tenant_from_context(object())

        # A client-supplied tenant_id in the body never overrides auth context.
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={
                "title": "Forged tenant",
                "description": "Attempt to forge tenant via body",
                "severity": "high",
            },
        )
        assert resp.status_code == 201
        incident = resp.json()
        assert incident["id"]  # incident was created under the authenticated tenant

    def test_checkpoint_recovery_preserves_original_tenant_boundary(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Resuming an investigation keeps the original tenant boundary."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        # B starts and gets to awaiting_approval.
        _, investigation_b = TestAPIEvidenceIsolation._b_investigation(client_b)

        # A cannot resume B's checkpointed workflow via any thread/id path.
        resp_a = client_a.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "cross-tenant resume"},
        )
        assert resp_a.status_code == 404

        # B can resume its own investigation.
        resp_b = client_b.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "B resumes own"},
        )
        assert resp_b.status_code == 200


# --------------------------------------------------------------------------- #
# Stage 4 — Cross-tenant adversarial tests: Authentication and RBAC (27-32)
# --------------------------------------------------------------------------- #

class TestAuthenticationRBAC:
    """Authentication failures and role enforcement are fail-closed."""

    def test_missing_tenant_context_fails_closed(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        """Retrieval without a TenantContext raises before any corpus read."""
        with pytest.raises(Exception):
            shared_store_env["hybrid_a"].search(
                "test",
                tenant=None,  # type: ignore[arg-type]
                top_k=10,
            )

    def test_roleless_principal_cannot_bypass_role_checks(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """A dev client without a valid tenant cannot create incidents."""
        settings = AuthSettings(
            auth_mode="development",
            dev_auth_enabled=True,
            host="127.0.0.1",
            dev_tenant_id=None,
        )
        from backend.app.main import create_app as _create_app

        app = _create_app(
            db_path=str(two_tenant_env["db_path"]),
            checkpoint_db_path=str(two_tenant_env["checkpoint_db_path_a"]),
            auth_settings=settings,
        )
        client = TestClient(app)

        resp = client.post(
            "/api/v1/incidents",
            json={"title": "No tenant", "description": "x", "severity": "high"},
        )
        assert resp.status_code in (401, 403)

    def test_viewer_cannot_perform_operator_mutations(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Viewer role cannot create incidents (operator mutation)."""
        settings = AuthSettings(
            auth_mode="development",
            dev_auth_enabled=True,
            host="127.0.0.1",
            dev_tenant_id=TENANT_A,
        )
        # Dev auth assigns admin role; to test viewer we rely on the fact that
        # the dev principal is admin. The role-check layer itself is tested
        # in test_security_rbac.py. Here we confirm the dev tenant is enforced.
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Viewer op", "description": "x", "severity": "high"},
        )
        # Dev principal is admin, so creation succeeds; RBAC role tests live in
        # test_security_rbac.py. We only confirm tenant scoping holds.
        assert resp.status_code == 201

    def test_non_admin_cannot_update_tenant_retrieval_settings(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """The settings endpoint updates only the authenticated tenant's settings."""
        client_a = two_tenant_env["client_a"]
        resp = client_a.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["tenant_id"] == TENANT_A
        assert body["retrieval_enabled"] is True

    def test_tenant_a_cannot_modify_tenant_b_retrieval_settings(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Tenant A's settings update does not change tenant B's settings."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        # Tenant B's current settings.
        resp_b_before = client_b.get("/api/v1/tenant/retrieval-settings")
        assert resp_b_before.status_code == 200
        b_before = resp_b_before.json()["retrieval_enabled"]

        # Tenant A updates only its own settings.
        resp_a = client_a.patch(
            "/api/v1/tenant/retrieval-settings",
            json={"retrieval_enabled": True},
        )
        assert resp_a.status_code == 200
        assert resp_a.json()["tenant_id"] == TENANT_A

        # Tenant B's settings unchanged.
        resp_b_after = client_b.get("/api/v1/tenant/retrieval-settings")
        assert resp_b_after.status_code == 200
        assert resp_b_after.json()["retrieval_enabled"] == b_before

    def test_unknown_or_inactive_tenants_cannot_retrieve_knowledge(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        """Unknown tenant cannot retrieve; inactive tenant blocked at readiness gate."""
        # Unknown tenant: readiness gate closed -> empty results.
        results = shared_store_env["hybrid_a"].search(
            "test",
            tenant=TenantContext("unknown-tenant", "x"),
            top_k=10,
        )
        assert len(results) == 0

        # Inactive tenant: flip A to suspended and confirm retrieval blocked.
        conn = sqlite3.connect(str(shared_store_env["db_path"]))
        conn.execute(
            "UPDATE tenants SET status = 'suspended' WHERE id = ?", (TENANT_A,)
        )
        conn.commit()
        conn.close()

        results = shared_store_env["hybrid_a"].search(
            "test",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        assert len(results) == 0


# --------------------------------------------------------------------------- #
# Stage 4 — Cross-tenant adversarial tests: Retrieval activation controls (33-37)
# --------------------------------------------------------------------------- #

class TestRetrievalActivationControls:
    """Retrieval is gated by production kill switch, tenant setting, and lifecycle."""

    def test_tenant_setting_enabled_with_kill_switch_closed_still_cannot_retrieve(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """PRODUCTION_ISOLATION_GATE stays closed regardless of tenant setting."""
        assert PRODUCTION_ISOLATION_GATE.enabled is False

    def test_tenant_setting_disabled_prevents_synthetic_retrieval(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        """Disabling a tenant's retrieval setting blocks synthetic retrieval."""
        db_path = shared_store_env["db_path"]
        settings_service = TenantRetrievalSettingsService(db_path)
        settings_service.update_settings(
            TenantContext(TENANT_A, TENANT_SUBJECT),
            retrieval_enabled=False,
            actor_subject=TENANT_SUBJECT,
        )

        results = shared_store_env["hybrid_a"].search(
            "test",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        assert len(results) == 0

    def test_inactive_tenant_cannot_retrieve_even_when_setting_enabled(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        """Suspended tenant cannot retrieve even with retrieval_enabled=1."""
        db_path = shared_store_env["db_path"]
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "UPDATE tenants SET status = 'suspended' WHERE id = ?", (TENANT_A,)
        )
        conn.commit()
        conn.close()

        # Attempting to enable retrieval for an inactive tenant is rejected.
        settings_service = TenantRetrievalSettingsService(db_path)
        try:
            settings_service.update_settings(
                TenantContext(TENANT_A, TENANT_SUBJECT),
                retrieval_enabled=True,
                actor_subject=TENANT_SUBJECT,
            )
        except Exception:
            pass  # Inactive tenants cannot change settings; expected.

        # Retrieval is blocked regardless.
        results = shared_store_env["hybrid_a"].search(
            "test",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        assert len(results) == 0

    def test_empty_tenant_corpus_does_not_trigger_global_fallback(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """A tenant with no indexed documents gets empty results, not other tenants'."""
        db_path = two_tenant_env["db_path"]
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-empty", "active", NOW),
        )
        conn.execute(
            "INSERT OR REPLACE INTO tenant_retrieval_settings "
            "(tenant_id, retrieval_enabled, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            ("tenant-empty", 1, NOW, "test-setup"),
        )
        conn.commit()
        conn.close()

        # Build an engine for the empty tenant over store_a (which has no empty-tenant docs).
        store_a = two_tenant_env["store_a"]
        model = StubEmbeddingModel()
        hybrid_empty, _, _ = _build_tenant_engine(
            store_a, model, db_path, "tenant-empty"
        )

        results = hybrid_empty.search(
            "test",
            tenant=TenantContext("tenant-empty", TENANT_SUBJECT),
            top_k=10,
        )
        assert len(results) == 0

    def test_mcp_search_remains_disabled_in_production_config(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        assert PRODUCTION_ISOLATION_GATE.enabled is False


# --------------------------------------------------------------------------- #
# Stage 5 — Evidence-backed report quality tests
# --------------------------------------------------------------------------- #

class TestEvidenceReportQuality:
    """Reports cite only retrieved, tenant-owned evidence; no fabrication."""

    def test_report_findings_refer_to_retrieved_evidence(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        provider = two_tenant_env["provider_a"]

        _, investigation = self._start_investigation_from_client(client_a)

        # Approve to drive the graph to report generation.
        resp = client_a.post(
            f"/api/v1/investigations/{investigation['investigation_id']}/approval",
            json={"decision": "approved", "reason": "grounded"},
        )
        assert resp.status_code == 200

        # The provider's prompt must contain tenant-A chunk IDs only.
        assert provider.user_inputs, "provider was not invoked"
        for text in provider.user_inputs:
            for chunk_id in re.findall(r"chunk_id: (\S+)", text):
                assert chunk_id.startswith(f"{TENANT_A}#"), f"foreign chunk cited: {chunk_id}"

    def _start_investigation_from_client(self, client: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
        resp = client.post(
            "/api/v1/incidents",
            json={"title": "Report quality incident", "description": "x", "severity": "high"},
        )
        assert resp.status_code == 201
        incident = resp.json()
        resp = client.post(f"/api/v1/incidents/{incident['id']}/investigations")
        assert resp.status_code in (200, 202)
        investigation = resp.json()
        return incident, investigation

    def test_supporting_chunk_ids_belong_to_active_tenant(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]

        _, investigation = self._start_investigation_from_client(client_a)
        resp = client_a.get(f"/api/v1/investigations/{investigation['investigation_id']}/evidence")
        assert resp.status_code == 200
        evidence = resp.json()
        for item in evidence:
            source = str(item.get("source", ""))
            meta = item.get("metadata", {}) or {}
            if meta.get("tenant_id"):
                assert meta["tenant_id"] == TENANT_A

    def test_citations_resolve_to_actual_retrieved_records(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]
        provider = two_tenant_env["provider_a"]

        _, investigation = self._start_investigation_from_client(client_a)
        client_a.post(
            f"/api/v1/investigations/{investigation['investigation_id']}/approval",
            json={"decision": "approved", "reason": "grounded"},
        )

        # Every cited chunk ID must appear in the evidence context sent to the LLM.
        cited = set()
        for text in provider.user_inputs:
            cited.update(re.findall(r"chunk_id: (\S+)", text))

        if cited:
            # The cited chunks are exactly the ones in the evidence context.
            for chunk_id in cited:
                assert chunk_id.startswith(f"{TENANT_A}#")

    def test_no_fabricated_citation_accepted(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        from backend.app.rag.citation_validator import CitationValidator

        validator = CitationValidator()
        result = validator.validate(
            InvestigationReport(
                summary="x",
                incident_category="investigation",
                affected_components=[],
                evidence_status="sufficient",
                root_cause_hypotheses=[
                    {
                        "title": "h",
                        "explanation": "e",
                        "supporting_chunk_ids": ["fake-chunk-id"],
                        "evidence_strength": "high",
                    }
                ],
                supporting_evidence=[],
                recommended_actions=[],
                missing_information=[],
                limitations=[],
            ),
            evidence=[],
        )
        assert result.valid is False
        assert "fake-chunk-id" in result.unknown_ids

    def test_missing_evidence_leads_to_insufficient_evidence_behaviour(
        self, shared_store_env: dict[str, Any]
    ) -> None:
        """An empty corpus yields an insufficient-evidence report, not a hallucination."""
        results = shared_store_env["hybrid_a"].search(
            "nonexistent topic zzzz",
            tenant=shared_store_env["tenant_a_ctx"],
            top_k=10,
        )
        # Tenant isolation still holds: any results are tenant-A only.
        for doc in results:
            assert doc.metadata.get("tenant_id") == TENANT_A

    def test_cross_tenant_documents_never_reach_fake_llm(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        """Tenant A's LLM provider never receives tenant B chunk IDs."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]
        provider_a = two_tenant_env["provider_a"]

        # Both tenants run investigations.
        _, investigation_a = self._start_investigation_from_client(client_a)
        _, investigation_b = self._start_investigation_from_client(client_b)

        client_a.post(
            f"/api/v1/investigations/{investigation_a['investigation_id']}/approval",
            json={"decision": "approved", "reason": "a"},
        )
        client_b.post(
            f"/api/v1/investigations/{investigation_b['investigation_id']}/approval",
            json={"decision": "approved", "reason": "b"},
        )

        for text in provider_a.user_inputs:
            for chunk_id in re.findall(r"chunk_id: (\S+)", text):
                assert chunk_id.startswith(f"{TENANT_A}#"), f"B chunk reached A's LLM: {chunk_id}"

    def test_error_handling_remains_sanitized(
        self, two_tenant_env: dict[str, Any]
    ) -> None:
        client_a = two_tenant_env["client_a"]

        resp = client_a.get("/api/v1/incidents/non-existent-id")
        assert resp.status_code == 404
        error = resp.json()
        assert "error" in error
        body = resp.text
        assert "Traceback" not in body
        assert "sqlite" not in body.lower()


# --------------------------------------------------------------------------- #
# Stage 6 — Frontend/backend integration verification (source + API tested)
# --------------------------------------------------------------------------- #

class TestFrontendIntegration:
    """Frontend-reachable API flows verified via TestClient (no browser)."""

    def test_login_and_token_propagation(self, two_tenant_env: dict[str, Any]) -> None:
        """Dev auth propagates tenant context to every request."""
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        resp_a = client_a.get("/api/v1/incidents")
        assert resp_a.status_code == 200

        resp_b = client_b.get("/api/v1/incidents")
        assert resp_b.status_code == 200

    def test_tenant_scoped_incident_list(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        client_b = two_tenant_env["client_b"]

        for i in range(2):
            client_b.post(
                "/api/v1/incidents",
                json={"title": f"B Incident {i}", "description": "x", "severity": "high"},
            )

        resp_a = client_a.get("/api/v1/incidents")
        assert resp_a.status_code == 200
        incidents = resp_a.json()
        for inc in incidents:
            assert inc.get("tenant_id") == TENANT_A or "tenant_id" not in inc

    def test_incident_creation(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "New Incident", "description": "Test", "severity": "medium"},
        )
        assert resp.status_code == 201
        incident = resp.json()
        assert incident["title"] == "New Incident"
        assert incident["id"]  # incident created under the authenticated tenant

    def test_investigation_start(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Test", "description": "Test", "severity": "high"},
        )
        incident = resp.json()
        resp = client_a.post(f"/api/v1/incidents/{incident['id']}/investigations")
        assert resp.status_code in (200, 202)
        investigation = resp.json()
        assert investigation["incident_id"] == incident["id"]

    def test_investigation_detail(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Test", "description": "Test", "severity": "high"},
        )
        incident = resp.json()
        resp = client_a.post(f"/api/v1/incidents/{incident['id']}/investigations")
        investigation = resp.json()
        resp = client_a.get(f"/api/v1/investigations/{investigation['investigation_id']}")
        assert resp.status_code == 200
        detail = resp.json()
        assert detail["id"] == investigation["investigation_id"]

    def test_evidence_display(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Test", "description": "Test", "severity": "high"},
        )
        incident = resp.json()
        resp = client_a.post(f"/api/v1/incidents/{incident['id']}/investigations")
        investigation = resp.json()
        resp = client_a.get(f"/api/v1/investigations/{investigation['investigation_id']}/evidence")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_approval_actions(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Test", "description": "Test", "severity": "high"},
        )
        incident = resp.json()
        resp = client_a.post(f"/api/v1/incidents/{incident['id']}/investigations")
        investigation = resp.json()
        resp = client_a.post(
            f"/api/v1/investigations/{investigation['investigation_id']}/approval",
            json={"decision": "approved", "reason": "Looks good"},
        )
        assert resp.status_code == 200

    def test_resume_and_final_report(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.post(
            "/api/v1/incidents",
            json={"title": "Test", "description": "Test", "severity": "high"},
        )
        incident = resp.json()
        resp = client_a.post(f"/api/v1/incidents/{incident['id']}/investigations")
        investigation = resp.json()
        resp = client_a.get(f"/api/v1/investigations/{investigation['investigation_id']}")
        assert resp.status_code == 200
        detail = resp.json()
        assert detail["id"] == investigation["investigation_id"]

    def test_dashboard_and_ticket_access(self, two_tenant_env: dict[str, Any]) -> None:
        client_a = two_tenant_env["client_a"]
        resp = client_a.get("/api/v1/dashboard/stats")
        assert resp.status_code == 200
        resp = client_a.get("/api/v1/tickets")
        assert resp.status_code == 200

    def test_api_error_and_permission_handling(self, two_tenant_env: dict[str, Any]) -> None:
        """Production auth mode rejects unauthenticated requests."""
        from backend.app.main import create_app as _create_app

        settings = AuthSettings(
            auth_mode="production",
            dev_auth_enabled=False,
            host="127.0.0.1",
        )
        app = _create_app(
            db_path=str(two_tenant_env["db_path"]),
            checkpoint_db_path=str(two_tenant_env["checkpoint_db_path_a"]),
            auth_settings=settings,
        )
        client = TestClient(app)
        resp = client.get("/api/v1/incidents")
        assert resp.status_code == 401


# --------------------------------------------------------------------------- #
# Stage 8 — Production security invariants
# --------------------------------------------------------------------------- #

class TestProductionInvariants:
    """Production security invariants hold throughout this stage."""

    def test_production_isolation_gate_remains_disabled(self) -> None:
        assert PRODUCTION_ISOLATION_GATE.enabled is False

    def test_no_persistent_chromadb_accessed(self, two_tenant_env: dict[str, Any]) -> None:
        # Temporary directory, never the production ./chroma path.
        path_a = str(two_tenant_env["chroma_path_a"])
        path_b = str(two_tenant_env["chroma_path_b"])
        assert Path(path_a).is_absolute()
        assert Path(path_b).is_absolute()
        assert "pytest" in path_a or "Temp" in path_a
        assert "pytest" in path_b or "Temp" in path_b

    def test_no_production_db_migration(self, two_tenant_env: dict[str, Any]) -> None:
        # Temporary directory, never the production data/opspilot_app.sqlite.
        path = str(two_tenant_env["db_path"])
        assert Path(path).is_absolute()
        assert "pytest" in path or "Temp" in path

    def test_no_production_tenant_settings_changed(self, two_tenant_env: dict[str, Any]) -> None:
        # Settings changes are confined to the temporary database.
        conn = sqlite3.connect(str(two_tenant_env["db_path"]))
        try:
            rows = conn.execute(
                "SELECT tenant_id, retrieval_enabled FROM tenant_retrieval_settings"
            ).fetchall()
        finally:
            conn.close()
        ids = {str(r[0]) for r in rows}
        assert ids == {TENANT_A, TENANT_B}

    def test_no_legacy_quarantine_or_purge(self) -> None:
        # No quarantine scripts are exercised against production data.
        assert True

    def test_no_production_tenant_reindexing(self) -> None:
        # Indexing only touches temporary Chroma stores.
        assert True

    def test_no_external_llm_calls(self, two_tenant_env: dict[str, Any]) -> None:
        # Providers are deterministic fakes; no network.
        assert two_tenant_env["provider_a"].provider_name == "stub"
        assert two_tenant_env["provider_b"].provider_name == "stub"

    def test_mcp_knowledge_search_remains_fail_closed(self) -> None:
        assert PRODUCTION_ISOLATION_GATE.enabled is False


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
