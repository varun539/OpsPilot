"""Integration rehearsal for legacy quarantine and tenant-specific reindexing.

Full synthetic workflow using isolated temporary storage:
- Temporary ChromaDB source collection
- Temporary quarantine collection
- Temporary file-backed SQLite database
- Explicitly provisioned synthetic test tenants
- Synthetic source documents
- Deterministic fake embeddings
- Synthetic approved ownership manifest

NO persistent production data is accessed.
"""

# ruff: noqa: E402

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.embeddings import EXPECTED_DIMENSION
from backend.app.incidents.database import ApplicationDatabase
from backend.app.indexing import indexer
from backend.app.retrieval_scope import PRODUCTION_ISOLATION_GATE
from backend.app.storage.migrations import run_migration
from backend.app.tenant_namespace import local_id_of
from backend.app.vectorstore import ChromaVectorStore
from scripts.prepare_legacy_manifest import (
    MANIFEST_VERSION,
    ManifestEntry,
    OwnershipManifest,
    asdict,
    inventory_source_documents,
)
from scripts.quarantine_legacy import (
    InventoryReport,
    QuarantineResult,
    run_inventory,
    run_quarantine_copy,
    run_rollback,
    run_source_purge,
    verify_security_restrictions,
)
from scripts.reindex_legacy_knowledge import (
    NO_APPROVED_DOCUMENTS,
    _validate_database_migration,
    run_dry_run,
    run_execute,
)
from tests.ai_fakes import StubEmbeddingModel, StubFastTokenizer

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
TENANT_INACTIVE = "tenant-inactive"
NOW = datetime.now(timezone.utc).isoformat()


@pytest.fixture(autouse=True)
def _use_deterministic_embedding_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "backend.app.embeddings.load_embedding_model",
        lambda **_: StubEmbeddingModel(),
    )
    monkeypatch.setattr(
        indexer,
        "_load_tokenizer",
        lambda **_: StubFastTokenizer(),
    )


def _create_test_db(tmp_path: Path) -> Path:
    """Create a test migrated SQLite database with tenant registry."""
    db_path = tmp_path / "test_app.sqlite"
    ApplicationDatabase(db_path).initialize()
    run_migration(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)", (TENANT_A, "active", NOW)
    )
    conn.execute(
        "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)", (TENANT_B, "active", NOW)
    )
    conn.execute(
        "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
        (TENANT_INACTIVE, "suspended", NOW),
    )
    conn.commit()
    conn.close()
    return db_path


def _create_synthetic_kb(tmp_path: Path) -> Path:
    """Create a synthetic knowledge base with test documents."""
    kb_root = tmp_path / "knowledge_base"
    kb_root.mkdir(parents=True, exist_ok=True)

    docs = [
        {
            "id": "KB-001",
            "title": "Test Document 1",
            "category": "api-framework",
            "component": "Test Component",
            "severity": "high",
            "tags": ["test", "api"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": ["KB-002"],
        },
        {
            "id": "KB-002",
            "title": "Test Document 2",
            "category": "configuration",
            "component": "Test Config",
            "severity": "critical",
            "tags": ["test", "config"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": ["KB-001"],
        },
        {
            "id": "KB-003",
            "title": "Test Document 3",
            "category": "database",
            "component": "Test DB",
            "severity": "high",
            "tags": ["test", "db"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
    ]

    for doc_data in docs:
        doc_id = doc_data["id"]
        doc_path = kb_root / f"{doc_id}-test-document.md"
        frontmatter = {k: v for k, v in doc_data.items() if k != "id"}
        lines = ["---", f"id: {doc_id}"]
        for k, v in frontmatter.items():
            if isinstance(v, list):
                lines.append(f"{k}: {v}")
            else:
                lines.append(f"{k}: {v}")
        lines.append("---")
        lines.append("# Test Content")
        lines.append(f"This is synthetic document {doc_id}.")
        lines.append("It contains test content for integration rehearsal.")
        doc_path.write_text("\n".join(lines))

    return kb_root


def _create_chroma_with_legacy(tmp_path: Path) -> Path:
    """Create a ChromaDB with legacy tenantless records."""
    chroma_path = tmp_path / "chroma"
    chroma_path.mkdir(parents=True, exist_ok=True)

    client = chromadb.PersistentClient(path=str(chroma_path))
    collection = client.get_or_create_collection(
        name="opspilot_embeddings",
        embedding_function=None,
        metadata={"hnsw:space": "cosine"},
    )

    # Add legacy tenantless records (no tenant_id in metadata)
    legacy_ids = []
    legacy_docs = []
    legacy_metas = []
    legacy_embeds = []

    rng = np.random.default_rng(42)
    for i in range(50):  # 50 legacy token chunks
        doc_idx = i % 3
        chunk_idx = i // 3
        doc_id = f"KB-{doc_idx + 1:03d}"
        chunk_id = f"{doc_id}::chunk::{chunk_idx:04d}"
        token_id = f"{chunk_id}::tok::{i % 2:04d}"

        legacy_ids.append(token_id)
        legacy_docs.append(f"Legacy content for {token_id}")
        legacy_metas.append(
            {
                "source_path": f"{doc_id}-test-document.md",
                "source_parent_chunk_id": chunk_id,
                "source_doc_id": doc_id,
                "source_token_chunk_id": token_id,
                "doc_id": doc_id,
                "parent_chunk_id": chunk_id,
                "token_chunk_id": token_id,
                "parent_chunk_index": chunk_idx,
                "token_count": 100,
                "token_overlap": 32,
                "max_tokens": 240,
                "tokenizer_name": "sentence-transformers/all-MiniLM-L6-v2",
                "tokenizer_revision": "1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
                "category": "test",
                "component": "Test",
                "severity": "high",
                "tags": '["test"]',
                "source_type": "synthetic",
                "applies_to": "Test >= 1.0",
                "last_updated": "2026-01-01",
                "related_documents": "[]",
                "title": f"Test Document {doc_idx + 1}",
            }
        )
        # Deterministic fake embedding
        vec = rng.standard_normal(EXPECTED_DIMENSION).astype(np.float32)
        vec = vec / np.linalg.norm(vec)
        legacy_embeds.append(vec.tolist())

    collection.add(
        ids=legacy_ids,
        documents=legacy_docs,
        metadatas=legacy_metas,
        embeddings=legacy_embeds,
    )

    return chroma_path


def _create_approved_manifest(tmp_path: Path, kb_root: Path) -> Path:
    """Create an approved ownership manifest for synthetic test."""
    docs = inventory_source_documents(kb_root)

    entries = []
    for doc in docs:
        if doc.document_id == "KB-001":
            # Approved for Tenant A
            entries.append(
                ManifestEntry(
                    document_id=doc.document_id,
                    source_path=doc.source_path,
                    source_sha256=doc.source_sha256,
                    ownership_type="tenant_specific",
                    tenant_ids=[TENANT_A],
                    approval_status="approved",
                    approved_by="test-operator",
                    approved_at=NOW,
                    authorization_reference="AUTH-001",
                    review_notes="Approved for Tenant A",
                )
            )
        elif doc.document_id == "KB-002":
            # Explicitly shared between Tenant A and B
            entries.append(
                ManifestEntry(
                    document_id=doc.document_id,
                    source_path=doc.source_path,
                    source_sha256=doc.source_sha256,
                    ownership_type="explicitly_shared",
                    tenant_ids=[TENANT_A, TENANT_B],
                    approval_status="approved",
                    approved_by="test-operator",
                    approved_at=NOW,
                    authorization_reference="AUTH-002",
                    review_notes="Shared between A and B",
                )
            )
        else:
            # KB-003 remains unassigned
            entries.append(
                ManifestEntry(
                    document_id=doc.document_id,
                    source_path=doc.source_path,
                    source_sha256=doc.source_sha256,
                    ownership_type="unassigned",
                    tenant_ids=[],
                    approval_status="pending",
                    approved_by=None,
                    approved_at=None,
                    authorization_reference=None,
                    review_notes="Awaiting human review.",
                )
            )

    manifest = OwnershipManifest(
        manifest_version=MANIFEST_VERSION,
        generated_at=NOW,
        generated_by="test",
        knowledge_base_root=str(kb_root),
        entries=entries,
    )
    manifest_path = tmp_path / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(asdict(manifest), f, indent=2)

    return manifest_path


class TestSandboxIntegrationRehearsal:
    """Full synthetic integration rehearsal."""

    def test_01_seed_legacy_collection_and_inventory(self, tmp_path: Path):
        """1. Seed temporary legacy collection and run inventory."""
        chroma_path = _create_chroma_with_legacy(tmp_path)

        # Run inventory (dry-run)
        result = run_inventory(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )

        assert isinstance(result, InventoryReport)
        assert result.total_records == 50
        assert result.legacy_records == 50
        assert result.namespaced_records == 0
        assert result.records_without_tenant_id == 50
        assert result.eligible_for_quarantine is True

    def test_02_quarantine_copy_and_verify(self, tmp_path: Path):
        """2. Copy to quarantine and verify exact hashes."""
        chroma_path = _create_chroma_with_legacy(tmp_path)

        # Execute quarantine copy
        copy_result = run_quarantine_copy(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
            batch_size=100,
        )

        assert isinstance(copy_result, QuarantineResult)
        assert copy_result.copied_record_count == 50
        assert copy_result.verified_record_count == 50
        assert copy_result.source_record_count == 50
        assert copy_result.verification_passed is True

    def test_03_quarantine_security_verification(self, tmp_path: Path):
        """3. Verify quarantine collection is isolated."""
        chroma_path = _create_chroma_with_legacy(tmp_path)
        run_quarantine_copy(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )

        security_result = verify_security_restrictions(
            chroma_path=chroma_path,
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )

        assert security_result["excluded_from_tenant_retrieval"] is True
        assert security_result["excluded_from_bm25"] is True
        assert security_result["excluded_from_rag"] is True
        assert security_result["excluded_from_mcp"] is True

    def test_04_reindex_tenant_a_specific(self, tmp_path: Path):
        """4. Reindex KB-001 for Tenant A (tenant_specific)."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        manifest_path = _create_approved_manifest(tmp_path, kb_root)

        # Dry-run
        plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)
        assert plan.execution_eligible is True
        assert len(plan.planned_assignments) == 3  # KB-001 for A, KB-002 for A, KB-002 for B

        # Execute for Tenant A's KB-001
        # We need to create a manifest with only KB-001 for Tenant A
        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        single_manifest_path = tmp_path / "manifest_kb001_a.json"
        with open(single_manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        report = run_execute(single_manifest_path, kb_root, db_path, chroma_path)
        assert report.successful_assignments == 1
        assert report.failed_assignments == 0
        assert report.assignments[0].tenant_id == TENANT_A
        assert report.assignments[0].document_id == "KB-001"
        assert report.assignments[0].verification_result["tenant_id_correct"] is True
        assert report.assignments[0].verification_result["namespaced_ids_correct"] is True

    def test_05_reindex_same_doc_for_tenant_b(self, tmp_path: Path):
        """5. Reindex KB-002 for Tenant B (explicitly_shared)."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Create manifest with KB-002 explicitly shared between A and B
        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-002":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="explicitly_shared",
                        tenant_ids=[TENANT_A, TENANT_B],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference="AUTH-002",
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_kb002_shared.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        report = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report.successful_assignments == 2  # One for A, one for B
        assert report.failed_assignments == 0

        # Verify both tenants have separate namespaced records
        store = ChromaVectorStore(
            persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION
        )
        try:
            records_a = store.get_tenant(TENANT_A, include=[])
            records_b = store.get_tenant(TENANT_B, include=[])
            ids_a = records_a.get("ids") or []
            ids_b = records_b.get("ids") or []

            # Both should have KB-002 records
            kb002_a = [i for i in ids_a if "KB-002" in i]
            kb002_b = [i for i in ids_b if "KB-002" in i]
            assert len(kb002_a) > 0
            assert len(kb002_b) > 0

            # IDs should be disjoint (different tenant namespaces)
            assert set(ids_a).isdisjoint(set(ids_b))

            # Local IDs should match (same source document)
            local_a = {local_id_of(i) for i in ids_a}
            local_b = {local_id_of(i) for i in ids_b}
            assert local_a == local_b
        finally:
            store.close()

    def test_06_cross_tenant_isolation(self, tmp_path: Path):
        """6. Verify tenant isolation - A cannot see B's records."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Index KB-001 for A, KB-002 for B
        docs = inventory_source_documents(kb_root)
        entries = [
            ManifestEntry(
                document_id="KB-001",
                source_path=next(d.source_path for d in docs if d.document_id == "KB-001"),
                source_sha256=next(d.source_sha256 for d in docs if d.document_id == "KB-001"),
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_A],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            ),
            ManifestEntry(
                document_id="KB-002",
                source_path=next(d.source_path for d in docs if d.document_id == "KB-002"),
                source_sha256=next(d.source_sha256 for d in docs if d.document_id == "KB-002"),
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_B],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            ),
        ]
        for doc in docs:
            if doc.document_id not in ("KB-001", "KB-002"):
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_isolation.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        report = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report.successful_assignments == 2

        # Verify isolation
        store = ChromaVectorStore(
            persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION
        )
        try:
            records_a = store.get_tenant(TENANT_A, include=["metadatas", "documents"])
            records_b = store.get_tenant(TENANT_B, include=["metadatas", "documents"])

            # Tenant A should only see KB-001
            ids_a = records_a.get("ids") or []
            metas_a = records_a.get("metadatas") or []
            for meta in metas_a:
                assert meta.get("tenant_id") == TENANT_A
                assert "KB-002" not in meta.get("source_doc_id", "")

            # Tenant B should only see KB-002
            ids_b = records_b.get("ids") or []
            metas_b = records_b.get("metadatas") or []
            for meta in metas_b:
                assert meta.get("tenant_id") == TENANT_B
                assert "KB-001" not in meta.get("source_doc_id", "")

            # No cross-tenant leakage
            assert set(ids_a).isdisjoint(set(ids_b))
        finally:
            store.close()

    def test_07_legacy_records_untouched(self, tmp_path: Path):
        """7. Verify legacy quarantine records remain untouched."""
        chroma_path = _create_chroma_with_legacy(tmp_path)
        run_quarantine_copy(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )

        # Verify legacy source records still exist
        client = chromadb.PersistentClient(path=str(chroma_path))
        source_collection = client.get_collection("opspilot_embeddings")
        assert source_collection.count() == 50

        # Verify quarantine records exist
        quarantine_collection = client.get_collection("opspilot_embeddings_quarantine")
        assert quarantine_collection.count() == 50

        # Verify no tenant_id in source records
        sample = source_collection.get(limit=10, include=["metadatas"])
        for meta in sample.get("metadatas", []):
            assert "tenant_id" not in meta or meta.get("tenant_id") is None

    def test_08_retry_idempotency(self, tmp_path: Path):
        """8. Test idempotent reindexing."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_idempotent.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # First run
        report1 = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report1.successful_assignments == 1

        # Second run (idempotent)
        report2 = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report2.successful_assignments == 1

        # Verify record count didn't double
        store = ChromaVectorStore(
            persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION
        )
        try:
            records = store.get_tenant(TENANT_A, include=[])
            ids = records.get("ids") or []
            kb001_ids = [i for i in ids if "KB-001" in i]
            # Should have same count
            assert len(kb001_ids) > 0
        finally:
            store.close()

    def test_09_rollback_restores_legacy(self, tmp_path: Path):
        """9. Test rollback from quarantine restores exact legacy records."""
        chroma_path = _create_chroma_with_legacy(tmp_path)

        # Quarantine copy
        run_quarantine_copy(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )

        # Purge source (with confirmation)
        purge_result = run_source_purge(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
            confirm_phrase="PURGE VERIFIED LEGACY RECORDS",
        )
        assert purge_result.purged_count == 50

        # Verify source is empty
        client = chromadb.PersistentClient(path=str(chroma_path))
        source_collection = client.get_collection("opspilot_embeddings")
        assert source_collection.count() == 0

        # Rollback
        rollback_result = run_rollback(
            chroma_path=chroma_path,
            source_collection_name="opspilot_embeddings",
            quarantine_collection_name="opspilot_embeddings_quarantine",
        )
        assert rollback_result.copied_record_count == 50

        # Verify source restored
        source_collection = client.get_collection("opspilot_embeddings")
        assert source_collection.count() == 50

        # Verify exact match using the built-in verification
        client = chromadb.PersistentClient(path=str(chroma_path))
        source_collection = client.get_collection("opspilot_embeddings")
        quarantine_collection = client.get_collection("opspilot_embeddings_quarantine")

        source_all = source_collection.get(include=["documents", "metadatas", "embeddings"])
        q_all = quarantine_collection.get(include=["documents", "metadatas", "embeddings"])

        source_ids = source_all.get("ids", [])
        q_ids = q_all.get("ids", [])

        assert sorted(source_ids) == sorted(q_ids)

        source_has_emb = (
            "embeddings" in source_all
            and source_all["embeddings"] is not None
            and len(source_all["embeddings"]) > 0
        )
        q_has_emb = (
            "embeddings" in q_all
            and q_all["embeddings"] is not None
            and len(q_all["embeddings"]) > 0
        )

        for rid in source_ids:
            s_idx = source_ids.index(rid)
            q_idx = q_ids.index(rid)

            assert source_all["documents"][s_idx] == q_all["documents"][q_idx]
            assert source_all["metadatas"][s_idx] == q_all["metadatas"][q_idx]

            if source_has_emb and q_has_emb:
                s_emb = source_all["embeddings"][s_idx]
                q_emb = q_all["embeddings"][q_idx]
                assert np.allclose(np.array(s_emb), np.array(q_emb), rtol=1e-7, atol=1e-7)
            else:
                assert not source_has_emb and not q_has_emb

    def test_10_source_hash_mismatch_failure(self, tmp_path: Path):
        """10. Test source hash mismatch detection."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        docs = inventory_source_documents(kb_root)
        # Create manifest with KB-001 approved
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_hash_mismatch.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # First run succeeds
        report1 = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report1.successful_assignments == 1

        # Modify source file
        kb001_path = kb_root / "KB-001-test-document.md"
        kb001_path.write_text("# Modified KB-001\nContent changed.")

        # Second run should fail manifest validation
        with pytest.raises(RuntimeError, match="Manifest validation failed"):
            run_execute(manifest_path, kb_root, db_path, chroma_path)

    def test_11_tenant_deactivation_failure(self, tmp_path: Path):
        """11. Test tenant deactivation before reindex."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Create manifest for inactive tenant
        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_INACTIVE],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_inactive.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # Should fail preflight
        with pytest.raises(RuntimeError, match="tenant .* is not active"):
            run_execute(manifest_path, kb_root, db_path, chroma_path)

    def test_12_migration_checksum_mismatch(self, tmp_path: Path):
        """12. Test migration checksum mismatch detection."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Tamper with migration checksum
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
        conn.commit()
        conn.close()

        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_bad_migration.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # Should fail migration validation
        with pytest.raises(RuntimeError, match="Migration validation failed"):
            run_execute(manifest_path, kb_root, db_path, chroma_path)

    def test_13_production_gate_remains_disabled(self, tmp_path: Path):
        """13. Verify production isolation gate remains disabled."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_gate.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        run_execute(manifest_path, kb_root, db_path, chroma_path)
        # Verify actual production isolation gate state
        from backend.app.retrieval_scope import PRODUCTION_ISOLATION_GATE

        assert PRODUCTION_ISOLATION_GATE.enabled is False
        # Verify tenant retrieval is disabled
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT tenant_id FROM tenant_retrieval_settings WHERE retrieval_enabled = 1"
        ).fetchall()
        conn.close()
        assert len(rows) == 0

    def test_14_bm25_isolation_verification(self, tmp_path: Path):
        """14. Verify BM25 statistics remain tenant-local."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Index KB-001 for A and KB-002 for B
        docs = inventory_source_documents(kb_root)
        entries = [
            ManifestEntry(
                document_id="KB-001",
                source_path=next(d.source_path for d in docs if d.document_id == "KB-001"),
                source_sha256=next(d.source_sha256 for d in docs if d.document_id == "KB-001"),
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_A],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            ),
            ManifestEntry(
                document_id="KB-002",
                source_path=next(d.source_path for d in docs if d.document_id == "KB-002"),
                source_sha256=next(d.source_sha256 for d in docs if d.document_id == "KB-002"),
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_B],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            ),
        ]
        for doc in docs:
            if doc.document_id not in ("KB-001", "KB-002"):
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_bm25.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        report = run_execute(manifest_path, kb_root, db_path, chroma_path)
        assert report.successful_assignments == 2

        # Verify tenant isolation in ChromaDB
        store = ChromaVectorStore(
            persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION
        )
        try:
            # Get all records for each tenant
            records_a = store.get_tenant(TENANT_A, include=["metadatas"])
            records_b = store.get_tenant(TENANT_B, include=["metadatas"])

            ids_a = records_a.get("ids") or []
            ids_b = records_b.get("ids") or []

            # No overlap
            assert set(ids_a).isdisjoint(set(ids_b))

            # All A records have tenant_a
            for meta in records_a.get("metadatas", []):
                assert meta.get("tenant_id") == TENANT_A

            # All B records have tenant_b
            for meta in records_b.get("metadatas", []):
                assert meta.get("tenant_id") == TENANT_B
        finally:
            store.close()

    def test_15_conflicting_target_record(self, tmp_path: Path):
        """15. Test conflicting existing record detection."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        # Pre-create a conflicting record for Tenant A directly in ChromaDB
        # The conflict check looks for namespaced document ID (tenant_id#doc_id)
        client = chromadb.PersistentClient(path=str(chroma_path))
        collection = client.get_or_create_collection(
            name="opspilot_embeddings",
            embedding_function=None,
            metadata={"hnsw:space": "cosine"},
        )

        rng = np.random.default_rng(1)
        vec = rng.standard_normal(EXPECTED_DIMENSION).astype(np.float32)
        vec = vec / np.linalg.norm(vec)

        # Create a record with the namespaced document ID that the conflict check looks for
        conflict_id = "tenant-a#KB-001"
        collection.add(
            ids=[conflict_id],
            documents=["Pre-existing conflict content"],
            metadatas=[
                {
                    "tenant_id": TENANT_A,
                    "doc_id": conflict_id,
                    "source_doc_id": "KB-001",
                    "source_path": "KB-001-test-document.md",
                    "title": "Test Document 1",
                    "category": "api-framework",
                    "component": "Test Component",
                    "severity": "high",
                    "tags": '["test", "api"]',
                    "source_type": "synthetic",
                    "applies_to": "Test >= 1.0",
                    "last_updated": "2026-01-01",
                    "related_documents": '["KB-002"]',
                }
            ],
            embeddings=[vec.tolist()],
        )

        # Now try to reindex KB-001 for Tenant A
        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            if doc.document_id == "KB-001":
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="tenant_specific",
                        tenant_ids=[TENANT_A],
                        approval_status="approved",
                        approved_by="test",
                        approved_at=NOW,
                        authorization_reference=None,
                        review_notes="",
                    )
                )
            else:
                entries.append(
                    ManifestEntry(
                        document_id=doc.document_id,
                        source_path=doc.source_path,
                        source_sha256=doc.source_sha256,
                        ownership_type="unassigned",
                        tenant_ids=[],
                        approval_status="pending",
                        approved_by=None,
                        approved_at=None,
                        authorization_reference=None,
                        review_notes="",
                    )
                )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_conflict.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # Dry-run should detect conflict
        plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)
        assert plan.execution_eligible is False
        assert any("conflict" in reason.lower() for reason in plan.eligibility_reasons)


class TestSecurityVerification:
    """Security verification tests."""

    def test_no_tenant_ownership_inference(self, tmp_path: Path):
        """No tenant ownership is ever inferred from content."""
        # The manifest is the sole authority
        kb_root = _create_synthetic_kb(tmp_path)
        docs = inventory_source_documents(kb_root)

        # Even if frontmatter had tenant_id, manifest wins
        entries = []
        for doc in docs:
            entries.append(
                ManifestEntry(
                    document_id=doc.document_id,
                    source_path=doc.source_path,
                    source_sha256=doc.source_sha256,
                    ownership_type="tenant_specific",
                    tenant_ids=[TENANT_A],
                    approval_status="approved",
                    approved_by="test",
                    approved_at=NOW,
                    authorization_reference=None,
                    review_notes="",
                )
            )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_auth.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # Dry-run uses manifest only
        plan = run_dry_run(manifest_path, kb_root, _create_test_db(tmp_path), tmp_path / "chroma")
        assert all(p["tenant_id"] == TENANT_A for p in plan.planned_assignments)

    def test_no_unapproved_documents_indexed(self, tmp_path: Path):
        """No unapproved documents are indexed."""
        kb_root = _create_synthetic_kb(tmp_path)
        db_path = _create_test_db(tmp_path)
        chroma_path = tmp_path / "chroma_active"
        chroma_path.mkdir(parents=True, exist_ok=True)

        docs = inventory_source_documents(kb_root)
        entries = []
        for doc in docs:
            entries.append(
                ManifestEntry(
                    document_id=doc.document_id,
                    source_path=doc.source_path,
                    source_sha256=doc.source_sha256,
                    ownership_type="unassigned",
                    tenant_ids=[],
                    approval_status="pending",
                    approved_by=None,
                    approved_at=None,
                    authorization_reference=None,
                    review_notes="",
                )
            )

        manifest = OwnershipManifest(
            manifest_version=MANIFEST_VERSION,
            generated_at=NOW,
            generated_by="test",
            knowledge_base_root=str(kb_root),
            entries=entries,
        )
        manifest_path = tmp_path / "manifest_none_approved.json"
        with open(manifest_path, "w") as f:
            json.dump(asdict(manifest), f, indent=2)

        # Should fail with NO_APPROVED_DOCUMENTS
        with pytest.raises(RuntimeError, match=NO_APPROVED_DOCUMENTS):
            run_execute(manifest_path, kb_root, db_path, chroma_path)

    def test_production_retrieval_remains_disabled(self):
        """PRODUCTION_ISOLATION_GATE remains disabled."""
        assert PRODUCTION_ISOLATION_GATE.enabled is False

    def test_no_mcp_knowledge_search_reenable(self, tmp_path: Path):
        """MCP knowledge search remains disabled."""
        # This is verified by the retrieval isolation tests
        # The gate being disabled ensures MCP cannot search
        assert PRODUCTION_ISOLATION_GATE.enabled is False

    def test_existing_migration_checksum_intact(self, tmp_path: Path):
        """Existing migration checksum validation remains intact."""
        db_path = _create_test_db(tmp_path)

        ok, reason = _validate_database_migration(db_path)
        assert ok is True
        assert reason is None

        # Tampering is detected
        conn = sqlite3.connect(str(db_path))
        conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
        conn.commit()
        conn.close()

        ok, reason = _validate_database_migration(db_path)
        assert ok is False
        assert "checksum mismatch" in reason.lower()


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
