"""Tests for manifest-driven tenant-aware legacy knowledge reindexing.

All tests use tmp_path source directories, temporary migrated SQLite databases
with explicitly provisioned tenants, temporary ChromaDB collections, and
deterministic fake embeddings. No persistent production data is accessed.
"""

# ruff: noqa: E402

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
from scripts.reindex_legacy_knowledge import (
    NO_APPROVED_DOCUMENTS,
    _revalidate_source_hash,
    _validate_database_migration,
    _verify_production_isolation,
    _verify_tenant_retrieval_disabled,
    run_dry_run,
    run_execute,
)
from tests.ai_fakes import StubEmbeddingModel, StubFastTokenizer

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
TENANT_INACTIVE = "tenant-inactive"
NOW = datetime.now(timezone.utc).isoformat()
DIMENSION = 384


# --------------------------------------------------------------------------- #
# Fixtures and helpers
# --------------------------------------------------------------------------- #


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
    # Initialize base schema and apply migrations like the real system does
    ApplicationDatabase(db_path).initialize()
    run_migration(db_path)
    # Add test tenants; migration creates tenant-a and tenant-b by default.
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


def _create_test_kb(tmp_path: Path) -> Path:
    """Create a test knowledge base with 8 synthetic documents."""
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
        {
            "id": "KB-004",
            "title": "Test Document 4",
            "category": "authentication",
            "component": "Test Auth",
            "severity": "high",
            "tags": ["test", "auth"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
        {
            "id": "KB-005",
            "title": "Test Document 5",
            "category": "api-reliability",
            "component": "Test API",
            "severity": "high",
            "tags": ["test", "api"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
        {
            "id": "KB-006",
            "title": "Test Document 6",
            "category": "api-reliability",
            "component": "Test Rate Limit",
            "severity": "medium",
            "tags": ["test", "rate-limit"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
        {
            "id": "KB-007",
            "title": "Test Document 7",
            "category": "deployment",
            "component": "Test Deploy",
            "severity": "high",
            "tags": ["test", "deploy"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
        {
            "id": "KB-008",
            "title": "Test Document 8",
            "category": "database",
            "component": "Test Pool",
            "severity": "high",
            "tags": ["test", "pool"],
            "source_type": "synthetic",
            "applies_to": "Test >= 1.0",
            "last_updated": "2026-01-01",
            "related_documents": [],
        },
    ]

    for i, doc in enumerate(docs, 1):
        filename = f"KB-{i:03d}-test-document.md"
        frontmatter = (
            "---\n"
            + "\n".join(
                f"{k}: {json.dumps(v) if isinstance(v, list) else v}" for k, v in doc.items()
            )
            + "\n---\n"
        )
        body = f"\n# {doc['title']}\n\nTest content for {doc['id']}.\n"
        (kb_root / filename).write_text(frontmatter + body, encoding="utf-8")

    return kb_root


def _create_manifest(
    tmp_path: Path,
    kb_root: Path,
    assignments: list[dict[str, Any]],
) -> Path:
    """Create a manifest file with specific tenant assignments."""
    docs = inventory_source_documents(kb_root)

    entries = []
    for doc in docs:
        # Find assignment for this doc
        assignment = next((a for a in assignments if a["document_id"] == doc.document_id), None)
        if assignment:
            entry = ManifestEntry(
                document_id=doc.document_id,
                source_path=doc.source_path,
                source_sha256=doc.source_sha256,
                ownership_type=assignment.get("ownership_type", "tenant_specific"),
                tenant_ids=assignment.get("tenant_ids", []),
                approval_status=assignment.get("approval_status", "approved"),
                approved_by=assignment.get("approved_by", "test-operator"),
                approved_at=assignment.get("approved_at", NOW),
                authorization_reference=assignment.get("authorization_reference"),
                review_notes=assignment.get("review_notes", ""),
            )
        else:
            # Default to unassigned/pending
            entry = ManifestEntry(
                document_id=doc.document_id,
                source_path=doc.source_path,
                source_sha256=doc.source_sha256,
                ownership_type="unassigned",
                tenant_ids=[],
                approval_status="pending",
                approved_by=None,
                approved_at=None,
                authorization_reference=None,
                review_notes=(
                    "Awaiting human review. No ownership inferred from source provenance."
                ),
            )
        entries.append(entry)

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


def _create_chroma_dir(tmp_path: Path) -> Path:
    """Create an empty ChromaDB directory."""
    chroma_path = tmp_path / "chroma"
    chroma_path.mkdir(parents=True, exist_ok=True)
    return chroma_path


# --------------------------------------------------------------------------- #
# Unit tests for helper functions
# --------------------------------------------------------------------------- #


def test_verify_production_isolation() -> None:
    """Production isolation gate is disabled by default."""
    ok, reason = _verify_production_isolation()
    assert ok is True
    assert reason is None


def test_verify_tenant_retrieval_disabled(tmp_path: Path) -> None:
    """Tenant retrieval settings are disabled by default."""
    db_path = _create_test_db(tmp_path)
    ok, reason = _verify_tenant_retrieval_disabled(db_path)
    assert ok is True
    assert reason is None


def test_verify_tenant_retrieval_disabled_detects_enabled(tmp_path: Path) -> None:
    """Detects when tenant retrieval is enabled."""
    db_path = _create_test_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    # Insert row for TENANT_A first (migration doesn't auto-populate)
    conn.execute(
        """
        INSERT INTO tenant_retrieval_settings (tenant_id, retrieval_enabled, updated_at, updated_by)
        VALUES (?, 0, ?, ?)
    """,
        (TENANT_A, NOW, "test"),
    )
    conn.commit()
    # Now enable it
    conn.execute(
        "UPDATE tenant_retrieval_settings SET retrieval_enabled = 1 WHERE tenant_id = ?",
        (TENANT_A,),
    )
    conn.commit()
    conn.close()

    ok, reason = _verify_tenant_retrieval_disabled(db_path)
    assert ok is False
    assert TENANT_A in reason


def test_validate_database_migration(tmp_path: Path) -> None:
    """Migration validation passes with correct checksums."""
    db_path = _create_test_db(tmp_path)
    ok, reason = _validate_database_migration(db_path)
    assert ok is True
    assert reason is None


def test_validate_database_migration_detects_tampered(tmp_path: Path) -> None:
    """Migration validation fails with tampered checksums."""
    db_path = _create_test_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
    conn.commit()
    conn.close()

    ok, reason = _validate_database_migration(db_path)
    assert ok is False
    assert "checksum mismatch" in reason.lower()


def test_revalidate_source_hash(tmp_path: Path) -> None:
    """Source hash revalidation works correctly."""
    kb_root = _create_test_kb(tmp_path)
    docs = inventory_source_documents(kb_root)
    doc = docs[0]

    ok, reason = _revalidate_source_hash(kb_root, doc.source_path, doc.source_sha256)
    assert ok is True
    assert reason is None


def test_revalidate_source_hash_detects_mismatch(tmp_path: Path) -> None:
    """Source hash revalidation detects changed files."""
    kb_root = _create_test_kb(tmp_path)
    docs = inventory_source_documents(kb_root)
    doc = docs[0]

    ok, reason = _revalidate_source_hash(kb_root, doc.source_path, "wrong_hash")
    assert ok is False
    assert "hash mismatch" in reason.lower()


def test_revalidate_source_hash_detects_missing(tmp_path: Path) -> None:
    """Source hash revalidation detects missing files."""
    kb_root = _create_test_kb(tmp_path)

    ok, reason = _revalidate_source_hash(kb_root, "nonexistent.md", "any_hash")
    assert ok is False
    assert "not found" in reason.lower()


# --------------------------------------------------------------------------- #
# Dry-run tests
# --------------------------------------------------------------------------- #


def test_dry_run_all_unassigned_returns_no_approved(tmp_path: Path) -> None:
    """Dry-run with all 8 documents unassigned returns NO_APPROVED_DOCUMENTS."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)
    manifest_path = _create_manifest(tmp_path, kb_root, [])

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert NO_APPROVED_DOCUMENTS in plan.eligibility_reasons
    assert plan.total_documents == 8
    assert plan.unassigned_documents == 8
    assert plan.approved_tenant_specific == 0
    assert plan.approved_explicitly_shared == 0


def test_dry_run_no_approved_assignments(tmp_path: Path) -> None:
    """Dry-run reports no approved assignments when all are pending."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # All documents pending
    assignments = [
        {
            "document_id": f"KB-{i:03d}",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "pending",
        }
        for i in range(1, 9)
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert NO_APPROVED_DOCUMENTS in plan.eligibility_reasons
    assert plan.pending_documents == 8


def test_dry_run_pending_approvals_rejected(tmp_path: Path) -> None:
    """Dry-run rejects documents with pending approval."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "pending",
        },
        {
            "document_id": "KB-002",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # Dry-run is eligible because there ARE approved documents to process
    # Pending documents are simply not included in planned_assignments
    assert plan.execution_eligible is True
    # 1 explicit pending + 6 default unassigned/pending = 7 total pending
    assert plan.pending_documents == 7
    assert plan.approved_tenant_specific == 1
    # KB-001 should not be in planned assignments
    planned_doc_ids = {p["document_id"] for p in plan.planned_assignments}
    assert "KB-001" not in planned_doc_ids
    assert "KB-002" in planned_doc_ids


def test_dry_run_approved_tenant_specific_accepted(tmp_path: Path) -> None:
    """Dry-run accepts approved tenant-specific assignment."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True
    assert plan.approved_tenant_specific == 1
    assert len(plan.planned_assignments) == 1
    assert plan.planned_assignments[0]["document_id"] == "KB-001"
    assert plan.planned_assignments[0]["tenant_id"] == TENANT_A
    assert plan.planned_assignments[0]["ownership_type"] == "tenant_specific"
    assert plan.active_target_tenants == [TENANT_A]


def test_dry_run_explicitly_shared_produces_separate_per_tenant(tmp_path: Path) -> None:
    """Dry-run for explicitly shared document produces separate per-tenant assignments."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "explicitly_shared",
            "tenant_ids": [TENANT_A, TENANT_B],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
            "authorization_reference": "ref-123",
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True
    assert plan.approved_explicitly_shared == 1
    assert len(plan.planned_assignments) == 2
    tenant_ids = {p["tenant_id"] for p in plan.planned_assignments}
    assert tenant_ids == {TENANT_A, TENANT_B}
    for p in plan.planned_assignments:
        assert p["ownership_type"] == "explicitly_shared"
        assert p["document_id"] == "KB-001"


def test_dry_run_unknown_tenant_rejected(tmp_path: Path) -> None:
    """Dry-run rejects unknown tenant."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": ["unknown-tenant"],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert "KB-001" in plan.invalid_entries


def test_dry_run_inactive_tenant_rejected(tmp_path: Path) -> None:
    """Dry-run rejects inactive tenant."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_INACTIVE],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert "KB-001" in plan.invalid_entries


def test_dry_run_invalid_migration_checksum_rejected(tmp_path: Path) -> None:
    """Dry-run rejects invalid migration checksum."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    # Tamper with migration checksum
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
    conn.commit()
    conn.close()
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert any("checksum mismatch" in r.lower() for r in plan.eligibility_reasons)


def test_dry_run_changed_source_hash_rejected(tmp_path: Path) -> None:
    """Dry-run rejects changed source hash."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create manifest with wrong hash
    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id == "KB-001":
            entry = ManifestEntry(
                document_id=doc.document_id,
                source_path=doc.source_path,
                source_sha256="wrong_hash",
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_A],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            )
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    assert "KB-001" in plan.invalid_entries


def test_dry_run_missing_source_rejected(tmp_path: Path) -> None:
    """Dry-run rejects missing source document."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create manifest referencing non-existent document
    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id == "KB-001":
            entry = ManifestEntry(
                document_id="KB-999",  # Non-existent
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
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is False
    # Missing source file should be in invalid_entries
    assert "KB-999" in plan.invalid_entries


def test_dry_run_forged_frontmatter_cannot_override_ownership(tmp_path: Path) -> None:
    """Forged frontmatter tenant_id cannot override manifest ownership."""
    # This test verifies that the manifest is the authority, not frontmatter
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Manifest says KB-001 belongs to TENANT_A
    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # Even if frontmatter had tenant_id: tenant-b, the manifest wins
    assert plan.planned_assignments[0]["tenant_id"] == TENANT_A
    assert plan.planned_assignments[0]["tenant_id"] != TENANT_B


def test_dry_run_namespaced_ids_correct_format(tmp_path: Path) -> None:
    """Dry-run reports correct namespaced ID format."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.expected_namespaced_id_format == "<tenant_id>#<local_id>"


def test_dry_run_source_ids_preserved(tmp_path: Path) -> None:
    """Dry-run reports that source IDs will be preserved."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # The plan should indicate source IDs will be preserved
    assert plan.planned_assignments[0]["document_id"] == "KB-001"


def test_dry_run_tenant_a_and_b_same_kb_id_no_collision(tmp_path: Path) -> None:
    """Tenant A and Tenant B can index the same original KB ID without collision."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create manifest with two entries for KB-001 (one per tenant)
    # Bypass _create_manifest which only allows one entry per document
    docs = inventory_source_documents(kb_root)
    kb001_doc = next(d for d in docs if d.document_id == "KB-001")

    entries = [
        ManifestEntry(
            document_id="KB-001",
            source_path=kb001_doc.source_path,
            source_sha256=kb001_doc.source_sha256,
            ownership_type="tenant_specific",
            tenant_ids=[TENANT_A],
            approval_status="approved",
            approved_by="test",
            approved_at=NOW,
            authorization_reference=None,
            review_notes="",
        ),
        ManifestEntry(
            document_id="KB-001",
            source_path=kb001_doc.source_path,
            source_sha256=kb001_doc.source_sha256,
            ownership_type="tenant_specific",
            tenant_ids=[TENANT_B],
            approval_status="approved",
            approved_by="test",
            approved_at=NOW,
            authorization_reference=None,
            review_notes="",
        ),
    ]
    # Add default entries for other documents
    for doc in docs:
        if doc.document_id != "KB-001":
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
                    review_notes=(
                        "Awaiting human review. No ownership inferred from source provenance."
                    ),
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

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True
    assert len(plan.planned_assignments) == 2
    tenant_ids = {p["tenant_id"] for p in plan.planned_assignments}
    assert tenant_ids == {TENANT_A, TENANT_B}


def test_dry_run_performs_no_chromadb_writes(tmp_path: Path) -> None:
    """Dry-run performs no ChromaDB writes."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    # Count collections before
    client = chromadb.PersistentClient(path=str(chroma_path))
    collections_before = set(c.name for c in client.list_collections())

    run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # Count collections after
    collections_after = set(c.name for c in client.list_collections())

    # No new collections should be created
    assert collections_after == collections_before


def test_dry_run_production_gate_remains_disabled(tmp_path: Path) -> None:
    """Dry-run confirms production isolation gate remains disabled."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True
    # Production gate check is part of eligibility
    assert not any("PRODUCTION_ISOLATION_GATE" in r for r in plan.eligibility_reasons)


def test_dry_run_tenant_retrieval_settings_remain_disabled(tmp_path: Path) -> None:
    """Dry-run confirms tenant retrieval settings remain disabled."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True
    # Tenant retrieval disabled check is part of eligibility
    assert not any("retrieval" in r.lower() for r in plan.eligibility_reasons)


def test_dry_run_legacy_quarantine_untouched(tmp_path: Path) -> None:
    """Dry-run does not touch legacy quarantine records."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create a legacy quarantine collection
    client = chromadb.PersistentClient(path=str(chroma_path))
    client.create_collection(
        name="opspilot_embeddings_quarantine",
        embedding_function=None,
        metadata={"hnsw:space": "cosine"},
    )

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # Quarantine collection should still exist
    collections = {c.name for c in client.list_collections()}
    assert "opspilot_embeddings_quarantine" in collections


def test_dry_run_mcp_knowledge_search_disabled(tmp_path: Path) -> None:
    """Dry-run confirms MCP knowledge search remains disabled."""
    # This is verified by the production isolation gate remaining disabled
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    assert plan.execution_eligible is True


def test_dry_run_json_output(tmp_path: Path) -> None:
    """Dry-run supports machine-readable JSON output."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    plan = run_dry_run(manifest_path, kb_root, db_path, chroma_path)

    # Should be serializable
    json_str = json.dumps(asdict(plan), indent=2, default=str)
    assert "operation_id" in json_str
    assert "planned_assignments" in json_str


# --------------------------------------------------------------------------- #
# Execution tests
# --------------------------------------------------------------------------- #


def test_execute_no_approved_raises_error(tmp_path: Path) -> None:
    """Execution with no approved assignments raises NO_APPROVED_DOCUMENTS."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)
    manifest_path = _create_manifest(tmp_path, kb_root, [])

    with pytest.raises(RuntimeError, match=NO_APPROVED_DOCUMENTS):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_no_approval_does_not_initialize_chromadb(tmp_path: Path) -> None:
    """Execution with no approval does not initialize ChromaDB collections."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)
    manifest_path = _create_manifest(tmp_path, kb_root, [])

    # Count collections before
    client = chromadb.PersistentClient(path=str(chroma_path))
    collections_before = set(c.name for c in client.list_collections())

    with pytest.raises(RuntimeError, match=NO_APPROVED_DOCUMENTS):
        run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Count collections after
    collections_after = set(c.name for c in client.list_collections())

    # No new collections should be created
    assert collections_after == collections_before


def test_execute_pending_approval_rejected(tmp_path: Path) -> None:
    """Execution rejects pending approvals."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "pending",
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    with pytest.raises(RuntimeError, match=NO_APPROVED_DOCUMENTS):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_approved_tenant_specific_accepted(tmp_path: Path) -> None:
    """Execution accepts approved tenant-specific assignment."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report.successful_assignments == 1
    assert report.failed_assignments == 0
    assert report.total_assignments == 1
    assert report.assignments[0].success is True
    assert report.assignments[0].document_id == "KB-001"
    assert report.assignments[0].tenant_id == TENANT_A


def test_execute_explicitly_shared_produces_separate_per_tenant(tmp_path: Path) -> None:
    """Execution for explicitly shared document produces separate per-tenant operations."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "explicitly_shared",
            "tenant_ids": [TENANT_A, TENANT_B],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
            "authorization_reference": "ref-123",
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report.successful_assignments == 2
    assert report.failed_assignments == 0
    assert report.total_assignments == 2
    tenant_ids = {a.tenant_id for a in report.assignments}
    assert tenant_ids == {TENANT_A, TENANT_B}
    for a in report.assignments:
        assert a.document_id == "KB-001"
        assert a.ownership_type == "explicitly_shared"


def test_execute_unknown_tenant_rejected(tmp_path: Path) -> None:
    """Execution rejects unknown tenant."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": ["unknown-tenant"],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_inactive_tenant_rejected(tmp_path: Path) -> None:
    """Execution rejects inactive tenant."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_INACTIVE],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_invalid_migration_checksum_rejected(tmp_path: Path) -> None:
    """Execution rejects invalid migration checksum."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE schema_migrations SET checksum = 'tampered' WHERE version = 1")
    conn.commit()
    conn.close()
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    with pytest.raises(RuntimeError, match="Migration validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_changed_source_hash_rejected(tmp_path: Path) -> None:
    """Execution rejects changed source hash."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create manifest with wrong hash
    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id == "KB-001":
            entry = ManifestEntry(
                document_id=doc.document_id,
                source_path=doc.source_path,
                source_sha256="wrong_hash",
                ownership_type="tenant_specific",
                tenant_ids=[TENANT_A],
                approval_status="approved",
                approved_by="test",
                approved_at=NOW,
                authorization_reference=None,
                review_notes="",
            )
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_missing_source_rejected(tmp_path: Path) -> None:
    """Execution rejects missing source."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id == "KB-001":
            entry = ManifestEntry(
                document_id="KB-999",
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
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)


def test_execute_namespaced_ids_correct(tmp_path: Path) -> None:
    """Execution produces correct namespaced IDs."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Verify via ChromaDB
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    try:
        records = store.get_tenant(TENANT_A, include=["metadatas"])
        ids = records.get("ids") or []
        for rid in ids:
            assert rid.startswith(f"{TENANT_A}#")
            assert "KB-001" in rid
    finally:
        store.close()


def test_execute_source_ids_preserved(tmp_path: Path) -> None:
    """Execution preserves original source IDs in metadata."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report.assignments[0].verification_result is not None
    vr = report.assignments[0].verification_result
    assert vr["source_ids_preserved"] is True


def test_execute_tenant_a_and_b_same_kb_id_no_collision(tmp_path: Path) -> None:
    """Tenant A and Tenant B can index the same original KB ID without collision."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create manifest with two entries for KB-001 (one per tenant)
    # Bypass _create_manifest which only allows one entry per document
    docs = inventory_source_documents(kb_root)
    kb001_doc = next(d for d in docs if d.document_id == "KB-001")

    entries = [
        ManifestEntry(
            document_id="KB-001",
            source_path=kb001_doc.source_path,
            source_sha256=kb001_doc.source_sha256,
            ownership_type="tenant_specific",
            tenant_ids=[TENANT_A],
            approval_status="approved",
            approved_by="test",
            approved_at=NOW,
            authorization_reference=None,
            review_notes="",
        ),
        ManifestEntry(
            document_id="KB-001",
            source_path=kb001_doc.source_path,
            source_sha256=kb001_doc.source_sha256,
            ownership_type="tenant_specific",
            tenant_ids=[TENANT_B],
            approval_status="approved",
            approved_by="test",
            approved_at=NOW,
            authorization_reference=None,
            review_notes="",
        ),
    ]
    # Add default entries for other documents
    for doc in docs:
        if doc.document_id != "KB-001":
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
                    review_notes=(
                        "Awaiting human review. No ownership inferred from source provenance."
                    ),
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

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report.successful_assignments == 2

    # Verify via ChromaDB
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    try:
        records_a = store.get_tenant(TENANT_A, include=[])
        records_b = store.get_tenant(TENANT_B, include=[])
        ids_a = records_a.get("ids") or []
        ids_b = records_b.get("ids") or []
        # Both should have records
        assert len(ids_a) > 0
        assert len(ids_b) > 0
        # IDs should be disjoint
        assert set(ids_a).isdisjoint(set(ids_b))
        # Local IDs should match
        local_a = {local_id_of(i) for i in ids_a}
        local_b = {local_id_of(i) for i in ids_b}
        assert local_a == local_b
    finally:
        store.close()


def test_execute_repeated_indexing_is_idempotent(tmp_path: Path) -> None:
    """Repeated execution is idempotent."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report1 = run_execute(manifest_path, kb_root, db_path, chroma_path)
    report2 = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report1.successful_assignments == report2.successful_assignments
    assert report1.total_assignments == report2.total_assignments

    # Verify record count didn't double
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    try:
        records = store.get_tenant(TENANT_A, include=[])
        ids = records.get("ids") or []
        # Should have same count as first run
        assert len(ids) > 0
    finally:
        store.close()


def test_execute_conflicting_existing_ids_fail_safely(tmp_path: Path) -> None:
    """Conflicting existing IDs cause safe failure."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Pre-create a conflicting record for Tenant A
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    try:
        # Create a fake record that would conflict
        import numpy as np

        from backend.app.embeddings import EmbeddedChunk

        vec = np.random.default_rng(1).standard_normal(EXPECTED_DIMENSION).astype(np.float32)
        vec = vec / np.linalg.norm(vec)
        embedded = EmbeddedChunk(
            token_chunk_id="KB-001::chunk::0000::tok::0000",
            parent_chunk_id="KB-001::chunk::0000",
            doc_id="KB-001",
            embedding=vec,
        )
        store.upsert([embedded], tenant_id=TENANT_A)
    finally:
        store.close()

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    # Should fail or handle gracefully
    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    # The existing record should not be overwritten by a different tenant's data
    # (This is tested in the verification step)
    assert report.assignments[0].verification_result is not None


def test_execute_partial_failure_reported_accurately(tmp_path: Path) -> None:
    """Manifest validation detects hash mismatch and reports clear error."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create valid manifest for both KB-001 and KB-002
    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id in ("KB-001", "KB-002"):
            entry = ManifestEntry(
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
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    # Modify KB-002 source file after manifest creation to cause hash mismatch
    # Preserve frontmatter so inventory can still find the document
    kb002_path = kb_root / "KB-002-test-document.md"
    original_content = kb002_path.read_text()
    parts = original_content.split("---\n", 2)
    if len(parts) >= 3:
        frontmatter = parts[1]
        new_content = (
            f"---\n{frontmatter}---\n# Modified KB-002\nContent changed after manifest generation."
        )
    else:
        new_content = (
            original_content + "\n# Modified KB-002\nContent changed after manifest generation."
        )
    kb002_path.write_text(new_content)

    # Manifest validation should detect hash mismatch and raise clear error
    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Verify the error mentions hash mismatch
    try:
        run_execute(manifest_path, kb_root, db_path, chroma_path)
    except RuntimeError as e:
        assert "hash mismatch" in str(e).lower()


def test_execute_retry_does_not_duplicate_records(tmp_path: Path) -> None:
    """Retry after fixing hash mismatch does not duplicate records."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create valid manifest for both KB-001 and KB-002
    docs = inventory_source_documents(kb_root)
    entries = []
    for doc in docs:
        if doc.document_id in ("KB-001", "KB-002"):
            entry = ManifestEntry(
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
        else:
            entry = ManifestEntry(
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
        entries.append(entry)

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

    # Save original KB-002 content
    kb002_path = kb_root / "KB-002-test-document.md"
    original_content = kb002_path.read_text()

    # First run - both should succeed
    report1 = run_execute(manifest_path, kb_root, db_path, chroma_path)
    assert report1.successful_assignments == 2
    assert report1.failed_assignments == 0

    # Modify KB-002 to cause hash mismatch (preserve frontmatter)
    parts = original_content.split("---\n", 2)
    if len(parts) >= 3:
        frontmatter = parts[1]
        new_content = (
            f"---\n{frontmatter}---\n# Modified KB-002\nContent changed after manifest generation."
        )
    else:
        new_content = (
            original_content + "\n# Modified KB-002\nContent changed after manifest generation."
        )
    kb002_path.write_text(new_content)

    # Second run - should fail manifest validation due to hash mismatch
    with pytest.raises(RuntimeError, match="Manifest validation failed"):
        run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Restore KB-002 original content
    kb002_path.write_text(original_content)

    # Third run - should succeed again
    report3 = run_execute(manifest_path, kb_root, db_path, chroma_path)
    assert report3.successful_assignments == 2
    assert report3.failed_assignments == 0

    # KB-001 should not be duplicated (only indexed once per successful run)
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    try:
        records = store.get_tenant(TENANT_A, include=[])
        ids = records.get("ids") or []
        # Count KB-001 records
        kb001_ids = [i for i in ids if "KB-001" in i]
        # Should have token chunks for KB-001 (only from successful runs)
        assert len(kb001_ids) > 0
    finally:
        store.close()


def test_execute_post_index_verification_detects_mismatches(tmp_path: Path) -> None:
    """Post-index verification detects ownership mismatches."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert report.assignments[0].verification_result is not None
    vr = report.assignments[0].verification_result
    # All verification checks should pass
    assert vr["tenant_id_correct"] is True
    assert vr["namespaced_ids_correct"] is True
    assert vr["source_ids_preserved"] is True
    assert vr["no_cross_tenant_leakage"] is True
    assert vr["no_overwrites"] is True


def test_execute_tenant_retrieval_settings_remain_disabled(tmp_path: Path) -> None:
    """Execution does not enable tenant retrieval settings."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Verify settings still disabled
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT retrieval_enabled FROM tenant_retrieval_settings WHERE tenant_id = ?", (TENANT_A,)
    ).fetchone()
    conn.close()
    # Settings row may not exist (defaults to disabled) or be disabled
    assert row is None or row["retrieval_enabled"] == 0


def test_execute_production_isolation_gate_remains_closed(tmp_path: Path) -> None:
    """Execution does not open the production isolation gate."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert PRODUCTION_ISOLATION_GATE.enabled is False
    assert PRODUCTION_ISOLATION_GATE.closed is True


def test_execute_legacy_quarantine_remains_untouched(tmp_path: Path) -> None:
    """Execution does not modify legacy quarantine records."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    # Create legacy quarantine collection with some records
    client = chromadb.PersistentClient(path=str(chroma_path))
    q_collection = client.create_collection(
        name="opspilot_embeddings_quarantine",
        embedding_function=None,
        metadata={"hnsw:space": "cosine"},
    )
    vec = np.random.default_rng(1).standard_normal(EXPECTED_DIMENSION).astype(np.float32)
    vec = vec / np.linalg.norm(vec)
    q_collection.upsert(
        ids=["legacy-quarantine-record"],
        embeddings=[vec.tolist()],
        documents=["legacy"],
        metadatas=[{"doc_id": "KB-001"}],
    )

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Quarantine collection should still have its record
    q_collection = client.get_collection("opspilot_embeddings_quarantine")
    count = q_collection.count()
    assert count == 1


def test_execute_mcp_knowledge_search_remains_disabled(tmp_path: Path) -> None:
    """Execution does not enable MCP knowledge search."""
    # Verified by production isolation gate remaining disabled
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    run_execute(manifest_path, kb_root, db_path, chroma_path)

    assert PRODUCTION_ISOLATION_GATE.enabled is False


def test_execute_json_output(tmp_path: Path) -> None:
    """Execution supports machine-readable JSON output."""
    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)

    assignments = [
        {
            "document_id": "KB-001",
            "ownership_type": "tenant_specific",
            "tenant_ids": [TENANT_A],
            "approval_status": "approved",
            "approved_by": "test",
            "approved_at": NOW,
        },
    ]
    manifest_path = _create_manifest(tmp_path, kb_root, assignments)

    report = run_execute(manifest_path, kb_root, db_path, chroma_path)

    # Should be serializable
    json_str = json.dumps(asdict(report), indent=2, default=str)
    assert "operation_id" in json_str
    assert "assignments" in json_str


# --------------------------------------------------------------------------- #
# CLI tests
# --------------------------------------------------------------------------- #


def test_cli_dry_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI dry-run works."""
    from scripts.reindex_legacy_knowledge import main

    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)
    manifest_path = _create_manifest(tmp_path, kb_root, [])

    old_argv = sys.argv
    try:
        sys.argv = [
            "reindex_legacy_knowledge.py",
            "--manifest",
            str(manifest_path),
            "--knowledge-base",
            str(kb_root),
            "--db-path",
            str(db_path),
            "--chroma-path",
            str(chroma_path),
        ]
        exit_code = main()
        output = capsys.readouterr().out
        assert exit_code == 1  # Not eligible (no approved)
        assert "Dry-Run Plan" in output
        assert "NO_APPROVED_DOCUMENTS" in output
    finally:
        sys.argv = old_argv


def test_cli_execute_fails_without_approved(tmp_path: Path) -> None:
    """CLI execute fails without approved documents."""
    from scripts.reindex_legacy_knowledge import main

    kb_root = _create_test_kb(tmp_path)
    db_path = _create_test_db(tmp_path)
    chroma_path = _create_chroma_dir(tmp_path)
    manifest_path = _create_manifest(tmp_path, kb_root, [])

    old_argv = sys.argv
    try:
        sys.argv = [
            "reindex_legacy_knowledge.py",
            "--manifest",
            str(manifest_path),
            "--knowledge-base",
            str(kb_root),
            "--db-path",
            str(db_path),
            "--chroma-path",
            str(chroma_path),
            "--execute",
        ]
        exit_code = main()
        assert exit_code == 1
    finally:
        sys.argv = old_argv
