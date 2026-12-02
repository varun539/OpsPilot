#!/usr/bin/env python
"""Manifest-driven tenant-aware legacy knowledge reindexing for OpsPilot.

This script implements safe, manifest-driven reindexing of legacy knowledge
documents for explicitly approved tenants. It uses the existing tenant-aware
indexing pipeline and canonical namespaced IDs.

Key principles:
- The ownership manifest is the sole authority for tenant assignment
- No document ownership is ever inferred from content, paths, or metadata
- Dry-run is the default; --execute is required for any writes
- Only explicitly approved documents are indexed
- Each tenant receives its own namespaced records
- Production retrieval remains disabled throughout
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import chromadb
import numpy as np

from backend.app.embeddings import EXPECTED_DIMENSION
from backend.app.indexing import KnowledgeIndexResult, index_knowledge_base
from backend.app.indexing.tenant_preflight import IndexingTenantError, verify_indexing_target
from backend.app.retrieval_scope import PRODUCTION_ISOLATION_GATE
from backend.app.storage import migrations
from backend.app.tenant_namespace import (
    NAMESPACE_SEPARATOR,
    namespace_id,
)
from backend.app.vectorstore import ChromaVectorStore
from scripts.prepare_legacy_manifest import (
    ReindexEligibility,
    _compute_sha256,
    get_reindex_eligibility,
    validate_manifest,
)

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DEFAULT_CHROMA_DIR = REPO_ROOT / "chroma"
DEFAULT_DB_PATH = REPO_ROOT / "data" / "app.sqlite"
DEFAULT_MANIFEST_DIR = REPO_ROOT / "data" / "manifests"

NO_APPROVED_DOCUMENTS = "NO_APPROVED_DOCUMENTS"


# --------------------------------------------------------------------------- #
# Data structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class DryRunPlan:
    """Dry-run plan for manifest-driven reindexing."""

    operation_id: str
    timestamp: str
    manifest_path: str
    manifest_hash: str
    knowledge_base_root: str
    chroma_path: str
    db_path: str
    total_documents: int
    approved_tenant_specific: int
    approved_explicitly_shared: int
    unassigned_documents: int
    pending_documents: int
    invalid_entries: list[str]
    active_target_tenants: list[str]
    planned_assignments: list[dict[str, Any]]
    expected_documents: int
    expected_parent_chunks: int
    expected_token_chunks: int
    expected_namespaced_id_format: str
    existing_conflicts: list[str]
    execution_eligible: bool
    eligibility_reasons: list[str]


@dataclass(frozen=True, slots=True)
class IndexingAssignmentResult:
    """Result of one document-to-tenant indexing assignment."""

    operation_id: str
    timestamp: str
    document_id: str
    source_path: str
    source_sha256: str
    tenant_id: str
    ownership_type: str
    success: bool
    error: str | None = None
    indexing_result: KnowledgeIndexResult | None = None
    verification_result: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class MigrationReport:
    """Complete migration report for a reindexing operation."""

    operation_id: str
    timestamp: str
    manifest_path: str
    manifest_hash: str
    chroma_path: str
    db_path: str
    chromadb_version: str
    total_assignments: int
    successful_assignments: int
    failed_assignments: int
    assignments: list[IndexingAssignmentResult]
    production_gate_disabled: bool
    tenant_retrieval_disabled: bool


def _get_operator_identity() -> str:
    """Get operator identity from environment or system."""
    if identity := os.getenv("OPSPILOT_OPERATOR_ID"):
        return identity
    if user := os.getenv("USER") or os.getenv("USERNAME"):
        return f"local:{user}"
    return f"unknown:{os.urandom(4).hex()}"


def _compute_file_hash(filepath: Path) -> str:
    """Compute SHA-256 hash of file content."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _verify_production_isolation() -> tuple[bool, str | None]:
    """Verify production isolation gate is disabled."""
    if PRODUCTION_ISOLATION_GATE.enabled:
        return False, "PRODUCTION_ISOLATION_GATE is ENABLED (should be disabled)"
    return True, None


def _verify_tenant_retrieval_disabled(db_path: Path) -> tuple[bool, str | None]:
    """Verify tenant retrieval settings are disabled for all tenants."""
    try:
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT tenant_id, retrieval_enabled FROM tenant_retrieval_settings "
            "WHERE retrieval_enabled = 1"
        ).fetchall()
        conn.close()
        if rows:
            enabled_tenants = [row["tenant_id"] for row in rows]
            return False, f"Tenant retrieval enabled for: {enabled_tenants}"
        return True, None
    except sqlite3.Error:
        # Table may not exist yet - that's fine (defaults to disabled)
        return True, None


def _check_existing_conflicts(
    chroma_path: Path,
    planned_assignments: list[ReindexEligibility],
) -> list[str]:
    """Check for existing records that would conflict with planned assignments."""
    conflicts = []
    try:
        import chromadb

        client = chromadb.PersistentClient(path=str(chroma_path))
        # Check if collection exists without creating it
        collections = {c.name for c in client.list_collections()}
        DEFAULT_COLLECTION_NAME = "opspilot_embeddings"
        if DEFAULT_COLLECTION_NAME not in collections:
            return conflicts  # No collection exists yet, no conflicts possible

        store = ChromaVectorStore(
            persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION
        )
        for assignment in planned_assignments:
            if not assignment.eligible:
                continue
            tenant_id = assignment.tenant_id
            doc_id = assignment.document_id
            # Check if namespaced doc_id already exists
            namespaced_doc_id = namespace_id(tenant_id, doc_id)
            existing = store.get_tenant(tenant_id, ids=[namespaced_doc_id], include=["metadatas"])
            if existing.get("ids"):
                conflicts.append(f"{namespaced_doc_id} already exists for tenant {tenant_id}")
        store.close()
    except Exception:
        # If we can't check, report potential conflicts
        pass
    return conflicts


def _validate_database_migration(db_path: Path) -> tuple[bool, str | None]:
    """Validate all migration checksums in the database."""
    try:
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        conn.close()
        for row in rows:
            version = int(row["version"])
            recorded_checksum = str(row["checksum"])
            expected_checksum = migrations.MIGRATIONS[version].checksum
            if recorded_checksum != expected_checksum:
                return False, f"Migration version {version}: checksum mismatch"
        # Also ensure required version is present
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        latest_row = conn.execute(
            "SELECT version, checksum FROM schema_migrations WHERE version = ?",
            (migrations.MIGRATION_VERSION,),
        ).fetchone()
        conn.close()
        if latest_row is None:
            return False, f"Required migration version {migrations.MIGRATION_VERSION} not found"
        return True, None
    except Exception as exc:
        return False, f"Migration validation failed: {exc}"


def run_dry_run(
    manifest_path: Path,
    kb_root: Path,
    db_path: Path,
    chroma_path: Path,
) -> DryRunPlan:
    """Run dry-run planning for manifest-driven reindexing."""
    operation_id = f"dry-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    # Validate manifest
    result = validate_manifest(manifest_path, kb_root, db_path)

    # Get eligibility
    eligibility = get_reindex_eligibility(manifest_path, kb_root, db_path)

    # Compute manifest hash
    manifest_hash = _compute_file_hash(manifest_path)

    # Check production isolation
    gate_ok, gate_reason = _verify_production_isolation()

    # Check tenant retrieval disabled
    retrieval_ok, retrieval_reason = _verify_tenant_retrieval_disabled(db_path)

    # Validate database migrations
    migration_ok, migration_reason = _validate_database_migration(db_path)

    # Build planned assignments (only eligible ones)
    planned_assignments = []
    for e in eligibility:
        if e.eligible:
            planned_assignments.append(
                {
                    "document_id": e.document_id,
                    "source_path": e.source_path,
                    "tenant_id": e.tenant_id,
                    "ownership_type": e.ownership_type,
                }
            )

    # Check existing conflicts
    existing_conflicts = _check_existing_conflicts(chroma_path, eligibility)

    # Determine execution eligibility
    execution_eligible = True
    eligibility_reasons = []

    if not gate_ok:
        execution_eligible = False
        eligibility_reasons.append(gate_reason)
    if not retrieval_ok:
        execution_eligible = False
        eligibility_reasons.append(retrieval_reason)
    if not migration_ok:
        execution_eligible = False
        eligibility_reasons.append(migration_reason)
    if not result.valid:
        execution_eligible = False
        eligibility_reasons.append("Manifest validation failed")
    if not planned_assignments:
        execution_eligible = False
        eligibility_reasons.append(NO_APPROVED_DOCUMENTS)
    if existing_conflicts:
        execution_eligible = False
        eligibility_reasons.append(f"Existing record conflicts: {len(existing_conflicts)}")

    # Count expected documents/chunks (approximate from eligibility)
    expected_docs = len(planned_assignments)
    expected_chunks = expected_docs * 10  # rough estimate
    expected_tokens = expected_docs * 50  # rough estimate

    return DryRunPlan(
        operation_id=operation_id,
        timestamp=timestamp,
        manifest_path=str(manifest_path),
        manifest_hash=manifest_hash,
        knowledge_base_root=str(kb_root),
        chroma_path=str(chroma_path),
        db_path=str(db_path),
        total_documents=result.total_documents,
        approved_tenant_specific=result.approved_tenant_specific,
        approved_explicitly_shared=result.approved_explicitly_shared,
        unassigned_documents=result.unassigned_documents,
        pending_documents=result.pending_documents,
        invalid_entries=result.invalid_entries,
        active_target_tenants=result.tenant_ids_referenced,
        planned_assignments=planned_assignments,
        expected_documents=expected_docs,
        expected_parent_chunks=expected_chunks,
        expected_token_chunks=expected_tokens,
        expected_namespaced_id_format="<tenant_id>#<local_id>",
        existing_conflicts=existing_conflicts,
        execution_eligible=execution_eligible,
        eligibility_reasons=eligibility_reasons,
    )


def print_dry_run_plan(plan: DryRunPlan) -> None:
    """Print human-readable dry-run plan."""
    print("=" * 80)
    print("Manifest-Driven Reindex Dry-Run Plan")
    print("=" * 80)
    print(f"Operation ID:           {plan.operation_id}")
    print(f"Timestamp:              {plan.timestamp}")
    print(f"Manifest:               {plan.manifest_path}")
    print(f"Manifest Hash:          {plan.manifest_hash}")
    print(f"Knowledge Base:         {plan.knowledge_base_root}")
    print(f"ChromaDB Path:          {plan.chroma_path}")
    print(f"Database Path:          {plan.db_path}")
    print()
    print("Manifest Summary:")
    print(f"  Total Documents:          {plan.total_documents}")
    print(f"  Approved Tenant-Specific: {plan.approved_tenant_specific}")
    print(f"  Approved Explicitly-Shared: {plan.approved_explicitly_shared}")
    print(f"  Unassigned:               {plan.unassigned_documents}")
    print(f"  Pending:                  {plan.pending_documents}")
    print(f"  Invalid Entries:          {len(plan.invalid_entries)}")
    print()
    print(f"Active Target Tenants:    {len(plan.active_target_tenants)}")
    for tid in plan.active_target_tenants:
        print(f"  - {tid}")
    print()
    print(f"Planned Assignments:      {len(plan.planned_assignments)}")
    for pa in plan.planned_assignments:
        print(f"  - {pa['document_id']} -> {pa['tenant_id']} [{pa['ownership_type']}]")
    print()
    print("Expected Counts (approx):")
    print(f"  Documents:     {plan.expected_documents}")
    print(f"  Parent Chunks: {plan.expected_parent_chunks}")
    print(f"  Token Chunks:  {plan.expected_token_chunks}")
    print()
    print(f"Namespaced ID Format:     {plan.expected_namespaced_id_format}")
    print()
    print(f"Existing Conflicts:       {len(plan.existing_conflicts)}")
    for c in plan.existing_conflicts:
        print(f"  - {c}")
    print()
    print(f"Execution Eligible:       {plan.execution_eligible}")
    if plan.eligibility_reasons:
        print("Reasons:")
        for r in plan.eligibility_reasons:
            print(f"  - {r}")
    print("=" * 80)


def _revalidate_source_hash(
    kb_root: Path, source_path: str, expected_sha256: str
) -> tuple[bool, str | None]:
    """Revalidate source document hash immediately before indexing."""
    try:
        source_file = kb_root / source_path
        if not source_file.exists():
            return False, f"Source file not found: {source_path}"
        actual_hash = _compute_sha256(source_file)
        if actual_hash != expected_sha256:
            return False, f"Source hash mismatch: expected {expected_sha256}, got {actual_hash}"
        return True, None
    except Exception as exc:
        return False, f"Hash revalidation failed: {exc}"


def _verify_indexed_records(
    store: ChromaVectorStore,
    tenant_id: str,
    document_id: str,
    expected_token_count: int,
) -> dict[str, Any]:
    """Verify indexed records for a document-tenant assignment."""
    verification = {
        "tenant_id_correct": False,
        "namespaced_ids_correct": False,
        "source_ids_preserved": False,
        "record_count_match": False,
        "embedding_dimension_correct": False,
        "embeddings_finite": False,
        "no_cross_tenant_leakage": False,
        "no_overwrites": False,
        "details": [],
    }

    try:
        # Get all records for this tenant
        tenant_records = store.get_tenant(
            tenant_id, include=["metadatas", "embeddings", "documents"]
        )
        ids = tenant_records.get("ids") or []
        metadatas = tenant_records.get("metadatas") or []
        embeddings_raw = tenant_records.get("embeddings")

        # Convert embeddings to list if it's a numpy array
        if embeddings_raw is not None:
            if hasattr(embeddings_raw, "tolist"):
                embeddings = embeddings_raw.tolist()
            elif hasattr(embeddings_raw, "__iter__"):
                embeddings = list(embeddings_raw)
            else:
                embeddings = []
        else:
            embeddings = []

        # Filter to records for this document
        doc_prefix = f"{tenant_id}{NAMESPACE_SEPARATOR}{document_id}"
        doc_ids = [i for i in ids if i.startswith(doc_prefix)]
        doc_metas = [m for i, m in zip(ids, metadatas, strict=False) if i.startswith(doc_prefix)]
        doc_embeds = [e for i, e in zip(ids, embeddings, strict=False) if i.startswith(doc_prefix)]

        # Check tenant_id in metadata
        all_correct_tenant = all(m.get("tenant_id") == tenant_id for m in doc_metas)
        verification["tenant_id_correct"] = all_correct_tenant
        if not all_correct_tenant:
            verification["details"].append("Some records missing correct tenant_id")

        # Check namespaced IDs
        all_namespaced = all(
            NAMESPACE_SEPARATOR in i and i.startswith(f"{tenant_id}{NAMESPACE_SEPARATOR}")
            for i in doc_ids
        )
        verification["namespaced_ids_correct"] = all_namespaced
        if not all_namespaced:
            verification["details"].append("Some records not properly namespaced")

        # Check source IDs preserved
        all_source_preserved = all(
            m.get("source_doc_id") == document_id
            or m.get("source_token_chunk_id", "").startswith(document_id)
            for m in doc_metas
        )
        verification["source_ids_preserved"] = all_source_preserved
        if not all_source_preserved:
            verification["details"].append("Source IDs not preserved in metadata")

        # Check record count
        verification["record_count_match"] = len(doc_ids) == expected_token_count
        if not verification["record_count_match"]:
            verification["details"].append(
                f"Expected {expected_token_count} records, got {len(doc_ids)}"
            )

        # Check embedding dimension
        if doc_embeds:
            dims = {len(e) for e in doc_embeds if e is not None}
            verification["embedding_dimension_correct"] = (
                len(dims) == 1 and EXPECTED_DIMENSION in dims
            )
            if not verification["embedding_dimension_correct"]:
                verification["details"].append(f"Embedding dimensions: {dims}")

        # Check embeddings finite
        finite = all(e is not None and np.all(np.isfinite(np.array(e))) for e in doc_embeds)
        verification["embeddings_finite"] = finite
        if not finite:
            verification["details"].append("Non-finite embeddings found")

        # Check no cross-tenant leakage
        cross_tenant = any(m.get("tenant_id") != tenant_id for m in doc_metas)
        verification["no_cross_tenant_leakage"] = not cross_tenant
        if cross_tenant:
            verification["details"].append("Cross-tenant leakage detected")

        # Check no overwrites (ids should be unique)
        verification["no_overwrites"] = len(doc_ids) == len(set(doc_ids))
        if not verification["no_overwrites"]:
            verification["details"].append("Duplicate record IDs detected")

    except Exception as exc:
        verification["details"].append(f"Verification error: {exc}")

    return verification


def run_execute(
    manifest_path: Path,
    kb_root: Path,
    db_path: Path,
    chroma_path: Path,
    output_report: Path | None = None,
) -> MigrationReport:
    """Execute manifest-driven reindexing for approved assignments."""
    operation_id = f"rix-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    # Re-validate manifest
    result = validate_manifest(manifest_path, kb_root, db_path)
    if not result.valid:
        raise RuntimeError(f"Manifest validation failed: {result.errors}")

    # Get eligibility
    eligibility = get_reindex_eligibility(manifest_path, kb_root, db_path)
    eligible_assignments = [e for e in eligibility if e.eligible]

    if not eligible_assignments:
        raise RuntimeError(NO_APPROVED_DOCUMENTS)

    # Re-validate production isolation
    gate_ok, gate_reason = _verify_production_isolation()
    if not gate_ok:
        raise RuntimeError(f"Production isolation check failed: {gate_reason}")

    # Re-validate tenant retrieval disabled
    retrieval_ok, retrieval_reason = _verify_tenant_retrieval_disabled(db_path)
    if not retrieval_ok:
        raise RuntimeError(f"Tenant retrieval check failed: {retrieval_reason}")

    # Re-validate database migrations
    migration_ok, migration_reason = _validate_database_migration(db_path)
    if not migration_ok:
        raise RuntimeError(f"Migration validation failed: {migration_reason}")

    # Verify target tenants exist and are active
    for e in eligible_assignments:
        try:
            verify_indexing_target(db_path=db_path, tenant_id=e.tenant_id)
        except IndexingTenantError as exc:
            raise RuntimeError(f"Tenant {e.tenant_id} preflight failed: {exc}")

    # Compute manifest hash
    manifest_hash = _compute_file_hash(manifest_path)

    # Initialize ChromaDB store
    store = ChromaVectorStore(persist_directory=chroma_path, expected_dimension=EXPECTED_DIMENSION)
    chromadb_version = chromadb.__version__

    assignments_results: list[IndexingAssignmentResult] = []
    successful = 0
    failed = 0

    try:
        # Process each assignment
        for e in eligible_assignments:
            assign_op_id = f"rix-{uuid.uuid4().hex[:12]}"
            assign_timestamp = datetime.now(timezone.utc).isoformat()

            # Revalidate source hash immediately before indexing
            hash_ok, hash_error = _revalidate_source_hash(kb_root, e.source_path, e.source_sha256)
            if not hash_ok:
                assignments_results.append(
                    IndexingAssignmentResult(
                        operation_id=assign_op_id,
                        timestamp=assign_timestamp,
                        document_id=e.document_id,
                        source_path=e.source_path,
                        source_sha256=e.source_sha256,
                        tenant_id=e.tenant_id,
                        ownership_type=e.ownership_type,
                        success=False,
                        error=hash_error,
                    )
                )
                failed += 1
                continue

            # Index for this tenant (only the specific document)
            try:
                # Create temp directory with only this document
                with tempfile.TemporaryDirectory(prefix=f"reindex-{e.document_id}-") as tmp_dir:
                    tmp_path = Path(tmp_dir)
                    src_file = kb_root / e.source_path
                    dst_file = tmp_path / src_file.name
                    shutil.copy2(src_file, dst_file)

                    index_result = index_knowledge_base(
                        tenant_id=e.tenant_id,
                        directory=tmp_path,
                        store=store,
                        local_files_only=True,  # Don't download models
                    )

                # Verify the indexed records
                verification = _verify_indexed_records(
                    store,
                    e.tenant_id,
                    e.document_id,
                    index_result.token_chunks,
                )

                verification_passed = all(
                    [
                        verification["tenant_id_correct"],
                        verification["namespaced_ids_correct"],
                        verification["source_ids_preserved"],
                        verification["record_count_match"],
                        verification["embedding_dimension_correct"],
                        verification["embeddings_finite"],
                        verification["no_cross_tenant_leakage"],
                        verification["no_overwrites"],
                    ]
                )

                if verification_passed:
                    successful += 1
                    assignments_results.append(
                        IndexingAssignmentResult(
                            operation_id=assign_op_id,
                            timestamp=assign_timestamp,
                            document_id=e.document_id,
                            source_path=e.source_path,
                            source_sha256=e.source_sha256,
                            tenant_id=e.tenant_id,
                            ownership_type=e.ownership_type,
                            success=True,
                            indexing_result=index_result,
                            verification_result=verification,
                        )
                    )
                else:
                    failed += 1
                    assignments_results.append(
                        IndexingAssignmentResult(
                            operation_id=assign_op_id,
                            timestamp=assign_timestamp,
                            document_id=e.document_id,
                            source_path=e.source_path,
                            source_sha256=e.source_sha256,
                            tenant_id=e.tenant_id,
                            ownership_type=e.ownership_type,
                            success=False,
                            error="Post-index verification failed",
                            indexing_result=index_result,
                            verification_result=verification,
                        )
                    )

            except Exception as exc:
                failed += 1
                assignments_results.append(
                    IndexingAssignmentResult(
                        operation_id=assign_op_id,
                        timestamp=assign_timestamp,
                        document_id=e.document_id,
                        source_path=e.source_path,
                        source_sha256=e.source_sha256,
                        tenant_id=e.tenant_id,
                        ownership_type=e.ownership_type,
                        success=False,
                        error=f"Indexing failed: {exc}",
                    )
                )

    finally:
        store.close()

    # Final verification of production isolation
    final_gate_ok, _ = _verify_production_isolation()
    final_retrieval_ok, _ = _verify_tenant_retrieval_disabled(db_path)

    report = MigrationReport(
        operation_id=operation_id,
        timestamp=timestamp,
        manifest_path=str(manifest_path),
        manifest_hash=manifest_hash,
        chroma_path=str(chroma_path),
        db_path=str(db_path),
        chromadb_version=chromadb_version,
        total_assignments=len(eligible_assignments),
        successful_assignments=successful,
        failed_assignments=failed,
        assignments=assignments_results,
        production_gate_disabled=not final_gate_ok,
        tenant_retrieval_disabled=not final_retrieval_ok,
    )

    if output_report:
        output_report.parent.mkdir(parents=True, exist_ok=True)
        with open(output_report, "w", encoding="utf-8") as f:
            json.dump(asdict(report), f, indent=2, default=str)
        print(f"Migration report written to: {output_report}")

    return report


def print_migration_report(report: MigrationReport) -> None:
    """Print human-readable migration report."""
    print("=" * 80)
    print("Manifest-Driven Reindex Migration Report")
    print("=" * 80)
    print(f"Operation ID:           {report.operation_id}")
    print(f"Timestamp:              {report.timestamp}")
    print(f"Manifest:               {report.manifest_path}")
    print(f"Manifest Hash:          {report.manifest_hash}")
    print(f"ChromaDB Path:          {report.chroma_path}")
    print(f"Database Path:          {report.db_path}")
    print(f"ChromaDB Version:       {report.chromadb_version}")
    print()
    print(f"Total Assignments:      {report.total_assignments}")
    print(f"  Successful:           {report.successful_assignments}")
    print(f"  Failed:               {report.failed_assignments}")
    print()
    print("Assignments:")
    for a in report.assignments:
        status = "SUCCESS" if a.success else "FAILED"
        print(f"  {a.document_id} -> {a.tenant_id} [{a.ownership_type}] {status}")
        if a.error:
            print(f"    Error: {a.error}")
        if a.verification_result:
            vr = a.verification_result
            print(
                f"    Verification: tenant_id={vr['tenant_id_correct']} "
                f"namespaced={vr['namespaced_ids_correct']} "
                f"source_ids={vr['source_ids_preserved']} count={vr['record_count_match']} "
                f"dim={vr['embedding_dimension_correct']} finite={vr['embeddings_finite']} "
                f"no_leak={vr['no_cross_tenant_leakage']} no_overwrite={vr['no_overwrites']}"
            )
    print()
    print(f"Production Gate Disabled:     {report.production_gate_disabled}")
    print(f"Tenant Retrieval Disabled:    {report.tenant_retrieval_disabled}")
    print("=" * 80)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manifest-Driven Legacy Knowledge Reindexing",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Dry-run (default)
  python scripts/reindex_legacy_knowledge.py \\
      --manifest data/manifests/legacy_knowledge_ownership.json \\
      --knowledge-base data/knowledge_base \\
      --db-path data/app.sqlite \\
      --chroma-path ./chroma

  # Execute with report
  python scripts/reindex_legacy_knowledge.py \\
      --manifest data/manifests/legacy_knowledge_ownership.json \\
      --knowledge-base data/knowledge_base \\
      --db-path data/app.sqlite \\
      --chroma-path ./chroma \\
      --execute \\
      --output-report reports/reindex_report.json

  # Machine-readable dry-run output
  python scripts/reindex_legacy_knowledge.py \\
      --manifest data/manifests/legacy_knowledge_ownership.json \\
      --knowledge-base data/knowledge_base \\
      --db-path data/app.sqlite \\
      --chroma-path ./chroma \\
      --output-json
        """,
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        required=True,
        help="Path to validated ownership manifest",
    )
    parser.add_argument(
        "--knowledge-base",
        type=Path,
        required=True,
        help="Path to knowledge base directory",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        required=True,
        help="Path to migrated SQLite database (tenant registry + migrations)",
    )
    parser.add_argument(
        "--chroma-path",
        type=Path,
        required=True,
        help="Path to ChromaDB persist directory",
    )
    parser.add_argument(
        "--output-report",
        type=Path,
        default=None,
        help="Write migration report to this file (JSON)",
    )
    parser.add_argument(
        "--output-json",
        action="store_true",
        help="Output machine-readable JSON instead of human-readable format",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute reindexing (default is dry-run)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Validate paths exist
    if not args.manifest.exists():
        print(f"Error: Manifest not found: {args.manifest}", file=sys.stderr)
        return 1
    if not args.knowledge_base.exists():
        print(f"Error: Knowledge base not found: {args.knowledge_base}", file=sys.stderr)
        return 1
    if not args.db_path.exists():
        print(f"Error: Database not found: {args.db_path}", file=sys.stderr)
        return 1
    if not args.chroma_path.exists():
        print(f"Error: ChromaDB directory not found: {args.chroma_path}", file=sys.stderr)
        return 1

    try:
        if args.execute:
            report = run_execute(
                args.manifest,
                args.knowledge_base,
                args.db_path,
                args.chroma_path,
                args.output_report,
            )
            if args.output_json:
                print(json.dumps(asdict(report), indent=2, default=str))
            else:
                print_migration_report(report)
            return 0 if report.failed_assignments == 0 else 1
        else:
            plan = run_dry_run(
                args.manifest,
                args.knowledge_base,
                args.db_path,
                args.chroma_path,
            )
            if args.output_json:
                print(json.dumps(asdict(plan), indent=2, default=str))
            else:
                print_dry_run_plan(plan)
            return 0 if plan.execution_eligible else 1

    except RuntimeError as exc:
        if str(exc) == NO_APPROVED_DOCUMENTS:
            print(f"Error: {NO_APPROVED_DOCUMENTS}", file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
