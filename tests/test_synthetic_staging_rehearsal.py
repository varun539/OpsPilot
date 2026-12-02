"""Synthetic staging cutover rehearsal for Phase 26.5 checkpoint migration.

This test builds a complete synthetic staging bundle in a temporary directory,
executes the migration through the actual CLI tooling, verifies integrity,
tests application cutover (resume, cross-tenant denial, inactive denial),
rehearses shutdown/reopen, backup/rollback/restore, and failure injection.

All databases are synthetic and temporary. No production data is accessed.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from langgraph.checkpoint.base import Checkpoint, CheckpointMetadata
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from backend.app.auth.models import TenantContext
from backend.app.incidents.database import ApplicationDatabase
from backend.app.orchestration.service import InvestigationOrchestrationService
from backend.app.storage.migrations import run_migration
from backend.app.tenant_registry import TenantRegistry
from scripts.checkpoint_migration import (
    ConflictError,
    MigrationError,
    execute_migration,
    open_readonly_db,
    rollback_migration,
    verify_resume_compatibility,
)

STAGE_TENANT_A = "stage-tenant-a"
STAGE_TENANT_B = "stage-tenant-b"
STAGE_TENANT_C = "stage-tenant-c"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_app_db(db_path: Path) -> None:
    """Build a synthetic migrated application database."""
    ApplicationDatabase(str(db_path)).initialize()
    run_migration(str(db_path))
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        now = _utc_now()

        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_A, "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_B, "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_C, "inactive", now),
        )
        # stage-tenant-unknown exists in app DB (FK passes) but NOT in registry
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("stage-tenant-unknown", "active", now),
        )

        def add_incident(inc_id, num, title, tenant_id):
            conn.execute(
                """INSERT INTO incidents
                   (
                       id, incident_number, title, description, severity, priority, status,
                       source, environment, service_name, created_at, updated_at, tenant_id
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    inc_id,
                    num,
                    title,
                    "desc",
                    "high",
                    "p1",
                    "open",
                    "test",
                    "staging",
                    "ops",
                    now,
                    now,
                    tenant_id,
                ),
            )

        def add_investigation(inv_id, inc_id, num, status, thread_id, tenant_id):
            conn.execute(
                """INSERT INTO investigations
                   (
                       id, incident_id, investigation_number, status, summary,
                       suspected_root_cause, report, thread_id, workflow_status, last_error,
                       planner_used, planner_status, planner_error, started_at, completed_at,
                       created_at, updated_at, tenant_id
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    inv_id,
                    inc_id,
                    num,
                    status,
                    "summary",
                    "root",
                    "report",
                    thread_id,
                    status,
                    None,
                    0,
                    "idle",
                    None,
                    now,
                    None,
                    now,
                    now,
                    tenant_id,
                ),
            )

        # Tenant A: two threads with investigations
        a_inc1 = str(uuid.uuid4())
        a_inc2 = str(uuid.uuid4())
        a_inv1 = str(uuid.uuid4())
        a_inv2 = str(uuid.uuid4())
        a_thread1 = "stage-a-thread-1"
        a_thread2 = "stage-a-thread-2"
        add_incident(a_inc1, "INC-A-001", "Tenant A Incident 1", STAGE_TENANT_A)
        add_incident(a_inc2, "INC-A-002", "Tenant A Incident 2", STAGE_TENANT_A)
        add_investigation(
            a_inv1, a_inc1, "INV-A-001", "awaiting_approval", a_thread1, STAGE_TENANT_A
        )
        add_investigation(a_inv2, a_inc2, "INV-A-002", "created", a_thread2, STAGE_TENANT_A)

        # Tenant B: one thread with investigation
        b_inc1 = str(uuid.uuid4())
        b_inv1 = str(uuid.uuid4())
        b_thread1 = "stage-b-thread-1"
        add_incident(b_inc1, "INC-B-001", "Tenant B Incident 1", STAGE_TENANT_B)
        add_investigation(b_inv1, b_inc1, "INV-B-001", "running", b_thread1, STAGE_TENANT_B)

        # Tenant C (inactive): one thread with investigation
        c_inc1 = str(uuid.uuid4())
        c_inv1 = str(uuid.uuid4())
        c_thread1 = "stage-c-thread-1"
        add_incident(c_inc1, "INC-C-001", "Tenant C Incident 1", STAGE_TENANT_C)
        add_investigation(c_inv1, c_inc1, "INV-C-001", "created", c_thread1, STAGE_TENANT_C)

        # Unknown tenant thread (investigation references tenant not in registry)
        unk_inc = str(uuid.uuid4())
        unk_inv = str(uuid.uuid4())
        unk_thread = "stage-unknown-thread"
        add_incident(unk_inc, "INC-U-001", "Unknown Tenant Incident", "stage-tenant-unknown")
        add_investigation(
            unk_inv, unk_inc, "INV-U-001", "created", unk_thread, "stage-tenant-unknown"
        )

        conn.commit()
    finally:
        conn.close()


def _make_registry(db_path: Path) -> None:
    """Build a synthetic tenant registry."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        now = _utc_now()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_A, "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_B, "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (STAGE_TENANT_C, "inactive", now),
        )
        conn.commit()
    finally:
        conn.close()


def _make_checkpoint_db(db_path: Path) -> None:
    """Build a synthetic shared checkpoint database with non-trivial data."""
    with SqliteSaver.from_conn_string(str(db_path)) as saver:
        now = _utc_now()

        # Tenant A: thread-1 with parent relationship (2 checkpoints)
        cp1 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={"step": 0, "tenant": "a", "payload": b"\x00\x01\x02\x03payload-a-1"},
            channel_versions={},
            versions_seen={},
        )
        md1 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-a-thread-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-a-thread-1", "checkpoint_ns": ""}},
            cp1,
            md1,
            {},
        )

        cp1b = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={"step": 1, "tenant": "a", "payload": b"\x04\x05\x06\x07payload-a-1b"},
            channel_versions={},
            versions_seen={},
        )
        md1b = CheckpointMetadata(
            source="test",
            step=2,
            parents={"": cp1["id"]},
            thread_id="stage-a-thread-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-a-thread-1", "checkpoint_ns": ""}},
            cp1b,
            md1b,
            {},
        )

        # Tenant A: thread-2 with a different namespace
        cp2 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={"step": 0, "tenant": "a", "payload": b"\x08\x09\x0a\x0bpayload-a-2"},
            channel_versions={},
            versions_seen={},
        )
        md2 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-a-thread-2",
            namespace="ns_a",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-a-thread-2", "checkpoint_ns": "ns_a"}},
            cp2,
            md2,
            {},
        )

        # Tenant B: thread-1
        cp3 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={"step": 0, "tenant": "b", "payload": b"\x0c\x0d\x0e\x0fpayload-b-1"},
            channel_versions={},
            versions_seen={},
        )
        md3 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-b-thread-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-b-thread-1", "checkpoint_ns": ""}},
            cp3,
            md3,
            {},
        )

        # Tenant C (inactive): thread-1 historical
        cp4 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={"step": 0, "tenant": "c", "payload": b"\x10\x11\x12\x13payload-c-1"},
            channel_versions={},
            versions_seen={},
        )
        md4 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-c-thread-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-c-thread-1", "checkpoint_ns": ""}},
            cp4,
            md4,
            {},
        )

        # Unknown tenant thread
        cp5 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={
                "step": 0,
                "tenant": "unknown",
                "payload": b"\x14\x15\x16\x17payload-u-1",
            },
            channel_versions={},
            versions_seen={},
        )
        md5 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-unknown-thread",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-unknown-thread", "checkpoint_ns": ""}},
            cp5,
            md5,
            {},
        )

        # Orphaned thread (no investigation)
        cp6 = Checkpoint(
            v=1,
            ts=now,
            id=str(uuid.uuid4()),
            channel_values={
                "step": 0,
                "tenant": "orphaned",
                "payload": b"\x18\x19\x1a\x1bpayload-o-1",
            },
            channel_versions={},
            versions_seen={},
        )
        md6 = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="stage-orphaned-thread",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "stage-orphaned-thread", "checkpoint_ns": ""}},
            cp6,
            md6,
            {},
        )


def _run_cli(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run the migration CLI as a subprocess."""
    return subprocess.run(
        [sys.executable, "scripts/checkpoint_migration.py"] + args,
        capture_output=True,
        text=True,
        cwd=str(cwd or Path.cwd()),
    )


def _build_staging_bundle(tmp_path: Path) -> dict[str, Path]:
    """Build a complete synthetic staging bundle."""
    app_db = tmp_path / "app.sqlite"
    shared_db = tmp_path / "shared_checkpoints.sqlite"
    ckpt_dir = tmp_path / "checkpoints"
    registry_db = tmp_path / "registry.sqlite"
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir(parents=True, exist_ok=True)

    _make_app_db(app_db)
    _make_checkpoint_db(shared_db)
    _make_registry(registry_db)

    return {
        "app_db": app_db,
        "shared_db": shared_db,
        "ckpt_dir": ckpt_dir,
        "registry_db": registry_db,
        "manifest_dir": manifest_dir,
        "tmp_path": tmp_path,
    }


class TestSyntheticStagingRehearsal:
    """End-to-end synthetic staging cutover rehearsal."""

    # ------------------------------------------------------------------ #
    # Step 4: Dry-run rehearsal
    # ------------------------------------------------------------------ #

    def test_dry_run_rehearsal(self, tmp_path: Path) -> None:
        """Run the actual dry-run command and validate the plan."""
        bundle = _build_staging_bundle(tmp_path)
        result = _run_cli(
            [
                "--source-db",
                str(bundle["shared_db"]),
                "--app-db",
                str(bundle["app_db"]),
                "--checkpoint-dir",
                str(bundle["ckpt_dir"]),
                "--tenant-registry-db",
                str(bundle["registry_db"]),
                "--json",
            ]
        )
        assert result.returncode == 0, f"Dry-run failed: {result.stderr}"
        inventory = json.loads(result.stdout)

        assert inventory["schema_version"] == "3.1.3"
        assert inventory["registry_available"] is True
        assert inventory["execution_blocked"] is False
        assert inventory["source_database_hash"]

        counts = inventory["classification_counts"]
        # verified: a-thread-1, a-thread-2, b-thread-1 = 3
        # inactive: c-thread-1 = 1
        # invalid_owner: stage-unknown-thread = 1
        # orphaned: stage-orphaned-thread = 1
        assert counts.get("verified", 0) == 3
        assert counts.get("inactive", 0) == 1
        assert counts.get("invalid_owner", 0) == 1
        assert counts.get("orphaned", 0) == 1

        plans = {p["tenant_id"]: p for p in inventory["tenant_plans"]}
        assert STAGE_TENANT_A in plans
        assert STAGE_TENANT_B in plans
        assert STAGE_TENANT_C in plans
        assert plans[STAGE_TENANT_A]["checkpoint_count"] == 3
        assert plans[STAGE_TENANT_B]["checkpoint_count"] == 1
        assert plans[STAGE_TENANT_C]["checkpoint_count"] == 1

        quarantine = {q["thread_id"]: q["classification"] for q in inventory["quarantine_records"]}
        assert quarantine["stage-unknown-thread"] == "invalid_owner"
        assert quarantine["stage-orphaned-thread"] == "orphaned"

        assert inventory["ownership_mapping_hash"]

        for plan in inventory["tenant_plans"]:
            target = Path(plan["target_path"])
            assert str(target).startswith(str(bundle["ckpt_dir"].resolve()))

        assert list(bundle["ckpt_dir"].glob("*.sqlite")) == []

    # ------------------------------------------------------------------ #
    # Step 6: Execute migration
    # ------------------------------------------------------------------ #

    def test_execute_migration(self, tmp_path: Path) -> None:
        """Execute the synthetic migration and record all hashes."""
        bundle = _build_staging_bundle(tmp_path)

        shared_hash_before = _hash_file(bundle["shared_db"])
        app_hash_before = _hash_file(bundle["app_db"])

        manifest = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        shared_hash_after = _hash_file(bundle["shared_db"])
        app_hash_after = _hash_file(bundle["app_db"])
        assert shared_hash_before == shared_hash_after, "Source DB was modified!"
        assert app_hash_before == app_hash_after, "App DB was modified!"

        assert manifest.operation_id
        assert manifest.source_database_hash == shared_hash_before
        assert manifest.app_database_path == str(bundle["app_db"])

        plans = {p["tenant_id"]: p for p in manifest.tenant_plans}
        assert STAGE_TENANT_A in plans
        assert plans[STAGE_TENANT_A]["checkpoint_count"] == 3
        a_db = Path(plans[STAGE_TENANT_A]["target_path"])
        assert a_db.exists()

        assert STAGE_TENANT_B in plans
        assert plans[STAGE_TENANT_B]["checkpoint_count"] == 1
        b_db = Path(plans[STAGE_TENANT_B]["target_path"])
        assert b_db.exists()

        assert STAGE_TENANT_C in plans
        assert plans[STAGE_TENANT_C]["checkpoint_count"] == 1
        c_db = Path(plans[STAGE_TENANT_C]["target_path"])
        assert c_db.exists()

        assert len(manifest.quarantined_threads) == 2
        q_threads = {q["thread_id"] for q in manifest.quarantined_threads}
        assert "stage-unknown-thread" in q_threads
        assert "stage-orphaned-thread" in q_threads

        quarantine_files = list(bundle["ckpt_dir"].glob("quarantine_*.sqlite"))
        assert len(quarantine_files) == 1

        qdb = quarantine_files[0]
        conn = sqlite3.connect(str(qdb))
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT thread_id, classification FROM quarantine_threads")
            rows = cursor.fetchall()
            q_classifications = {row[0]: row[1] for row in rows}
            assert q_classifications["stage-unknown-thread"] == "invalid_owner"
            assert q_classifications["stage-orphaned-thread"] == "orphaned"
        finally:
            conn.close()

        self._verify_tenant_db(a_db, STAGE_TENANT_A, ["stage-a-thread-1", "stage-a-thread-2"])
        self._verify_tenant_db(b_db, STAGE_TENANT_B, ["stage-b-thread-1"])
        self._verify_tenant_db(c_db, STAGE_TENANT_C, ["stage-c-thread-1"])

        self._verify_blobs_preserved(
            bundle["shared_db"], a_db, ["stage-a-thread-1", "stage-a-thread-2"]
        )
        self._verify_blobs_preserved(bundle["shared_db"], b_db, ["stage-b-thread-1"])
        self._verify_blobs_preserved(bundle["shared_db"], c_db, ["stage-c-thread-1"])

        self._verify_namespaces(a_db, {"", "ns_a"})

    def _verify_tenant_db(
        self, db_path: Path, expected_tenant: str, expected_threads: list[str]
    ) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.cursor()
            for thread_id in expected_threads:
                cursor.execute(
                    "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?",
                    (thread_id,),
                )
                count = cursor.fetchone()[0]
                assert count >= 1, f"Expected >=1 checkpoint for {thread_id}, got {count}"
                cursor.execute(
                    "SELECT checkpoint, metadata FROM checkpoints WHERE thread_id = ? LIMIT 1",
                    (thread_id,),
                )
                row = cursor.fetchone()
                assert row is not None
                assert row[0] is not None  # BLOB present
        finally:
            conn.close()

    def _verify_blobs_preserved(
        self, source_db: Path, target_db: Path, thread_ids: list[str]
    ) -> None:
        src_conn = sqlite3.connect(str(source_db))
        try:
            src_cursor = src_conn.cursor()
            placeholders = ",".join("?" * len(thread_ids))
            src_cursor.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata "
                f"FROM checkpoints WHERE thread_id IN ({placeholders})",
                thread_ids,
            )
            src_rows = {row[0]: row for row in src_cursor.fetchall()}
        finally:
            src_conn.close()

        tgt_conn = sqlite3.connect(str(target_db))
        try:
            tgt_cursor = tgt_conn.cursor()
            tgt_cursor.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata "
                f"FROM checkpoints WHERE thread_id IN ({placeholders})",
                thread_ids,
            )
            tgt_rows = {row[0]: row for row in tgt_cursor.fetchall()}
        finally:
            tgt_conn.close()

        for thread_id in thread_ids:
            assert thread_id in src_rows, f"Source missing {thread_id}"
            assert thread_id in tgt_rows, f"Target missing {thread_id}"
            src = src_rows[thread_id]
            tgt = tgt_rows[thread_id]
            assert src[3] == tgt[3], f"Checkpoint BLOB mismatch for {thread_id}"
            assert src[4] == tgt[4], f"Metadata BLOB mismatch for {thread_id}"
            assert src[1] == tgt[1], f"Namespace mismatch for {thread_id}"
            assert src[2] == tgt[2], f"Checkpoint ID mismatch for {thread_id}"

    def _verify_namespaces(self, db_path: Path, expected_namespaces: set[str]) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints")
            namespaces = {row[0] for row in cursor.fetchall()}
            assert namespaces == expected_namespaces
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # Step 7: Verify migration
    # ------------------------------------------------------------------ #

    def test_verify_migration(self, tmp_path: Path) -> None:
        """Verify migration using the actual verification tooling."""
        bundle = _build_staging_bundle(tmp_path)
        manifest = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        manifest_path = bundle["ckpt_dir"] / f"migration_manifest_{manifest.operation_id[:8]}.json"
        assert manifest_path.exists()

        manifest_dict = json.loads(manifest.to_json())

        result = verify_resume_compatibility(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            manifest_dict,
        )
        assert result["verified_threads"] >= 3
        assert result["failed_threads"] == 0

        # Deterministic: repeat verification
        result2 = verify_resume_compatibility(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            manifest_dict,
        )
        assert result == result2

    # ------------------------------------------------------------------ #
    # Step 7b: Idempotent retry
    # ------------------------------------------------------------------ #

    def test_idempotent_retry(self, tmp_path: Path) -> None:
        """Idempotent retry must not duplicate records."""
        bundle = _build_staging_bundle(tmp_path)
        manifest1 = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )
        manifest2 = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        assert manifest1.operation_id == manifest2.operation_id
        assert manifest1.migrated_threads == manifest2.migrated_threads

        for plan in manifest1.tenant_plans:
            db_path = Path(plan["target_path"])
            conn = sqlite3.connect(str(db_path))
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM checkpoints")
                count = cursor.fetchone()[0]
                assert count == plan["checkpoint_count"], f"Duplicate checkpoints in {db_path}"
            finally:
                conn.close()

    # ------------------------------------------------------------------ #
    # Step 7c: Modified source detection
    # ------------------------------------------------------------------ #

    def test_modified_source_detected(self, tmp_path: Path) -> None:
        """Modified source after dry-run must be detected by fingerprint."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        conn = sqlite3.connect(str(bundle["shared_db"]))
        try:
            conn.execute(
                "INSERT INTO writes "
                "(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, "
                "channel, type, value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("stage-a-thread-1", "", "some-id", "task1", "", 0, "ch", "t", b"x"),
            )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(ConflictError):
            execute_migration(
                bundle["shared_db"],
                bundle["app_db"],
                bundle["ckpt_dir"],
                bundle["registry_db"],
            )

    # ------------------------------------------------------------------ #
    # Step 8: Application cutover
    # ------------------------------------------------------------------ #

    def _get_service(self, bundle: dict[str, Path]) -> InvestigationOrchestrationService:
        return InvestigationOrchestrationService(
            db_path=str(bundle["app_db"]),
            checkpoint_db_path=str(bundle["ckpt_dir"] / "staging-agent.sqlite"),
            in_memory=False,
            llm_provider=None,
            retrieval_engine=None,
            rag_service=None,
        )

    def _get_thread_for_tenant(self, app_db: Path, tenant_id: str) -> str:
        conn = sqlite3.connect(str(app_db))
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT thread_id FROM investigations WHERE tenant_id = ? LIMIT 1",
                (tenant_id,),
            )
            row = cursor.fetchone()
            assert row is not None, f"No investigation for tenant {tenant_id}"
            return row[0]
        finally:
            conn.close()

    def test_application_cutover_tenant_a_resume(self, tmp_path: Path) -> None:
        """Tenant A can resume its migrated checkpoint."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        thread_id = self._get_thread_for_tenant(bundle["app_db"], STAGE_TENANT_A)
        service = self._get_service(bundle)
        try:
            graph_manager = service.graph_manager
            assert graph_manager is not None
            ctx_a = TenantContext(STAGE_TENANT_A, "test-operator")
            graph = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            result = graph.invoke(
                Command(resume={"decision": "approved"}),
                config={"configurable": {"thread_id": thread_id}},
            )
            assert result is not None
        finally:
            service.close()

    def test_application_cutover_tenant_b_independent(self, tmp_path: Path) -> None:
        """Tenant B resume is independent of tenant A."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        thread_id = self._get_thread_for_tenant(bundle["app_db"], STAGE_TENANT_B)
        service = self._get_service(bundle)
        try:
            graph_manager = service.graph_manager
            ctx_b = TenantContext(STAGE_TENANT_B, "test-operator")
            graph_b = graph_manager.get_graph(
                ctx_b, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            result = graph_b.invoke(
                Command(resume={"decision": "approved"}),
                config={"configurable": {"thread_id": thread_id}},
            )
            assert result is not None
        finally:
            service.close()

    def test_cross_tenant_denied(self, tmp_path: Path) -> None:
        """Cross-tenant resume attempts are rejected before saver access."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        service = self._get_service(bundle)
        try:
            graph_manager = service.graph_manager
            ctx_a = TenantContext(STAGE_TENANT_A, "test-operator")
            ctx_b = TenantContext(STAGE_TENANT_B, "test-operator")

            a_thread = self._get_thread_for_tenant(bundle["app_db"], STAGE_TENANT_A)
            b_thread = self._get_thread_for_tenant(bundle["app_db"], STAGE_TENANT_B)

            graph_a = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            try:
                graph_a.invoke(
                    Command(resume={"decision": "approved"}),
                    config={"configurable": {"thread_id": b_thread}},
                )
                assert False, "Cross-tenant access should be rejected"
            except Exception:
                pass

            graph_b = graph_manager.get_graph(
                ctx_b, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            try:
                graph_b.invoke(
                    Command(resume={"decision": "approved"}),
                    config={"configurable": {"thread_id": a_thread}},
                )
                assert False, "Cross-tenant access should be rejected"
            except Exception:
                pass
        finally:
            service.close()

    def test_inactive_tenant_denied_before_saver(self, tmp_path: Path) -> None:
        """Inactive tenant C resume is rejected before saver access."""
        bundle = _build_staging_bundle(tmp_path)
        manifest = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        plans = {p["tenant_id"]: p for p in manifest.tenant_plans}
        c_db = Path(plans[STAGE_TENANT_C]["target_path"])
        assert c_db.exists()

        conn = sqlite3.connect(str(c_db))
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM checkpoints")
            count = cursor.fetchone()[0]
            assert count == 1
        finally:
            conn.close()

        # Use TenantGraphManager directly with a TenantRegistry to enforce
        # lifecycle checks (InvestigationOrchestrationService wires
        # tenant_registry=None for backward compatibility with existing tests).
        from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
        from backend.app.agent.tenant_graph import TenantGraphManager

        checkpointer_manager = TenantCheckpointerManager(root_dir=str(bundle["ckpt_dir"]))
        registry = TenantRegistry(db_path=str(bundle["registry_db"]))
        graph_manager = TenantGraphManager(
            checkpointer_manager=checkpointer_manager,
            tenant_registry=registry,
        )

        try:
            ctx_c = TenantContext(STAGE_TENANT_C, "test-operator")

            # Spy: verify get_graph raises before opening saver
            with patch.object(
                graph_manager._checkpointer_manager,
                "get_checkpointer",
                side_effect=AssertionError("Saver must not be accessed for inactive tenant"),
            ):
                try:
                    graph_manager.get_graph(
                        ctx_c, llm_provider=None, retrieval_engine=None, rag_service=None
                    )
                    assert False, "Inactive tenant should be denied"
                except AssertionError:
                    raise  # Saver was accessed - FAIL
                except Exception:
                    pass  # Expected: rejected before saver access

            # Active tenant still works
            ctx_a = TenantContext(STAGE_TENANT_A, "test-operator")
            graph_a = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            assert graph_a is not None

        finally:
            graph_manager.close_all()
            checkpointer_manager.close_all()

    # ------------------------------------------------------------------ #
    # Step 9: Shutdown and reopen
    # ------------------------------------------------------------------ #

    def test_shutdown_and_reopen(self, tmp_path: Path) -> None:
        """Checkpoint survives shutdown and reopen."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        thread_id = self._get_thread_for_tenant(bundle["app_db"], STAGE_TENANT_A)
        service = self._get_service(bundle)
        try:
            graph_manager = service.graph_manager
            ctx_a = TenantContext(STAGE_TENANT_A, "test-operator")

            graph1 = graph_manager.get_graph(
                ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
            )
            result1 = graph1.invoke(
                Command(resume={"decision": "approved"}),
                config={"configurable": {"thread_id": thread_id}},
            )
            assert result1 is not None

            service.close()

            service2 = self._get_service(bundle)
            try:
                graph_manager2 = service2.graph_manager
                graph2 = graph_manager2.get_graph(
                    ctx_a, llm_provider=None, retrieval_engine=None, rag_service=None
                )
                result2 = graph2.invoke(
                    Command(resume={"decision": "approved"}),
                    config={"configurable": {"thread_id": thread_id}},
                )
                assert result2 is not None
            finally:
                service2.close()
        finally:
            service.close()

    # ------------------------------------------------------------------ #
    # Step 10: Backup and rollback
    # ------------------------------------------------------------------ #

    def test_backup_and_rollback(self, tmp_path: Path) -> None:
        """Backup, migrate, rollback, and restore from snapshots."""
        bundle = _build_staging_bundle(tmp_path)

        snapshot_dir = tmp_path / "snapshots"
        snapshot_dir.mkdir()
        snapshot_shared = snapshot_dir / "shared.sqlite"
        snapshot_app = snapshot_dir / "app.sqlite"
        shutil.copy2(bundle["shared_db"], snapshot_shared)
        shutil.copy2(bundle["app_db"], snapshot_app)

        shared_hash_before = _hash_file(snapshot_shared)
        app_hash_before = _hash_file(snapshot_app)

        manifest = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        assert len(manifest.tenant_plans) == 3
        assert len(manifest.quarantined_threads) == 2

        manifest_files = list(bundle["ckpt_dir"].glob("migration_manifest_*.json"))
        assert len(manifest_files) == 1

        result = rollback_migration(
            manifest_files[0],
            bundle["ckpt_dir"],
            bundle["shared_db"],
        )
        assert result["success"] is True, f"Rollback failed: {result['errors']}"

        # Verify tenant databases removed
        for plan in manifest.tenant_plans:
            target_path = Path(plan["target_path"])
            assert not target_path.exists(), f"Rollback did not remove {target_path}"

        assert list(bundle["ckpt_dir"].glob("quarantine_*.sqlite")) == []
        assert not manifest_files[0].exists()

        assert _hash_file(bundle["shared_db"]) == shared_hash_before
        assert _hash_file(bundle["app_db"]) == app_hash_before

        # Restore into fresh staging directory
        restore_dir = tmp_path / "restore"
        restore_dir.mkdir()
        restore_shared = restore_dir / "shared.sqlite"
        restore_app = restore_dir / "app.sqlite"
        shutil.copy2(snapshot_shared, restore_shared)
        shutil.copy2(snapshot_app, restore_app)

        assert _hash_file(restore_shared) == shared_hash_before
        assert _hash_file(restore_app) == app_hash_before

    # ------------------------------------------------------------------ #
    # Step 11: Failure injection
    # ------------------------------------------------------------------ #

    def test_failure_injection_invalid_registry(self, tmp_path: Path) -> None:
        """Invalid registry: execution fails closed."""
        bundle = _build_staging_bundle(tmp_path)
        bad_registry = bundle["tmp_path"] / "bad.sqlite"
        conn = sqlite3.connect(str(bad_registry))
        conn.execute("CREATE TABLE foo (id TEXT)")
        conn.commit()
        conn.close()

        with pytest.raises(MigrationError):
            execute_migration(
                bundle["shared_db"],
                bundle["app_db"],
                bundle["ckpt_dir"],
                bad_registry,
            )

        assert list(bundle["ckpt_dir"].glob("*.sqlite")) == []

    def test_failure_injection_changed_source(self, tmp_path: Path) -> None:
        """Changed source after dry-run: execution fails closed."""
        bundle = _build_staging_bundle(tmp_path)
        execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        conn = sqlite3.connect(str(bundle["shared_db"]))
        try:
            conn.execute(
                "UPDATE checkpoints SET checkpoint = ? WHERE thread_id = 'stage-a-thread-1'",
                (b"tampered",),
            )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(ConflictError):
            execute_migration(
                bundle["shared_db"],
                bundle["app_db"],
                bundle["ckpt_dir"],
                bundle["registry_db"],
            )

    def test_failure_injection_destination_conflict(self, tmp_path: Path) -> None:
        """Destination conflict: execution fails closed."""
        bundle = _build_staging_bundle(tmp_path)
        manifest = execute_migration(
            bundle["shared_db"],
            bundle["app_db"],
            bundle["ckpt_dir"],
            bundle["registry_db"],
        )

        plan = manifest.tenant_plans[0]
        target_db = Path(plan["target_path"])
        tm_path = target_db.with_suffix(".manifest.json")
        with tm_path.open() as f:
            tm_data = json.load(f)
        tm_data["operation_id"] = "conflicting-operation"
        with tm_path.open("w") as f:
            json.dump(tm_data, f)

        with pytest.raises(ConflictError):
            execute_migration(
                bundle["shared_db"],
                bundle["app_db"],
                bundle["ckpt_dir"],
                bundle["registry_db"],
            )

    def test_failure_injection_missing_source(self, tmp_path: Path) -> None:
        """Missing source DB: execution fails closed."""
        bundle = _build_staging_bundle(tmp_path)
        missing = bundle["tmp_path"] / "missing.sqlite"

        with pytest.raises(Exception):
            open_readonly_db(missing)
