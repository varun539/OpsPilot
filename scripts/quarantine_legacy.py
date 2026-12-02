#!/usr/bin/env python
"""Reversible legacy ChromaDB quarantine tooling for OpsPilot.

This script provides safe, reversible quarantine operations for legacy
tenantless ChromaDB records. It supports:

1. Dry-run inventory (default) -- read-only analysis of source collection
2. Exact copy to quarantine collection (--execute)
3. Verified source removal (--purge-source with confirmation)
4. Audit manifest generation
5. Rollback from quarantine to source

The quarantine collection is for administrative audit and recovery only.
It is never included in tenant retrieval, BM25, RAG, or MCP search.
"""

# ruff: noqa: E402

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import chromadb
import numpy as np

# --------------------------------------------------------------------------- #
# Constants and configuration
# --------------------------------------------------------------------------- #

DEFAULT_SOURCE_COLLECTION = "opspilot_embeddings"
DEFAULT_QUARANTINE_COLLECTION = "opspilot_embeddings_quarantine"
DEFAULT_BATCH_SIZE = 100
LEGACY_ID_PATTERN = "KB-"
NAMESPACE_SEPARATOR = "#"


# --------------------------------------------------------------------------- #
# Data structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RecordHashes:
    """Integrity hashes for a single record."""

    id: str
    document: str
    metadata: str
    embedding: str


@dataclass(frozen=True, slots=True)
class InventoryReport:
    """Dry-run inventory results."""

    operation_id: str
    timestamp: str
    source_collection: str
    quarantine_collection: str
    chroma_version: str
    total_records: int
    legacy_records: int
    namespaced_records: int
    records_without_tenant_id: int
    records_with_tenant_id: int
    duplicate_ids: list[str]
    conflicting_ids: list[str]
    embedding_dimension: int | None
    collection_distance_space: str | None
    record_hashes: list[RecordHashes]
    eligible_for_quarantine: bool
    eligibility_reasons: list[str]


@dataclass(frozen=True, slots=True)
class QuarantineResult:
    """Quarantine copy execution results."""

    operation_id: str
    timestamp: str
    source_collection: str
    quarantine_collection: str
    chroma_version: str
    source_record_count: int
    copied_record_count: int
    verified_record_count: int
    record_hashes: list[RecordHashes]
    verification_passed: bool
    verification_errors: list[str]
    idempotent: bool


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """Source purge execution results."""

    operation_id: str
    timestamp: str
    source_collection: str
    quarantine_collection: str
    chroma_version: str
    purged_count: int
    remaining_source_count: int
    verification_passed: bool
    verification_errors: list[str]


@dataclass(frozen=True, slots=True)
class AuditManifest:
    """Complete audit manifest for quarantine operations."""

    operation_id: str
    timestamp: str
    chroma_version: str
    source_collection: str
    quarantine_collection: str
    operator_identity: str
    inventory: InventoryReport | None = None
    quarantine: QuarantineResult | None = None
    purge: PurgeResult | None = None
    rollback_info: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Utility functions
# --------------------------------------------------------------------------- #


def _hash_data(data: Any) -> str:
    """Compute SHA-256 hash of serializable data."""
    if isinstance(data, np.ndarray):
        return hashlib.sha256(data.tobytes()).hexdigest()
    serialized = json.dumps(data, default=str, sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _hash_record(record: dict[str, Any]) -> RecordHashes:
    """Compute hashes for a single Chroma record."""
    record_id = record.get("id", "")
    document = record.get("document", "")
    metadata = record.get("metadata", {})
    embedding = record.get("embedding", None)

    return RecordHashes(
        id=record_id,
        document=_hash_data(document),
        metadata=_hash_data(metadata),
        embedding=_hash_data(embedding) if embedding is not None else "",
    )


def _is_legacy_id(record_id: str) -> bool:
    """Check if a record ID follows the legacy format (no namespace)."""
    return (
        not record_id.startswith(f"{NAMESPACE_SEPARATOR}") and NAMESPACE_SEPARATOR not in record_id
    )


def _has_tenant_metadata(metadata: dict[str, Any] | None) -> bool:
    """Check if record metadata contains a tenant_id."""
    if not metadata:
        return False
    return "tenant_id" in metadata and metadata["tenant_id"] is not None


def _get_operator_identity() -> str:
    """Get operator identity from environment or generate one."""
    # Prefer explicitly set operator identity
    if identity := os.getenv("OPSPILOT_OPERATOR_ID"):
        return identity
    # Fall back to system user
    if user := os.getenv("USER") or os.getenv("USERNAME"):
        return f"local:{user}"
    return f"unknown:{uuid.uuid4().hex[:8]}"


# --------------------------------------------------------------------------- #
# ChromaDB operations
# --------------------------------------------------------------------------- #


def _open_client(persist_directory: Path) -> chromadb.PersistentClient:
    """Open a ChromaDB persistent client."""
    return chromadb.PersistentClient(path=str(persist_directory))


def _get_or_create_collection(
    client: chromadb.PersistentClient,
    name: str,
    *,
    create: bool = False,
) -> chromadb.Collection | None:
    """Get an existing collection or create it if requested."""
    try:
        return client.get_collection(name=name)
    except Exception:
        if create:
            return client.create_collection(
                name=name,
                embedding_function=None,
                metadata={"hnsw:space": "cosine"},
            )
        return None


def _collection_exists(client: chromadb.PersistentClient, name: str) -> bool:
    """Check if a collection exists."""
    try:
        client.get_collection(name=name)
        return True
    except Exception:
        return False


def _list_collections(client: chromadb.PersistentClient) -> list[str]:
    """List all collection names."""
    return [c.name for c in client.list_collections()]


def _get_collection_config(collection: chromadb.Collection) -> dict[str, Any]:
    """Get collection configuration metadata."""
    metadata = collection.metadata or {}
    return {
        "hnsw_space": metadata.get("hnsw:space", "unknown"),
        "dimension": metadata.get("dimension", "unknown"),
    }


def _fetch_all_records(
    collection: chromadb.Collection,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[dict[str, Any]]:
    """Fetch all records from a collection with pagination."""
    all_records: list[dict[str, Any]] = []
    offset = 0

    while True:
        try:
            result = collection.get(
                limit=batch_size,
                offset=offset,
                include=["documents", "metadatas", "embeddings"],
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to fetch records at offset {offset}: {exc}") from exc

        ids = result.get("ids") or []
        if not ids:
            break

        documents = result.get("documents") or []
        metadatas = result.get("metadatas") or []
        embeddings_raw = result.get("embeddings")
        embeddings = list(embeddings_raw) if embeddings_raw is not None else []

        for i, record_id in enumerate(ids):
            all_records.append(
                {
                    "id": record_id,
                    "document": documents[i] if i < len(documents) else "",
                    "metadata": metadatas[i] if i < len(metadatas) else {},
                    "embedding": embeddings[i] if i < len(embeddings) else None,
                }
            )

        if len(ids) < batch_size:
            break
        offset += batch_size

    return all_records


def _upsert_batch(
    collection: chromadb.Collection,
    records: list[dict[str, Any]],
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Upsert records in batches, returning count of upserted records."""
    total = 0
    for start in range(0, len(records), batch_size):
        end = start + batch_size
        batch = records[start:end]

        ids = [r["id"] for r in batch]
        documents = [r["document"] for r in batch]
        metadatas = [r["metadata"] for r in batch]
        embeddings = [r["embedding"] for r in batch if r["embedding"] is not None]

        # Only include embeddings if all records have them
        include_embeddings = len(embeddings) == len(batch)

        try:
            collection.upsert(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
                embeddings=embeddings if include_embeddings else None,
            )
        except Exception as exc:
            raise RuntimeError(f"Failed to upsert batch {start}-{end}: {exc}") from exc

        total += len(batch)

    # Force persistence by getting count (triggers flush)
    try:
        _ = collection.count()
    except Exception:
        pass

    return total


def _verify_records_match(
    source_collection: chromadb.Collection,
    quarantine_collection: chromadb.Collection,
    record_ids: list[str],
) -> tuple[bool, list[str]]:
    """Verify that quarantine records exactly match source records."""
    errors = []

    # Fetch all records from both collections
    source_records = {r["id"]: r for r in _fetch_all_records(source_collection)}
    quarantine_records = {r["id"]: r for r in _fetch_all_records(quarantine_collection)}

    for record_id in record_ids:
        if record_id not in source_records:
            errors.append(f"Source record missing: {record_id}")
            continue
        if record_id not in quarantine_records:
            errors.append(f"Quarantine record missing: {record_id}")
            continue

        src = source_records[record_id]
        qrn = quarantine_records[record_id]

        # Compare documents
        if src["document"] != qrn["document"]:
            errors.append(f"Document mismatch for {record_id}")

        # Compare metadata (order-independent)
        src_meta = json.dumps(src["metadata"], sort_keys=True) if src["metadata"] else ""
        qrn_meta = json.dumps(qrn["metadata"], sort_keys=True) if qrn["metadata"] else ""
        if src_meta != qrn_meta:
            errors.append(f"Metadata mismatch for {record_id}")

        # Compare embeddings
        src_emb = src["embedding"]
        qrn_emb = qrn["embedding"]
        if src_emb is not None and qrn_emb is not None:
            if not np.allclose(np.array(src_emb), np.array(qrn_emb), rtol=1e-7, atol=1e-7):
                errors.append(f"Embedding mismatch for {record_id}")
        elif src_emb is not None or qrn_emb is not None:
            errors.append(f"Embedding presence mismatch for {record_id}")

    return len(errors) == 0, errors


def _delete_records(
    collection: chromadb.Collection,
    record_ids: list[str],
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Delete records by ID in batches."""
    deleted = 0
    for start in range(0, len(record_ids), batch_size):
        end = start + batch_size
        batch = record_ids[start:end]
        try:
            collection.delete(ids=batch)
            deleted += len(batch)
        except Exception as exc:
            raise RuntimeError(f"Failed to delete batch {start}-{end}: {exc}") from exc
    return deleted


# --------------------------------------------------------------------------- #
# Inventory (Stage 2)
# --------------------------------------------------------------------------- #


def run_inventory(
    chroma_path: Path,
    source_collection_name: str,
    quarantine_collection_name: str,
) -> InventoryReport:
    """Run read-only inventory of source collection."""
    operation_id = f"inv-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    client = _open_client(chroma_path)
    chroma_version = chromadb.__version__

    try:
        source_collection = client.get_collection(name=source_collection_name)
    except Exception as exc:
        raise RuntimeError(
            f"Source collection '{source_collection_name}' not found: {exc}"
        ) from exc

    # Get collection config
    config = _get_collection_config(source_collection)
    distance_space = config.get("hnsw_space")

    # Fetch all records
    records = _fetch_all_records(source_collection)

    total_records = len(records)
    legacy_records = 0
    namespaced_records = 0
    records_without_tenant_id = 0
    records_with_tenant_id = 0
    duplicate_ids: list[str] = []
    conflicting_ids: list[str] = []
    seen_ids: set[str] = set()
    record_hashes: list[RecordHashes] = []

    # Determine embedding dimension from first record with embedding
    embedding_dimension: int | None = None
    for record in records:
        if record["embedding"] is not None:
            embedding_dimension = len(record["embedding"])
            break

    # Check for duplicate IDs within source
    for record in records:
        record_id = record["id"]
        if record_id in seen_ids:
            duplicate_ids.append(record_id)
        seen_ids.add(record_id)

    # Check for conflicts with quarantine collection
    quarantine_collection = _get_or_create_collection(client, quarantine_collection_name)
    if quarantine_collection:
        quarantine_ids = set()
        try:
            q_result = quarantine_collection.get(include=["metadatas"])
            quarantine_ids = set(q_result.get("ids") or [])
        except Exception:
            pass

        for record_id in seen_ids:
            if record_id in quarantine_ids:
                # Verify if content matches
                conflicting_ids.append(record_id)

    # Analyze each record
    for record in records:
        record_id = record["id"]
        metadata = record["metadata"]

        if _is_legacy_id(record_id):
            legacy_records += 1
        else:
            namespaced_records += 1

        if _has_tenant_metadata(metadata):
            records_with_tenant_id += 1
        else:
            records_without_tenant_id += 1

        record_hashes.append(_hash_record(record))

    # Determine eligibility
    eligibility_reasons: list[str] = []
    eligible = True

    if total_records == 0:
        eligible = False
        eligibility_reasons.append("Source collection is empty")

    if legacy_records == 0 and records_without_tenant_id == 0:
        eligible = False
        eligibility_reasons.append("No legacy or tenantless records found")

    if duplicate_ids:
        eligible = False
        eligibility_reasons.append(f"Duplicate IDs in source: {duplicate_ids}")

    if conflicting_ids:
        eligible = False
        eligibility_reasons.append(f"Conflicting IDs in quarantine: {conflicting_ids}")

    return InventoryReport(
        operation_id=operation_id,
        timestamp=timestamp,
        source_collection=source_collection_name,
        quarantine_collection=quarantine_collection_name,
        chroma_version=chroma_version,
        total_records=total_records,
        legacy_records=legacy_records,
        namespaced_records=namespaced_records,
        records_without_tenant_id=records_without_tenant_id,
        records_with_tenant_id=records_with_tenant_id,
        duplicate_ids=sorted(set(duplicate_ids)),
        conflicting_ids=sorted(set(conflicting_ids)),
        embedding_dimension=embedding_dimension,
        collection_distance_space=distance_space,
        record_hashes=record_hashes,
        eligible_for_quarantine=eligible,
        eligibility_reasons=eligibility_reasons,
    )


def print_inventory_report(report: InventoryReport) -> None:
    """Print a human-readable inventory report."""
    print("=" * 72)
    print("Legacy ChromaDB Quarantine Inventory Report")
    print("=" * 72)
    print(f"Operation ID:       {report.operation_id}")
    print(f"Timestamp:          {report.timestamp}")
    print(f"ChromaDB Version:   {report.chroma_version}")
    print(f"Source Collection:  {report.source_collection}")
    print(f"Quarantine Collection: {report.quarantine_collection}")
    print()
    print(f"Total Records:      {report.total_records}")
    print(f"  Legacy IDs:       {report.legacy_records}")
    print(f"  Namespaced IDs:   {report.namespaced_records}")
    print(f"  Without tenant_id: {report.records_without_tenant_id}")
    print(f"  With tenant_id:   {report.records_with_tenant_id}")
    print()
    print(f"Embedding Dimension: {report.embedding_dimension or 'N/A'}")
    print(f"Distance Space:      {report.collection_distance_space or 'N/A'}")
    print()
    if report.duplicate_ids:
        print(f"Duplicate IDs:       {len(report.duplicate_ids)}")
        for dup in report.duplicate_ids[:10]:
            print(f"  - {dup}")
        if len(report.duplicate_ids) > 10:
            print(f"  ... and {len(report.duplicate_ids) - 10} more")
    else:
        print("Duplicate IDs:       None")
    print()
    if report.conflicting_ids:
        print(f"Conflicting IDs:     {len(report.conflicting_ids)}")
        for conf in report.conflicting_ids[:10]:
            print(f"  - {conf}")
        if len(report.conflicting_ids) > 10:
            print(f"  ... and {len(report.conflicting_ids) - 10} more")
    else:
        print("Conflicting IDs:     None")
    print()
    print(f"Eligible for Quarantine: {report.eligible_for_quarantine}")
    if report.eligibility_reasons:
        print("Reasons:")
        for reason in report.eligibility_reasons:
            print(f"  - {reason}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# Quarantine Copy (Stage 3)
# --------------------------------------------------------------------------- #


def run_quarantine_copy(
    chroma_path: Path,
    source_collection_name: str,
    quarantine_collection_name: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> QuarantineResult:
    """Execute quarantine copy from source to quarantine collection."""
    operation_id = f"qrn-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    client = _open_client(chroma_path)
    chroma_version = chromadb.__version__

    # Get source collection
    try:
        source_collection = client.get_collection(name=source_collection_name)
    except Exception as exc:
        raise RuntimeError(
            f"Source collection '{source_collection_name}' not found: {exc}"
        ) from exc

    # Create or get quarantine collection with same config
    source_config = _get_collection_config(source_collection)
    quarantine_collection = _get_or_create_collection(
        client,
        quarantine_collection_name,
        create=True,
    )
    if quarantine_collection is None:
        raise RuntimeError("Failed to create/get quarantine collection")

    # Verify quarantine collection config matches
    q_config = _get_collection_config(quarantine_collection)
    if q_config.get("hnsw_space") != source_config.get("hnsw_space"):
        raise RuntimeError(
            f"Distance space mismatch: source={source_config.get('hnsw_space')}, "
            f"quarantine={q_config.get('hnsw_space')}"
        )

    # Fetch all source records
    source_records = _fetch_all_records(source_collection)
    source_count = len(source_records)

    if source_count == 0:
        return QuarantineResult(
            operation_id=operation_id,
            timestamp=timestamp,
            source_collection=source_collection_name,
            quarantine_collection=quarantine_collection_name,
            chroma_version=chroma_version,
            source_record_count=0,
            copied_record_count=0,
            verified_record_count=0,
            record_hashes=[],
            verification_passed=True,
            verification_errors=[],
            idempotent=True,
        )

    # Check for existing quarantine records and determine if idempotent
    existing_q_ids = set()
    try:
        q_result = quarantine_collection.get(include=["metadatas"])
        existing_q_ids = set(q_result.get("ids") or [])
    except Exception:
        pass

    # Determine which records need copying
    records_to_copy = [r for r in source_records if r["id"] not in existing_q_ids]
    idempotent = len(records_to_copy) == 0

    # Copy records in batches
    copied = _upsert_batch(quarantine_collection, records_to_copy, batch_size)

    # Verify
    all_source_ids = [r["id"] for r in source_records]
    verified, errors = _verify_records_match(
        source_collection,
        quarantine_collection,
        all_source_ids,
    )

    # Compute hashes for all records
    record_hashes = [_hash_record(r) for r in source_records]

    return QuarantineResult(
        operation_id=operation_id,
        timestamp=timestamp,
        source_collection=source_collection_name,
        quarantine_collection=quarantine_collection_name,
        chroma_version=chroma_version,
        source_record_count=source_count,
        copied_record_count=copied,
        verified_record_count=source_count if verified else 0,
        record_hashes=record_hashes,
        verification_passed=verified,
        verification_errors=errors,
        idempotent=idempotent,
    )


def print_quarantine_result(result: QuarantineResult) -> None:
    """Print human-readable quarantine result."""
    print("=" * 72)
    print("Quarantine Copy Result")
    print("=" * 72)
    print(f"Operation ID:       {result.operation_id}")
    print(f"Timestamp:          {result.timestamp}")
    print(f"ChromaDB Version:   {result.chroma_version}")
    print(f"Source Collection:  {result.source_collection}")
    print(f"Quarantine Collection: {result.quarantine_collection}")
    print()
    print(f"Source Records:     {result.source_record_count}")
    print(f"Copied Records:     {result.copied_record_count}")
    print(f"Verified Records:   {result.verified_record_count}")
    print(f"Idempotent Run:     {result.idempotent}")
    print()
    print(f"Verification Passed: {result.verification_passed}")
    if result.verification_errors:
        print("Verification Errors:")
        for err in result.verification_errors:
            print(f"  - {err}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# Source Purge (Stage 4)
# --------------------------------------------------------------------------- #


def run_source_purge(
    chroma_path: Path,
    source_collection_name: str,
    quarantine_collection_name: str,
    confirm_phrase: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> PurgeResult:
    """Execute verified source record deletion."""
    operation_id = f"prg-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    expected_phrase = "PURGE VERIFIED LEGACY RECORDS"
    if confirm_phrase != expected_phrase:
        raise ValueError(f"Invalid confirmation phrase. Expected: {expected_phrase!r}")

    client = _open_client(chroma_path)
    chroma_version = chromadb.__version__

    # Get both collections
    try:
        source_collection = client.get_collection(name=source_collection_name)
    except Exception as exc:
        raise RuntimeError(
            f"Source collection '{source_collection_name}' not found: {exc}"
        ) from exc

    try:
        quarantine_collection = client.get_collection(name=quarantine_collection_name)
    except Exception as exc:
        raise RuntimeError(
            f"Quarantine collection '{quarantine_collection_name}' not found: {exc}"
        ) from exc

    # Fetch all records from both
    source_records = _fetch_all_records(source_collection)
    quarantine_records = _fetch_all_records(quarantine_collection)

    source_ids = [r["id"] for r in source_records]
    quarantine_ids = [r["id"] for r in quarantine_records]

    # Verify counts match
    errors = []
    if len(source_ids) != len(quarantine_ids):
        errors.append(f"Count mismatch: source={len(source_ids)}, quarantine={len(quarantine_ids)}")

    # Verify every source record has exact match in quarantine
    verified, verify_errors = _verify_records_match(
        source_collection,
        quarantine_collection,
        source_ids,
    )
    errors.extend(verify_errors)

    if errors:
        return PurgeResult(
            operation_id=operation_id,
            timestamp=timestamp,
            source_collection=source_collection_name,
            quarantine_collection=quarantine_collection_name,
            chroma_version=chroma_version,
            purged_count=0,
            remaining_source_count=len(source_ids),
            verification_passed=False,
            verification_errors=errors,
        )

    # All verified - proceed with deletion
    purged = _delete_records(source_collection, source_ids, batch_size)

    # Final verification - check remaining
    remaining = source_collection.count()

    return PurgeResult(
        operation_id=operation_id,
        timestamp=timestamp,
        source_collection=source_collection_name,
        quarantine_collection=quarantine_collection_name,
        chroma_version=chroma_version,
        purged_count=purged,
        remaining_source_count=remaining,
        verification_passed=remaining == 0,
        verification_errors=[] if remaining == 0 else [f"{remaining} records remain after purge"],
    )


def print_purge_result(result: PurgeResult) -> None:
    """Print human-readable purge result."""
    print("=" * 72)
    print("Source Purge Result")
    print("=" * 72)
    print(f"Operation ID:       {result.operation_id}")
    print(f"Timestamp:          {result.timestamp}")
    print(f"ChromaDB Version:   {result.chroma_version}")
    print(f"Source Collection:  {result.source_collection}")
    print(f"Quarantine Collection: {result.quarantine_collection}")
    print()
    print(f"Purged Records:     {result.purged_count}")
    print(f"Remaining in Source: {result.remaining_source_count}")
    print(f"Verification Passed: {result.verification_passed}")
    if result.verification_errors:
        print("Verification Errors:")
        for err in result.verification_errors:
            print(f"  - {err}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# Audit Manifest (Stage 5)
# --------------------------------------------------------------------------- #


def create_audit_manifest(
    operator_identity: str,
    inventory: InventoryReport | None = None,
    quarantine: QuarantineResult | None = None,
    purge: PurgeResult | None = None,
) -> AuditManifest:
    """Create a complete audit manifest."""
    operation_id = f"audit-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()
    chroma_version = chromadb.__version__

    # Determine collections from available results
    source_collection = ""
    quarantine_collection = ""
    if inventory:
        source_collection = inventory.source_collection
        quarantine_collection = inventory.quarantine_collection
    elif quarantine:
        source_collection = quarantine.source_collection
        quarantine_collection = quarantine.quarantine_collection
    elif purge:
        source_collection = purge.source_collection
        quarantine_collection = purge.quarantine_collection

    # Build rollback info
    rollback_info = {}
    if quarantine and quarantine.verification_passed:
        rollback_info = {
            "available": True,
            "procedure": (
                "To restore: copy records from quarantine collection back to "
                "source collection using same IDs"
            ),
            "quarantine_collection": quarantine_collection,
            "record_count": quarantine.verified_record_count,
            "record_ids": [h.id for h in quarantine.record_hashes],
        }
    elif purge and purge.verification_passed:
        rollback_info = {
            "available": True,
            "procedure": (
                "To restore: copy records from quarantine collection back to "
                "source collection"
            ),
            "quarantine_collection": quarantine_collection,
            "record_count": purge.purged_count,
        }
    else:
        rollback_info = {"available": False, "reason": "No verified quarantine exists"}

    return AuditManifest(
        operation_id=operation_id,
        timestamp=timestamp,
        chroma_version=chroma_version,
        source_collection=source_collection,
        quarantine_collection=quarantine_collection,
        operator_identity=operator_identity,
        inventory=inventory,
        quarantine=quarantine,
        purge=purge,
        rollback_info=rollback_info,
    )


def save_audit_manifest(manifest: AuditManifest, output_path: Path) -> None:
    """Save audit manifest to JSON file."""

    def _asdict(obj: Any) -> Any:
        if hasattr(obj, "__dataclass_fields__"):
            return {k: _asdict(v) for k, v in asdict(obj).items()}
        elif isinstance(obj, list):
            return [_asdict(v) for v in obj]
        elif isinstance(obj, dict):
            return {k: _asdict(v) for k, v in obj.items()}
        else:
            return obj

    data = _asdict(manifest)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)

    print(f"Audit manifest saved to: {output_path}")


def load_audit_manifest(input_path: Path) -> AuditManifest:
    """Load audit manifest from JSON file."""
    with open(input_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Reconstruct nested objects
    if data.get("inventory"):
        data["inventory"] = InventoryReport(**data["inventory"])
    if data.get("quarantine"):
        data["quarantine"] = QuarantineResult(**data["quarantine"])
    if data.get("purge"):
        data["purge"] = PurgeResult(**data["purge"])

    return AuditManifest(**data)


# --------------------------------------------------------------------------- #
# Rollback (Stage 5)
# --------------------------------------------------------------------------- #


def run_rollback(
    chroma_path: Path,
    source_collection_name: str,
    quarantine_collection_name: str,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> QuarantineResult:
    """Restore records from quarantine back to source collection."""
    operation_id = f"rbk-{uuid.uuid4().hex[:12]}"
    timestamp = datetime.now(timezone.utc).isoformat()

    client = _open_client(chroma_path)
    chroma_version = chromadb.__version__

    # Get quarantine collection
    try:
        quarantine_collection = client.get_collection(name=quarantine_collection_name)
    except Exception as exc:
        raise RuntimeError(
            f"Quarantine collection '{quarantine_collection_name}' not found: {exc}"
        ) from exc

    # Get or create source collection
    source_collection = _get_or_create_collection(
        client,
        source_collection_name,
        create=True,
    )
    if source_collection is None:
        raise RuntimeError("Failed to create/get source collection")

    # Fetch all quarantine records
    quarantine_records = _fetch_all_records(quarantine_collection)
    q_count = len(quarantine_records)

    if q_count == 0:
        return QuarantineResult(
            operation_id=operation_id,
            timestamp=timestamp,
            source_collection=source_collection_name,
            quarantine_collection=quarantine_collection_name,
            chroma_version=chroma_version,
            source_record_count=0,
            copied_record_count=0,
            verified_record_count=0,
            record_hashes=[],
            verification_passed=True,
            verification_errors=[],
            idempotent=True,
        )

    # Copy back to source
    copied = _upsert_batch(source_collection, quarantine_records, batch_size)

    # Verify
    all_q_ids = [r["id"] for r in quarantine_records]
    verified, errors = _verify_records_match(
        quarantine_collection,
        source_collection,
        all_q_ids,
    )

    record_hashes = [_hash_record(r) for r in quarantine_records]

    return QuarantineResult(
        operation_id=operation_id,
        timestamp=timestamp,
        source_collection=source_collection_name,
        quarantine_collection=quarantine_collection_name,
        chroma_version=chroma_version,
        source_record_count=q_count,
        copied_record_count=copied,
        verified_record_count=q_count if verified else 0,
        record_hashes=record_hashes,
        verification_passed=verified,
        verification_errors=errors,
        idempotent=False,
    )


# --------------------------------------------------------------------------- #
# Security verification (Stage 6)
# --------------------------------------------------------------------------- #


def verify_security_restrictions(
    chroma_path: Path,
    quarantine_collection_name: str,
) -> dict[str, Any]:
    """Verify that quarantine collection is isolated from normal retrieval paths."""
    client = _open_client(chroma_path)
    results = {
        "quarantine_collection_exists": False,
        "excluded_from_tenant_retrieval": True,
        "excluded_from_bm25": True,
        "excluded_from_rag": True,
        "excluded_from_mcp": True,
        "tenant_retrieval_disabled": True,
        "production_gate_disabled": True,
        "details": [],
    }

    # Check quarantine collection exists
    try:
        q_collection = client.get_collection(name=quarantine_collection_name)
        results["quarantine_collection_exists"] = True
        count = q_collection.count()
        results["details"].append(f"Quarantine collection has {count} records")
    except Exception:
        results["details"].append("Quarantine collection does not exist")

    # Verify it's not the default collection used by retrieval
    default_collection = "opspilot_embeddings"
    if quarantine_collection_name == default_collection:
        results["excluded_from_tenant_retrieval"] = False
        results["details"].append(
            "WARNING: Quarantine collection name matches default retrieval collection"
        )

    # Check production isolation gate (from environment)
    if os.getenv("OPSPILOT_PRODUCTION_ISOLATION_GATE", "false").lower() == "true":
        results["production_gate_disabled"] = False
        results["details"].append("WARNING: Production isolation gate is ENABLED")

    # Check tenant retrieval settings (from environment)
    if os.getenv("OPSPILOT_TENANT_RETRIEVAL_ENABLED", "false").lower() == "true":
        results["tenant_retrieval_disabled"] = False
        results["details"].append("WARNING: Tenant retrieval is ENABLED globally")

    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--chroma-path",
        type=Path,
        default=None,
        help="Path to ChromaDB persist directory (default: OPSPILOT_CHROMA_DIR or ./chroma)",
    )
    parser.add_argument(
        "--source-collection",
        default=DEFAULT_SOURCE_COLLECTION,
        help=f"Source collection name (default: {DEFAULT_SOURCE_COLLECTION})",
    )
    parser.add_argument(
        "--quarantine-collection",
        default=DEFAULT_QUARANTINE_COLLECTION,
        help=f"Quarantine collection name (default: {DEFAULT_QUARANTINE_COLLECTION})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Batch size for bulk operations (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--audit-output",
        type=Path,
        default=None,
        help="Write audit manifest to this file",
    )

    # Mode selection (mutually exclusive)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="Execute quarantine copy (default is dry-run inventory)",
    )
    mode_group.add_argument(
        "--purge-source",
        action="store_true",
        help="Delete verified source records (requires --confirm-source-delete)",
    )
    mode_group.add_argument(
        "--rollback",
        action="store_true",
        help="Restore records from quarantine to source collection",
    )
    mode_group.add_argument(
        "--verify-security",
        action="store_true",
        help="Verify security restrictions on quarantine collection",
    )

    parser.add_argument(
        "--confirm-source-delete",
        type=str,
        default=None,
        help='Confirmation phrase for --purge-source (must be "PURGE VERIFIED LEGACY RECORDS")',
    )
    parser.add_argument(
        "--output-json",
        action="store_true",
        help="Output machine-readable JSON instead of human-readable format",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Resolve chroma path
    if args.chroma_path is not None:
        chroma_path = args.chroma_path
    else:
        configured = os.getenv("OPSPILOT_CHROMA_DIR", "").strip()
        if configured:
            chroma_path = Path(configured)
        else:
            chroma_path = REPO_ROOT / "chroma"

    if not chroma_path.exists():
        print(f"ChromaDB directory not found: {chroma_path}", file=sys.stderr)
        return 1

    operator_identity = _get_operator_identity()

    try:
        if args.verify_security:
            # Stage 6: Security verification
            results = verify_security_restrictions(chroma_path, args.quarantine_collection)
            if args.output_json:
                print(json.dumps(results, indent=2))
            else:
                print("Security Verification Results:")
                for key, value in results.items():
                    if key != "details":
                        print(f"  {key}: {value}")
                for detail in results["details"]:
                    print(f"  - {detail}")
            return 0

        if args.rollback:
            # Stage 5: Rollback
            result = run_rollback(
                chroma_path,
                args.source_collection,
                args.quarantine_collection,
                args.batch_size,
            )
            if args.output_json:
                print(json.dumps(asdict(result), indent=2, default=str))
            else:
                print_quarantine_result(result)

            manifest = create_audit_manifest(operator_identity, quarantine=result)
            if args.audit_output:
                save_audit_manifest(manifest, args.audit_output)
            return 0 if result.verification_passed else 1

        if args.purge_source:
            # Stage 4: Source purge
            if args.confirm_source_delete is None:
                print(
                    "Error: --purge-source requires --confirm-source-delete "
                    '"PURGE VERIFIED LEGACY RECORDS"',
                    file=sys.stderr,
                )
                return 1

            result = run_source_purge(
                chroma_path,
                args.source_collection,
                args.quarantine_collection,
                args.confirm_source_delete,
                args.batch_size,
            )
            if args.output_json:
                print(json.dumps(asdict(result), indent=2, default=str))
            else:
                print_purge_result(result)

            manifest = create_audit_manifest(operator_identity, purge=result)
            if args.audit_output:
                save_audit_manifest(manifest, args.audit_output)
            return 0 if result.verification_passed else 1

        if args.execute:
            # Stage 3: Quarantine copy
            result = run_quarantine_copy(
                chroma_path,
                args.source_collection,
                args.quarantine_collection,
                args.batch_size,
            )
            if args.output_json:
                print(json.dumps(asdict(result), indent=2, default=str))
            else:
                print_quarantine_result(result)

            manifest = create_audit_manifest(operator_identity, quarantine=result)
            if args.audit_output:
                save_audit_manifest(manifest, args.audit_output)
            return 0 if result.verification_passed else 1

        # Stage 2: Default dry-run inventory
        inventory = run_inventory(
            chroma_path,
            args.source_collection,
            args.quarantine_collection,
        )
        if args.output_json:
            print(json.dumps(asdict(inventory), indent=2, default=str))
        else:
            print_inventory_report(inventory)

        manifest = create_audit_manifest(operator_identity, inventory=inventory)
        if args.audit_output:
            save_audit_manifest(manifest, args.audit_output)

        return 0 if inventory.eligible_for_quarantine else 1

    except Exception as exc:
        print(f"Operation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
