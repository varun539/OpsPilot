#!/usr/bin/env python
"""Legacy Knowledge Ownership Manifest Generator and Validator.

This script implements:
1. Source document inventory with SHA-256 hashes
2. Strict manifest schema with versioning
3. Manifest generation (unassigned, pending review)
4. Manifest validation against tenant registry and source integrity
5. Reindex eligibility contract for Stage 4D tooling
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

MANIFEST_VERSION = 1
DEFAULT_KNOWLEDGE_BASE_DIR = REPO_ROOT / "data" / "knowledge_base"
DEFAULT_MANIFEST_DIR = REPO_ROOT / "data" / "manifests"
DEFAULT_MANIFEST_TEMPLATE = DEFAULT_MANIFEST_DIR / "legacy_knowledge_ownership.template.json"

VALID_OWNERSHIP_TYPES = frozenset({"unassigned", "tenant_specific", "explicitly_shared"})
VALID_APPROVAL_STATUSES = frozenset({"pending", "approved", "rejected"})

TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _is_subpath(path: Path, parent: Path) -> bool:
    """Check if path is a subpath of parent (handles symlinks via resolve)."""
    try:
        return path.resolve().is_relative_to(parent.resolve())
    except ValueError:
        # is_relative_to raises ValueError if paths are on different drives (Windows)
        return False


# --------------------------------------------------------------------------- #
# Data structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SourceDocument:
    """Inventory entry for one source document."""

    document_id: str
    source_path: str
    file_format: str
    source_sha256: str
    file_size: int
    title: str
    category: str
    component: str
    severity: str
    tags: list[str]
    source_type: str
    applies_to: str | None
    last_updated: str | None
    related_documents: list[str]
    mtime: float | None = None


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """One entry in the ownership manifest."""

    document_id: str
    source_path: str
    source_sha256: str
    ownership_type: str
    tenant_ids: list[str]
    approval_status: str
    approved_by: str | None
    approved_at: str | None
    authorization_reference: str | None
    review_notes: str | None = None


@dataclass(frozen=True, slots=True)
class OwnershipManifest:
    """Complete ownership manifest."""

    manifest_version: int
    generated_at: str
    generated_by: str
    knowledge_base_root: str
    entries: list[ManifestEntry]


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Result of manifest validation."""

    valid: bool
    total_documents: int
    approved_tenant_specific: int
    approved_explicitly_shared: int
    unassigned_documents: int
    pending_documents: int
    invalid_entries: list[str]
    tenant_ids_referenced: list[str]
    reindex_eligible: list[dict[str, Any]]
    errors: list[str]


@dataclass(frozen=True, slots=True)
class ReindexEligibility:
    """Reindex eligibility for one document-tenant assignment."""

    document_id: str
    source_path: str
    tenant_id: str
    ownership_type: str
    eligible: bool
    reason: str | None = None
    source_sha256: str | None = None


# --------------------------------------------------------------------------- #
# Source document inventory
# --------------------------------------------------------------------------- #


def _compute_sha256(filepath: Path) -> str:
    """Compute SHA-256 hash of file content."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from markdown content."""
    import yaml

    lines = content.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ValueError("Document does not start with frontmatter delimiter")

    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            frontmatter_text = "\n".join(lines[1:i])
            body = "\n".join(lines[i + 1 :])
            frontmatter = yaml.safe_load(frontmatter_text)
            return frontmatter or {}, body

    raise ValueError("Frontmatter not closed")


def inventory_source_documents(kb_root: Path) -> list[SourceDocument]:
    """Build complete inventory of source documents."""
    documents = []
    md_files = sorted(kb_root.glob("*.md"))

    for md_file in md_files:
        # Skip symlinks to avoid escaping KB root
        if md_file.is_symlink():
            continue
        try:
            content = md_file.read_text(encoding="utf-8")
            frontmatter, body = _parse_frontmatter(content)
        except ValueError:
            # Skip files without valid frontmatter
            continue

        # Compute hashes and metadata
        source_sha256 = _compute_sha256(md_file)
        stat = md_file.stat()
        file_size = stat.st_size
        mtime = stat.st_mtime

        # Extract metadata
        doc_id = frontmatter.get("id", "")
        title = frontmatter.get("title", "")
        category = frontmatter.get("category", "")
        component = frontmatter.get("component", "")
        severity = frontmatter.get("severity", "")
        tags = frontmatter.get("tags", [])
        source_type = frontmatter.get("source_type", "synthetic")
        applies_to = frontmatter.get("applies_to")
        last_updated = frontmatter.get("last_updated")
        related_documents = frontmatter.get("related_documents", [])

        documents.append(
            SourceDocument(
                document_id=doc_id,
                source_path=md_file.relative_to(kb_root).as_posix(),
                file_format="markdown",
                source_sha256=source_sha256,
                file_size=file_size,
                title=title,
                category=category,
                component=component,
                severity=severity,
                tags=tags,
                source_type=source_type,
                applies_to=applies_to,
                last_updated=last_updated,
                related_documents=related_documents,
                mtime=mtime,
            )
        )

    return documents


def print_inventory(documents: list[SourceDocument]) -> None:
    """Print human-readable inventory."""
    print("=" * 80)
    print("Legacy Knowledge Source Document Inventory")
    print("=" * 80)
    print(f"Knowledge base root: {DEFAULT_KNOWLEDGE_BASE_DIR}")
    print(f"Total documents: {len(documents)}")
    print()
    for doc in documents:
        print(f"Document ID:     {doc.document_id}")
        print(f"  Source path:   {doc.source_path}")
        print(f"  SHA-256:       {doc.source_sha256}")
        print(f"  Size:          {doc.file_size} bytes")
        print(f"  Title:         {doc.title}")
        print(f"  Category:      {doc.category}")
        print(f"  Component:     {doc.component}")
        print(f"  Severity:      {doc.severity}")
        print(f"  Tags:          {', '.join(doc.tags)}")
        print(f"  Source type:   {doc.source_type}")
        if doc.applies_to:
            print(f"  Applies to:    {doc.applies_to}")
        if doc.last_updated:
            print(f"  Last updated:  {doc.last_updated}")
        if doc.related_documents:
            print(f"  Related:       {', '.join(doc.related_documents)}")
        print()
    print("=" * 80)


# --------------------------------------------------------------------------- #
# Manifest generation
# --------------------------------------------------------------------------- #


def _get_operator_identity() -> str:
    """Get operator identity from environment or system."""
    if identity := os.getenv("OPSPILOT_OPERATOR_ID"):
        return identity
    if user := os.getenv("USER") or os.getenv("USERNAME"):
        return f"local:{user}"
    return f"unknown:{os.urandom(4).hex()}"


def generate_manifest(
    documents: list[SourceDocument],
    output_path: Path | None = None,
) -> OwnershipManifest:
    """Generate ownership manifest with all documents unassigned."""
    entries = []
    for doc in documents:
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
            review_notes="Awaiting human review. No ownership inferred from source provenance.",
        )
        entries.append(entry)

    manifest = OwnershipManifest(
        manifest_version=MANIFEST_VERSION,
        generated_at=datetime.now(timezone.utc).isoformat(),
        generated_by=_get_operator_identity(),
        knowledge_base_root=str(DEFAULT_KNOWLEDGE_BASE_DIR),
        entries=entries,
    )

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(asdict(manifest), f, indent=2)
        print(f"Manifest written to: {output_path}")

    return manifest


def print_manifest_summary(manifest: OwnershipManifest) -> None:
    """Print manifest summary."""
    print("=" * 80)
    print("Ownership Manifest Summary")
    print("=" * 80)
    print(f"Version:         {manifest.manifest_version}")
    print(f"Generated at:    {manifest.generated_at}")
    print(f"Generated by:    {manifest.generated_by}")
    print(f"KB root:         {manifest.knowledge_base_root}")
    print(f"Total entries:   {len(manifest.entries)}")
    print()
    by_status: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for entry in manifest.entries:
        by_status[entry.approval_status] = by_status.get(entry.approval_status, 0) + 1
        by_type[entry.ownership_type] = by_type.get(entry.ownership_type, 0) + 1
    print("By approval status:")
    for status, count in sorted(by_status.items()):
        print(f"  {status}: {count}")
    print("By ownership type:")
    for otype, count in sorted(by_type.items()):
        print(f"  {otype}: {count}")
    print()
    print("Documents requiring review:")
    for entry in manifest.entries:
        print(f"  - {entry.document_id} ({entry.source_path}) [{entry.approval_status}]")
    print("=" * 80)


# --------------------------------------------------------------------------- #
# Manifest validation
# --------------------------------------------------------------------------- #


def _validate_tenant_id(tenant_id: str) -> bool:
    """Validate tenant ID format."""
    return bool(TENANT_ID_PATTERN.match(tenant_id))


def _load_manifest(manifest_path: Path) -> OwnershipManifest:
    """Load and parse manifest from file."""
    with open(manifest_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # Validate version
    if data.get("manifest_version") != MANIFEST_VERSION:
        raise ValueError(
            f"Unsupported manifest version: {data.get('manifest_version')}. "
            f"Expected {MANIFEST_VERSION}."
        )

    entries = [ManifestEntry(**e) for e in data.get("entries", [])]
    return OwnershipManifest(
        manifest_version=data["manifest_version"],
        generated_at=data["generated_at"],
        generated_by=data["generated_by"],
        knowledge_base_root=data["knowledge_base_root"],
        entries=entries,
    )


def validate_manifest(
    manifest_path: Path,
    kb_root: Path,
    db_path: Path | None = None,
) -> ValidationResult:
    """Validate manifest against source documents and tenant registry."""
    manifest = _load_manifest(manifest_path)

    # Inventory current source documents
    current_docs = inventory_source_documents(kb_root)
    current_by_id = {d.document_id: d for d in current_docs}

    errors = []
    invalid_entries = []
    tenant_ids_referenced: set[str] = set()
    reindex_eligible = []

    # Check for unknown fields in manifest (strict schema)
    # This is handled by the dataclass parsing - unknown fields would be ignored
    # but we can check the raw JSON
    with open(manifest_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    allowed_top_level = {
        "manifest_version",
        "generated_at",
        "generated_by",
        "knowledge_base_root",
        "entries",
    }
    for key in raw:
        if key not in allowed_top_level:
            errors.append(f"Unknown top-level manifest field: {key}")

    allowed_entry_fields = {
        "document_id",
        "source_path",
        "source_sha256",
        "ownership_type",
        "tenant_ids",
        "approval_status",
        "approved_by",
        "approved_at",
        "authorization_reference",
        "review_notes",
    }
    for i, entry in enumerate(raw.get("entries", [])):
        for key in entry:
            if key not in allowed_entry_fields:
                errors.append(
                    f"Entry {i} ({entry.get('document_id', 'unknown')}): unknown field '{key}'"
                )

    # Validate each entry
    for entry in manifest.entries:
        # Check duplicate document IDs
        pass  # Handled below

        # Validate ownership type
        if entry.ownership_type not in VALID_OWNERSHIP_TYPES:
            errors.append(f"{entry.document_id}: invalid ownership_type '{entry.ownership_type}'")
            invalid_entries.append(entry.document_id)

        # Validate approval status
        if entry.approval_status not in VALID_APPROVAL_STATUSES:
            errors.append(f"{entry.document_id}: invalid approval_status '{entry.approval_status}'")
            invalid_entries.append(entry.document_id)

        # Validate tenant IDs format
        for tid in entry.tenant_ids:
            if not _validate_tenant_id(tid):
                errors.append(f"{entry.document_id}: invalid tenant_id format '{tid}'")
                invalid_entries.append(entry.document_id)
            tenant_ids_referenced.add(tid)

        # Check duplicate tenant IDs within entry
        if len(entry.tenant_ids) != len(set(entry.tenant_ids)):
            errors.append(f"{entry.document_id}: duplicate tenant_ids in entry")
            invalid_entries.append(entry.document_id)

        # Validate source document exists and hash matches
        if entry.document_id not in current_by_id:
            errors.append(f"{entry.document_id}: source document not found in knowledge base")
            invalid_entries.append(entry.document_id)
        else:
            current_doc = current_by_id[entry.document_id]
            if current_doc.source_sha256 != entry.source_sha256:
                errors.append(
                    f"{entry.document_id}: source hash mismatch (document modified since manifest)"
                )
                invalid_entries.append(entry.document_id)

        # Validate ownership type consistency
        if entry.ownership_type == "tenant_specific":
            if len(entry.tenant_ids) != 1:
                errors.append(
                    f"{entry.document_id}: tenant_specific requires exactly one tenant_id"
                )
                invalid_entries.append(entry.document_id)
        elif entry.ownership_type == "explicitly_shared":
            if len(entry.tenant_ids) < 2:
                errors.append(
                    f"{entry.document_id}: explicitly_shared requires at least two tenant_ids"
                )
                invalid_entries.append(entry.document_id)
            if not entry.authorization_reference:
                errors.append(
                    f"{entry.document_id}: explicitly_shared requires authorization_reference"
                )
                invalid_entries.append(entry.document_id)
            # explicitly_shared must be approved (not pending/rejected)
            if entry.approval_status != "approved":
                errors.append(
                    f"{entry.document_id}: explicitly_shared documents must "
                    "have approval_status 'approved'"
                )
                invalid_entries.append(entry.document_id)

        # Validate source_path is within KB root (no path traversal, no absolute paths outside KB)
        try:
            kb_root_resolved = kb_root.resolve()
            source_path = Path(entry.source_path)
            # If source_path is absolute, resolve it and check it's under kb_root
            if source_path.is_absolute():
                source_resolved = source_path.resolve()
                if not _is_subpath(source_resolved, kb_root_resolved):
                    errors.append(
                        f"{entry.document_id}: source_path is absolute and "
                        "outside knowledge base root"
                    )
                    invalid_entries.append(entry.document_id)
            else:
                # Relative path - resolve relative to kb_root and check no traversal
                source_resolved = (kb_root / source_path).resolve()
                if not _is_subpath(source_resolved, kb_root_resolved):
                    errors.append(
                        f"{entry.document_id}: source_path traverses outside knowledge base root"
                    )
                    invalid_entries.append(entry.document_id)
        except Exception as e:
            errors.append(f"{entry.document_id}: invalid source_path '{entry.source_path}': {e}")
            invalid_entries.append(entry.document_id)

        # Validate approval completeness
        if entry.approval_status == "approved":
            if not entry.approved_by:
                errors.append(f"{entry.document_id}: approved entry missing approved_by")
                invalid_entries.append(entry.document_id)
            if not entry.approved_at:
                errors.append(f"{entry.document_id}: approved entry missing approved_at")
                invalid_entries.append(entry.document_id)
            # Check tenant registry if db_path provided
            if db_path:
                _validate_tenant_registry(entry, db_path, errors, invalid_entries)

        # Unassigned/pending cannot be indexed
        if entry.approval_status in ("pending", "rejected") or entry.ownership_type == "unassigned":
            pass  # Not eligible - handled in reindex eligibility

        # Build reindex eligibility
        if entry.approval_status == "approved" and entry.ownership_type in (
            "tenant_specific",
            "explicitly_shared",
        ):
            for tid in entry.tenant_ids:
                reindex_eligible.append(
                    {
                        "document_id": entry.document_id,
                        "source_path": entry.source_path,
                        "tenant_id": tid,
                        "ownership_type": entry.ownership_type,
                        "eligible": entry.document_id not in invalid_entries,
                        "reason": None
                        if entry.document_id not in invalid_entries
                        else "Invalid entry",
                    }
                )

    # Check for duplicate (document_id, tenant_id) pairs across entries
    # Same document_id is allowed for different tenants (namespaced in ChromaDB)
    seen_pairs: set[tuple[str, str]] = set()
    for entry in manifest.entries:
        if entry.ownership_type == "tenant_specific":
            for tid in entry.tenant_ids:
                pair = (entry.document_id, tid)
                if pair in seen_pairs:
                    errors.append(
                        "Duplicate (document_id, tenant_id) pair in manifest: "
                        f"{entry.document_id} for tenant {tid}"
                    )
                    invalid_entries.append(entry.document_id)
                seen_pairs.add(pair)
        elif entry.ownership_type == "explicitly_shared":
            for tid in entry.tenant_ids:
                pair = (entry.document_id, tid)
                if pair in seen_pairs:
                    errors.append(
                        "Duplicate (document_id, tenant_id) pair in manifest: "
                        f"{entry.document_id} for tenant {tid}"
                    )
                    invalid_entries.append(entry.document_id)
                seen_pairs.add(pair)
        else:
            # For unassigned/pending, just track by document_id (using empty tenant_id)
            pair = (entry.document_id, "")
            if pair in seen_pairs:
                errors.append(f"Duplicate document_id in manifest: {entry.document_id}")
                invalid_entries.append(entry.document_id)
            seen_pairs.add(pair)

    # Count documents by status
    approved_tenant_specific = sum(
        1
        for e in manifest.entries
        if e.approval_status == "approved"
        and e.ownership_type == "tenant_specific"
        and e.document_id not in invalid_entries
    )
    approved_explicitly_shared = sum(
        1
        for e in manifest.entries
        if e.approval_status == "approved"
        and e.ownership_type == "explicitly_shared"
        and e.document_id not in invalid_entries
    )
    unassigned_documents = sum(
        1
        for e in manifest.entries
        if e.ownership_type == "unassigned" and e.document_id not in invalid_entries
    )
    pending_documents = sum(
        1
        for e in manifest.entries
        if e.approval_status == "pending" and e.document_id not in invalid_entries
    )

    valid = len(errors) == 0

    return ValidationResult(
        valid=valid,
        total_documents=len(manifest.entries),
        approved_tenant_specific=approved_tenant_specific,
        approved_explicitly_shared=approved_explicitly_shared,
        unassigned_documents=unassigned_documents,
        pending_documents=pending_documents,
        invalid_entries=list(set(invalid_entries)),
        tenant_ids_referenced=sorted(tenant_ids_referenced),
        reindex_eligible=reindex_eligible,
        errors=errors,
    )


def _validate_tenant_registry(
    entry: ManifestEntry,
    db_path: Path,
    errors: list[str],
    invalid_entries: list[str],
) -> None:
    """Validate tenant exists and is active in registry."""
    try:
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        for tid in entry.tenant_ids:
            row = conn.execute("SELECT id, status FROM tenants WHERE id = ?", (tid,)).fetchone()
            if row is None:
                errors.append(f"{entry.document_id}: tenant '{tid}' not provisioned in registry")
                invalid_entries.append(entry.document_id)
            elif row["status"] != "active":
                errors.append(
                    f"{entry.document_id}: tenant '{tid}' is not active (status: {row['status']})"
                )
                invalid_entries.append(entry.document_id)
        conn.close()
    except Exception as exc:
        errors.append(f"{entry.document_id}: tenant registry check failed: {exc}")
        invalid_entries.append(entry.document_id)


def print_validation_result(result: ValidationResult) -> None:
    """Print validation result."""
    print("=" * 80)
    print("Manifest Validation Result")
    print("=" * 80)
    print(f"Valid:                    {result.valid}")
    print(f"Total documents:          {result.total_documents}")
    print(f"  Approved tenant-specific: {result.approved_tenant_specific}")
    print(f"  Approved explicitly-shared: {result.approved_explicitly_shared}")
    print(f"  Unassigned:             {result.unassigned_documents}")
    print(f"  Pending:                {result.pending_documents}")
    print(f"Invalid entries:          {len(result.invalid_entries)}")
    if result.invalid_entries:
        for eid in result.invalid_entries:
            print(f"  - {eid}")
    print(f"Tenant IDs referenced:    {len(result.tenant_ids_referenced)}")
    for tid in result.tenant_ids_referenced:
        print(f"  - {tid}")
    print(f"Reindex eligible:         {len(result.reindex_eligible)}")
    for rel in result.reindex_eligible:
        status = "ELIGIBLE" if rel["eligible"] else "BLOCKED"
        print(f"  - {rel['document_id']} -> {rel['tenant_id']} [{status}]")
    if result.errors:
        print("Errors:")
        for err in result.errors:
            print(f"  - {err}")
    print("=" * 80)


# --------------------------------------------------------------------------- #
# Reindex eligibility contract
# --------------------------------------------------------------------------- #


def get_reindex_eligibility(
    manifest_path: Path,
    kb_root: Path,
    db_path: Path | None = None,
) -> list[ReindexEligibility]:
    """Get reindex eligibility - only explicitly approved assignments.

    This is the contract function for Stage 4D indexing tooling.
    """
    result = validate_manifest(manifest_path, kb_root, db_path)

    eligibility = []
    for rel in result.reindex_eligible:
        # Compute source hash for eligible entries
        source_sha256 = None
        if rel["eligible"]:
            source_file = kb_root / rel["source_path"]
            if source_file.exists():
                source_sha256 = _compute_sha256(source_file)
        if rel["eligible"]:
            eligibility.append(
                ReindexEligibility(
                    document_id=rel["document_id"],
                    source_path=rel["source_path"],
                    tenant_id=rel["tenant_id"],
                    ownership_type=rel["ownership_type"],
                    eligible=True,
                    reason=None,
                    source_sha256=source_sha256,
                )
            )
        else:
            eligibility.append(
                ReindexEligibility(
                    document_id=rel["document_id"],
                    source_path=rel["source_path"],
                    tenant_id=rel["tenant_id"],
                    ownership_type=rel["ownership_type"],
                    eligible=False,
                    reason=rel["reason"] or "Validation failed",
                    source_sha256=source_sha256,
                )
            )

    return eligibility


def print_eligibility(eligibility: list[ReindexEligibility]) -> None:
    """Print reindex eligibility."""
    print("=" * 80)
    print("Reindex Eligibility Contract")
    print("=" * 80)
    eligible_count = sum(1 for e in eligibility if e.eligible)
    print(f"Total assignments: {len(eligibility)}")
    print(f"Eligible:          {eligible_count}")
    print(f"Blocked:           {len(eligibility) - eligible_count}")
    print()
    for e in eligibility:
        status = "ELIGIBLE" if e.eligible else "BLOCKED"
        print(f"  {e.document_id} -> {e.tenant_id} [{e.ownership_type}] {status}")
        if e.reason:
            print(f"    Reason: {e.reason}")
    print("=" * 80)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Legacy Knowledge Ownership Manifest Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # inventory command
    inv = subparsers.add_parser("inventory", help="Build source document inventory")
    inv.add_argument("--kb-root", type=Path, default=DEFAULT_KNOWLEDGE_BASE_DIR)
    inv.add_argument("--output-json", type=Path, help="Write inventory as JSON")

    # generate command
    gen = subparsers.add_parser("generate", help="Generate ownership manifest template")
    gen.add_argument("--kb-root", type=Path, default=DEFAULT_KNOWLEDGE_BASE_DIR)
    gen.add_argument("--output", type=Path, required=True, help="Output manifest path")
    gen.add_argument("--force", action="store_true", help="Overwrite existing manifest")

    # validate command
    val = subparsers.add_parser("validate", help="Validate ownership manifest")
    val.add_argument("--manifest", type=Path, required=True, help="Manifest file path")
    val.add_argument("--kb-root", type=Path, default=DEFAULT_KNOWLEDGE_BASE_DIR)
    val.add_argument(
        "--db-path", type=Path, help="SQLite database path for tenant registry validation"
    )
    val.add_argument("--output-json", type=Path, help="Write validation result as JSON")

    # eligibility command
    elig = subparsers.add_parser("eligibility", help="Get reindex eligibility (Stage 4D contract)")
    elig.add_argument("--manifest", type=Path, required=True, help="Manifest file path")
    elig.add_argument("--kb-root", type=Path, default=DEFAULT_KNOWLEDGE_BASE_DIR)
    elig.add_argument(
        "--db-path", type=Path, help="SQLite database path for tenant registry validation"
    )
    elig.add_argument("--output-json", type=Path, help="Write eligibility as JSON")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "inventory":
            docs = inventory_source_documents(args.kb_root)
            print_inventory(docs)
            if args.output_json:
                data = [asdict(d) for d in docs]
                with open(args.output_json, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                print(f"Inventory JSON written to: {args.output_json}")
            return 0

        elif args.command == "generate":
            docs = inventory_source_documents(args.kb_root)
            if args.output.exists() and not args.force:
                print(
                    f"Error: Manifest already exists at {args.output}. Use --force to overwrite.",
                    file=sys.stderr,
                )
                return 1
            manifest = generate_manifest(docs, args.output)
            print_manifest_summary(manifest)
            return 0

        elif args.command == "validate":
            result = validate_manifest(args.manifest, args.kb_root, args.db_path)
            print_validation_result(result)
            if args.output_json:
                with open(args.output_json, "w", encoding="utf-8") as f:
                    json.dump(asdict(result), f, indent=2, default=str)
                print(f"Validation JSON written to: {args.output_json}")
            return 0 if result.valid else 1

        elif args.command == "eligibility":
            eligibility = get_reindex_eligibility(args.manifest, args.kb_root, args.db_path)
            print_eligibility(eligibility)
            if args.output_json:
                with open(args.output_json, "w", encoding="utf-8") as f:
                    json.dump([asdict(e) for e in eligibility], f, indent=2, default=str)
                print(f"Eligibility JSON written to: {args.output_json}")
            # Exit code 0 if any eligible, 1 if none eligible (but not an error)
            return 0 if any(e.eligible for e in eligibility) else 1

        return 0

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
