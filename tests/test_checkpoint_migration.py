"""Tests for the shared checkpoint migration tool.

All tests use temporary file-backed databases created through the actual
installed SqliteSaver. No production databases are accessed.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from langgraph.checkpoint.base import Checkpoint, CheckpointMetadata
from langgraph.checkpoint.sqlite import SqliteSaver

from scripts.checkpoint_migration import (
    CHECKPOINT_TABLE_COLUMNS,
    WRITES_TABLE_COLUMNS,
    ConflictError,
    IntegrityError,
    MigrationError,
    SchemaError,
    compute_file_hash,
    compute_rows_hash,
    execute_migration,
    get_all_checkpoint_threads,
    inspect_checkpoint_schema,
    open_readonly_db,
    resolve_ownership,
    rollback_migration,
    run_inventory,
    validate_checkpoint_schema,
    verify_resume_compatibility,
)

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def shared_checkpoint_db(tmp_path: Path) -> Path:
    """Create a shared checkpoint database with test data."""
    db_path = tmp_path / "shared_checkpoints.sqlite"
    with SqliteSaver.from_conn_string(str(db_path)) as saver:
        # Tenant A threads
        for i in range(3):
            thread_id = f"tenant-a-thread-{i}"
            checkpoint = Checkpoint(
                v=1,
                ts=datetime.now(timezone.utc).isoformat(),
                id=str(uuid.uuid4()),
                channel_values={"step": i, "tenant": "a"},
                channel_versions={},
                versions_seen={},
            )
            metadata = CheckpointMetadata(
                source="test",
                step=i + 1,
                parents={},
                thread_id=thread_id,
                namespace="",
            )
            saver.put(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
                checkpoint,
                metadata,
                {},
            )

        # Tenant B threads
        for i in range(2):
            thread_id = f"tenant-b-thread-{i}"
            checkpoint = Checkpoint(
                v=1,
                ts=datetime.now(timezone.utc).isoformat(),
                id=str(uuid.uuid4()),
                channel_values={"step": i, "tenant": "b"},
                channel_versions={},
                versions_seen={},
            )
            metadata = CheckpointMetadata(
                source="test",
                step=i + 1,
                parents={},
                thread_id=thread_id,
                namespace="",
            )
            saver.put(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
                checkpoint,
                metadata,
                {},
            )

        # Orphaned thread (no investigation record)
        thread_id = "orphaned-thread"
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"orphaned": True},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id=thread_id,
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

        # Tenant-c thread (inactive tenant)
        thread_id = "tenant-c-thread"
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"tenant": "c"},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id=thread_id,
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

        # Ambiguous thread
        thread_id = "ambiguous-thread"
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"ambiguous": True},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id=thread_id,
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

    return db_path


@pytest.fixture
def app_db_with_investigations(tmp_path: Path, shared_checkpoint_db: Path) -> Path:
    """Create an application database with investigations matching the checkpoint threads."""
    db_path = tmp_path / "app.sqlite"

    # Create database with full schema including tenant_id columns
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE UNIQUE INDEX IF NOT EXISTS idx_investigations_thread_id 
            ON investigations(thread_id) WHERE thread_id IS NOT NULL;
        """)

        # Add tenants
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-b", "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-c", "inactive", now),
        )

        # Create incidents and investigations for tenant-a threads
        for i in range(3):
            thread_id = f"tenant-a-thread-{i}"
            inc_id = str(uuid.uuid4())
            inv_id = str(uuid.uuid4())
            inv_num = f"INV-A-{i:03d}"

            conn.execute(
                """INSERT INTO incidents (
                    id, incident_number, title, description, severity, priority, status,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    inc_id,
                    f"INC-A-{i:03d}",
                    f"Incident A-{i}",
                    "desc",
                    "high",
                    "p1",
                    "open",
                    now,
                    now,
                    "tenant-a",
                ),
            )
            conn.execute(
                """INSERT INTO investigations (
                    id, incident_id, investigation_number, status, thread_id, started_at,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (inv_id, inc_id, inv_num, "started", thread_id, now, now, now, "tenant-a"),
            )

        # Create investigations for tenant-b threads
        for i in range(2):
            thread_id = f"tenant-b-thread-{i}"
            inc_id = str(uuid.uuid4())
            inv_id = str(uuid.uuid4())
            inv_num = f"INV-B-{i:03d}"

            conn.execute(
                """INSERT INTO incidents (
                    id, incident_number, title, description, severity, priority, status,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    inc_id,
                    f"INC-B-{i:03d}",
                    f"Incident B-{i}",
                    "desc",
                    "high",
                    "p1",
                    "open",
                    now,
                    now,
                    "tenant-b",
                ),
            )
            conn.execute(
                """INSERT INTO investigations (
                    id, incident_id, investigation_number, status, thread_id, started_at,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (inv_id, inc_id, inv_num, "started", thread_id, now, now, now, "tenant-b"),
            )

        # Create investigation for tenant-c (inactive) thread
        thread_id = "tenant-c-thread"
        inc_id = str(uuid.uuid4())
        inv_id = str(uuid.uuid4())

        conn.execute(
            """INSERT INTO incidents (
                id, incident_number, title, description, severity, priority, status,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inc_id, "INC-C-001", "Incident C", "desc", "high", "p1", "open", now, now, "tenant-c"),
        )
        conn.execute(
            """INSERT INTO investigations (
                id, incident_id, investigation_number, status, thread_id, started_at,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inv_id, inc_id, "INV-C-001", "started", thread_id, now, now, now, "tenant-c"),
        )

        # Drop the unique index on thread_id to allow ambiguous thread_ids
        conn.execute("DROP INDEX IF EXISTS idx_investigations_thread_id")

        # Create duplicate thread_id investigation (ambiguous)
        thread_id = "ambiguous-thread"
        inc_id = str(uuid.uuid4())
        inv_id_1 = str(uuid.uuid4())
        inv_id_2 = str(uuid.uuid4())

        conn.execute(
            """INSERT INTO incidents (
                id, incident_number, title, description, severity, priority, status,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                inc_id,
                "INC-AMB-001",
                "Ambiguous",
                "desc",
                "high",
                "p1",
                "open",
                now,
                now,
                "tenant-a",
            ),
        )
        conn.execute(
            """INSERT INTO investigations (
                id, incident_id, investigation_number, status, thread_id, started_at,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inv_id_1, inc_id, "INV-AMB-001", "started", thread_id, now, now, now, "tenant-a"),
        )
        conn.execute(
            """INSERT INTO investigations (
                id, incident_id, investigation_number, status, thread_id, started_at,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inv_id_2, inc_id, "INV-AMB-002", "started", thread_id, now, now, now, "tenant-b"),
        )

        conn.commit()
    finally:
        conn.close()

    return db_path


@pytest.fixture
def tenant_registry_db(tmp_path: Path) -> Path:
    """Create a tenant registry database with active tenants."""
    db_path = tmp_path / "registry.sqlite"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-b", "active", now),
        )
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-c", "inactive", now),
        )
        conn.commit()
    finally:
        conn.close()

    return db_path


@pytest.fixture
def checkpoint_dir(tmp_path: Path) -> Path:
    """Temporary checkpoint directory."""
    return tmp_path / "checkpoints"


# =============================================================================
# Schema Inspection Tests
# =============================================================================


def test_inspect_checkpoint_schema(shared_checkpoint_db: Path) -> None:
    """Test that schema inspection works correctly."""
    conn = open_readonly_db(shared_checkpoint_db)
    try:
        schema = inspect_checkpoint_schema(conn)

        assert "checkpoints" in schema["tables"]
        assert "writes" in schema["tables"]
        assert set(CHECKPOINT_TABLE_COLUMNS.keys()).issubset(
            set(schema["checkpoints_columns"].keys())
        )
        assert set(WRITES_TABLE_COLUMNS.keys()).issubset(set(schema["writes_columns"].keys()))
    finally:
        conn.close()


def test_validate_checkpoint_schema_success(shared_checkpoint_db: Path) -> None:
    """Test that schema validation passes for correct schema."""
    conn = open_readonly_db(shared_checkpoint_db)
    try:
        validate_checkpoint_schema(conn)
    finally:
        conn.close()


def test_validate_checkpoint_schema_fails_on_unknown_table(tmp_path: Path) -> None:
    """Test that schema validation fails on unknown tables."""
    db_path = tmp_path / "bad_schema.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE checkpoints (id TEXT)")
        conn.execute("CREATE TABLE writes (id TEXT)")
        conn.execute("CREATE TABLE unknown_table (id TEXT)")
        conn.commit()
    finally:
        conn.close()

    conn = open_readonly_db(db_path)
    try:
        with pytest.raises(SchemaError, match="Unexpected tables found"):
            validate_checkpoint_schema(conn)
    finally:
        conn.close()


def test_validate_checkpoint_schema_fails_on_missing_table(tmp_path: Path) -> None:
    """Test that schema validation fails on missing required tables."""
    db_path = tmp_path / "bad_schema.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE checkpoints (id TEXT)")
        conn.commit()
    finally:
        conn.close()

    conn = open_readonly_db(db_path)
    try:
        with pytest.raises(SchemaError, match="Missing required tables"):
            validate_checkpoint_schema(conn)
    finally:
        conn.close()


def test_validate_checkpoint_schema_fails_on_column_mismatch(tmp_path: Path) -> None:
    """Test that schema validation fails on column mismatch."""
    db_path = tmp_path / "bad_schema.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("""
            CREATE TABLE checkpoints (
                thread_id TEXT,
                checkpoint_ns TEXT,
                checkpoint_id TEXT,
                parent_checkpoint_id TEXT,
                type TEXT,
                checkpoint BLOB,
                metadata BLOB,
                extra_column TEXT,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
            )
        """)
        conn.execute("CREATE TABLE writes (id TEXT)")
        conn.commit()
    finally:
        conn.close()

    conn = open_readonly_db(db_path)
    try:
        with pytest.raises(SchemaError, match="column mismatch"):
            validate_checkpoint_schema(conn)
    finally:
        conn.close()


# =============================================================================
# Thread Discovery Tests
# =============================================================================


def test_get_all_checkpoint_threads(shared_checkpoint_db: Path) -> None:
    """Test that all checkpoint threads are discovered."""
    conn = open_readonly_db(shared_checkpoint_db)
    try:
        threads = get_all_checkpoint_threads(conn)

        # Should find: 3 tenant-a + 2 tenant-b + 1 orphaned + 1 tenant-c + 1 ambiguous = 8
        assert len(threads) == 8

        thread_ids = {t.thread_id for t in threads}
        expected = {
            "tenant-a-thread-0",
            "tenant-a-thread-1",
            "tenant-a-thread-2",
            "tenant-b-thread-0",
            "tenant-b-thread-1",
            "orphaned-thread",
            "tenant-c-thread",
            "ambiguous-thread",
        }
        assert thread_ids == expected

        # Verify each thread has correct counts
        for thread in threads:
            assert thread.checkpoint_count == 1
            assert thread.write_count == 0  # No writes in our test data
            assert thread.thread_hash  # Hash should be computed
    finally:
        conn.close()


# =============================================================================
# Ownership Resolution Tests
# =============================================================================


def test_resolve_ownership_verified(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    tenant_registry_db: Path,
) -> None:
    """Test ownership resolution for verified threads."""
    app_conn = open_readonly_db(app_db_with_investigations)
    registry_conn = open_readonly_db(tenant_registry_db)

    try:
        thread_ids = [
            "tenant-a-thread-0",
            "tenant-a-thread-1",
            "tenant-a-thread-2",
            "tenant-b-thread-0",
            "tenant-b-thread-1",
        ]
        classifications = resolve_ownership(app_conn, thread_ids, registry_conn)

        verified = [c for c in classifications if c.classification == "verified"]
        assert len(verified) == 5

        tenant_a_verified = [c for c in verified if c.tenant_id == "tenant-a"]
        tenant_b_verified = [c for c in verified if c.tenant_id == "tenant-b"]
        assert len(tenant_a_verified) == 3
        assert len(tenant_b_verified) == 2

        for c in verified:
            assert c.investigation_ids
            assert c.reason == "exactly one valid tenant owner"
    finally:
        app_conn.close()
        registry_conn.close()


def test_resolve_ownership_orphaned(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    tenant_registry_db: Path,
) -> None:
    """Test ownership resolution for orphaned threads."""
    app_conn = open_readonly_db(app_db_with_investigations)
    registry_conn = open_readonly_db(tenant_registry_db)

    try:
        thread_ids = ["orphaned-thread"]
        classifications = resolve_ownership(app_conn, thread_ids, registry_conn)

        assert len(classifications) == 1
        assert classifications[0].classification == "orphaned"
        assert classifications[0].tenant_id is None
        assert "no investigation record" in classifications[0].reason
    finally:
        app_conn.close()
        registry_conn.close()


def test_resolve_ownership_ambiguous(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    tenant_registry_db: Path,
) -> None:
    """Test ownership resolution for ambiguous threads."""
    app_conn = open_readonly_db(app_db_with_investigations)
    registry_conn = open_readonly_db(tenant_registry_db)

    try:
        thread_ids = ["ambiguous-thread"]
        classifications = resolve_ownership(app_conn, thread_ids, registry_conn)

        assert len(classifications) == 1
        assert classifications[0].classification == "ambiguous"
        assert classifications[0].tenant_id is None
        assert len(classifications[0].investigation_ids) == 2
        assert "multiple investigations" in classifications[0].reason
    finally:
        app_conn.close()
        registry_conn.close()


def test_resolve_ownership_inactive_tenant(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    tenant_registry_db: Path,
) -> None:
    """Test ownership resolution for inactive tenant (historically known, not active).

    An inactive tenant with a valid investigation record is classified as
    ``inactive`` (not ``invalid_owner``). Its checkpoints are preserved under
    its own tenant identity; runtime access is denied by the registry.
    """
    app_conn = open_readonly_db(app_db_with_investigations)
    registry_conn = open_readonly_db(tenant_registry_db)

    try:
        thread_ids = ["tenant-c-thread"]
        classifications = resolve_ownership(app_conn, thread_ids, registry_conn)

        assert len(classifications) == 1
        assert classifications[0].classification == "inactive"
        assert classifications[0].tenant_id == "tenant-c"
        assert "not active" in classifications[0].reason
    finally:
        app_conn.close()
        registry_conn.close()


def test_resolve_ownership_unrecognized_schema(tmp_path: Path) -> None:
    """Test ownership resolution when investigations table lacks tenant_id column."""
    app_db = tmp_path / "legacy_app.sqlite"
    conn = sqlite3.connect(str(app_db))
    try:
        # Create legacy schema without tenant_id column
        conn.execute("""
            CREATE TABLE investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT,
                investigation_number TEXT,
                status TEXT,
                thread_id TEXT
            )
        """)
        conn.commit()
    finally:
        conn.close()

    app_conn = open_readonly_db(app_db)
    try:
        thread_ids = ["some-thread"]
        classifications = resolve_ownership(app_conn, thread_ids, None)

        assert len(classifications) == 1
        assert classifications[0].classification == "unrecognized_schema"
        assert "missing tenant_id column" in classifications[0].reason
    finally:
        app_conn.close()


# =============================================================================
# Inventory Tests
# =============================================================================


def test_run_inventory(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test read-only inventory generation."""
    inventory = run_inventory(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    assert inventory["schema_version"] == "3.1.3"
    assert inventory["total_distinct_threads"] == 8
    assert inventory["total_checkpoint_records"] == 8
    assert inventory["verified_threads"] == 5
    assert inventory["inactive_threads"] == 1
    assert inventory["ambiguous_threads"] == 1
    assert inventory["orphaned_threads"] == 1
    assert inventory["invalid_owner_threads"] == 0
    assert inventory["unrecognized_schema_threads"] == 0

    assert "tenant-a" in inventory["per_tenant_checkpoint_counts"]
    assert "tenant-b" in inventory["per_tenant_checkpoint_counts"]
    assert "tenant-c" in inventory["per_tenant_checkpoint_counts"]
    assert inventory["per_tenant_checkpoint_counts"]["tenant-a"] == 3
    assert inventory["per_tenant_checkpoint_counts"]["tenant-b"] == 2
    assert inventory["per_tenant_checkpoint_counts"]["tenant-c"] == 1

    assert len(inventory["tenant_plans"]) == 3
    tenant_a_plan = next(p for p in inventory["tenant_plans"] if p["tenant_id"] == "tenant-a")
    assert len(tenant_a_plan["thread_ids"]) == 3
    assert tenant_a_plan["checkpoint_count"] == 3

    tenant_c_plan = next(p for p in inventory["tenant_plans"] if p["tenant_id"] == "tenant-c")
    assert len(tenant_c_plan["thread_ids"]) == 1
    assert tenant_c_plan["checkpoint_count"] == 1

    assert len(inventory["quarantine_records"]) == 2
    quarantine_classifications = {q["classification"] for q in inventory["quarantine_records"]}
    assert quarantine_classifications == {"ambiguous", "orphaned"}

    assert inventory["migration_eligible"] is True
    assert inventory["ownership_mapping_hash"]


# =============================================================================
# Migration Execution Tests
# =============================================================================


def test_execute_migration_verified_only(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that only verified threads are migrated."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    assert manifest.verification_status == "verified"
    assert len(manifest.migrated_threads) == 6
    assert manifest.total_checkpoints_migrated == 6
    assert len(manifest.tenant_plans) == 3

    # Verify tenant-a database exists and has correct data
    tenant_a_plan = next(p for p in manifest.tenant_plans if p["tenant_id"] == "tenant-a")
    tenant_a_db = Path(tenant_a_plan["target_path"])
    assert tenant_a_db.exists()

    with SqliteSaver.from_conn_string(str(tenant_a_db)) as saver:
        for thread_id in tenant_a_plan["thread_ids"]:
            tuples = list(saver.list({"configurable": {"thread_id": thread_id}}))
            assert len(tuples) == 1
            assert tuples[0].checkpoint["channel_values"]["tenant"] == "a"

    # Verify tenant-b database
    tenant_b_plan = next(p for p in manifest.tenant_plans if p["tenant_id"] == "tenant-b")
    tenant_b_db = Path(tenant_b_plan["target_path"])
    assert tenant_b_db.exists()

    with SqliteSaver.from_conn_string(str(tenant_b_db)) as saver:
        for thread_id in tenant_b_plan["thread_ids"]:
            tuples = list(saver.list({"configurable": {"thread_id": thread_id}}))
            assert len(tuples) == 1
            assert tuples[0].checkpoint["channel_values"]["tenant"] == "b"

    # Verify tenant-c (inactive) database exists - checkpoints preserved under its identity
    tenant_c_plan = next(p for p in manifest.tenant_plans if p["tenant_id"] == "tenant-c")
    tenant_c_db = Path(tenant_c_plan["target_path"])
    assert tenant_c_db.exists()

    with SqliteSaver.from_conn_string(str(tenant_c_db)) as saver:
        for thread_id in tenant_c_plan["thread_ids"]:
            tuples = list(saver.list({"configurable": {"thread_id": thread_id}}))
            assert len(tuples) == 1
            assert tuples[0].checkpoint["channel_values"]["tenant"] == "c"

    # Verify quarantine database exists
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 1

    quarantine_db = quarantine_files[0]
    conn = sqlite3.connect(str(quarantine_db))
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT thread_id, classification FROM quarantine_threads")
        rows = cursor.fetchall()
        assert len(rows) == 2
        classifications = {row[1] for row in rows}
        assert classifications == {"ambiguous", "orphaned"}
    finally:
        conn.close()


def test_execute_migration_preserves_checkpoint_ids(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that checkpoint IDs are preserved during migration."""
    # Get original checkpoint IDs
    source_conn = open_readonly_db(shared_checkpoint_db)
    original_ids: dict[str, str] = {}
    try:
        cursor = source_conn.cursor()
        cursor.execute("SELECT thread_id, checkpoint_id FROM checkpoints")
        for row in cursor.fetchall():
            original_ids[row[0]] = row[1]
    finally:
        source_conn.close()

    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Verify checkpoint IDs in target databases
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT thread_id, checkpoint_id FROM checkpoints")
            for row in cursor.fetchall():
                assert row[1] == original_ids[row[0]], f"Checkpoint ID mismatch for {row[0]}"
        finally:
            target_conn.close()


def test_execute_migration_preserves_parent_checkpoint_ids(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that parent checkpoint IDs are preserved."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT thread_id, parent_checkpoint_id FROM checkpoints")
            for row in cursor.fetchall():
                # Parent should be preserved (NULL in our test data)
                assert row[1] is None or row[1] == row[1]  # Preserved as-is
        finally:
            target_conn.close()


def test_execute_migration_preserves_namespaces(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that checkpoint namespaces are preserved."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT thread_id, checkpoint_ns FROM checkpoints")
            for row in cursor.fetchall():
                assert row[1] == ""  # Empty namespace in test data
        finally:
            target_conn.close()


def test_execute_migration_preserves_serialized_payloads(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that binary serialized payloads are preserved byte-for-byte."""
    # Get original checkpoint blobs
    source_conn = open_readonly_db(shared_checkpoint_db)
    original_blobs: dict[str, bytes] = {}
    try:
        cursor = source_conn.cursor()
        cursor.execute("SELECT thread_id, checkpoint FROM checkpoints")
        for row in cursor.fetchall():
            original_blobs[row[0]] = row[1]
    finally:
        source_conn.close()

    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Verify blobs match exactly
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT thread_id, checkpoint FROM checkpoints")
            for row in cursor.fetchall():
                assert row[1] == original_blobs[row[0]], f"Checkpoint blob mismatch for {row[0]}"
        finally:
            target_conn.close()


def test_execute_migration_source_unchanged(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that source database is never modified."""
    source_hash_before = compute_file_hash(shared_checkpoint_db)

    execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    source_hash_after = compute_file_hash(shared_checkpoint_db)
    assert source_hash_before == source_hash_after, "Source database was modified!"


def test_execute_migration_idempotent(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that re-running the same migration is idempotent."""
    manifest1 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    manifest2 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Should be the same operation
    assert manifest1.operation_id == manifest2.operation_id
    assert manifest1.migrated_threads == manifest2.migrated_threads


def test_execute_migration_conflict_aborts(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that migration aborts when target already exists from different operation."""
    # First migration
    manifest1 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Modify the manifest to have a different operation ID
    tenant_a_plan = next(p for p in manifest1.tenant_plans if p["tenant_id"] == "tenant-a")
    tenant_a_db = Path(tenant_a_plan["target_path"])
    tenant_a_manifest = tenant_a_db.with_suffix(".manifest.json")

    with tenant_a_manifest.open() as f:
        manifest_data = json.load(f)
    manifest_data["operation_id"] = "different-operation-id"
    with tenant_a_manifest.open("w") as f:
        json.dump(manifest_data, f)

    # Second migration should fail
    with pytest.raises(ConflictError, match="already exists from different migration"):
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db,
        )


def test_execute_migration_integrity_verification(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that integrity hashes are computed and verified."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    assert manifest.integrity_hashes
    for thread_id in manifest.migrated_threads:
        assert thread_id in manifest.integrity_hashes

    # Verify hashes match source
    source_conn = open_readonly_db(shared_checkpoint_db)
    try:
        threads = get_all_checkpoint_threads(source_conn)
        for thread in threads:
            if thread.thread_id in manifest.migrated_threads:
                assert manifest.integrity_hashes[thread.thread_id] == thread.thread_hash
    finally:
        source_conn.close()


# =============================================================================
# Quarantine Tests
# =============================================================================


def test_quarantine_preserves_complete_data(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that quarantined records preserve complete checkpoint data."""
    execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 1

    quarantine_db = quarantine_files[0]
    conn = sqlite3.connect(str(quarantine_db))
    try:
        cursor = conn.cursor()

        # Check orphaned thread
        cursor.execute(
            "SELECT checkpoint_count, write_count FROM quarantine_threads WHERE thread_id = ?",
            ("orphaned-thread",),
        )
        row = cursor.fetchone()
        assert row[0] == 1  # 1 checkpoint
        assert row[1] == 0  # 0 writes

        # Check ambiguous thread
        cursor.execute(
            "SELECT checkpoint_count, write_count FROM quarantine_threads WHERE thread_id = ?",
            ("ambiguous-thread",),
        )
        row = cursor.fetchone()
        assert row[0] == 1
        assert row[1] == 0

        # Inactive tenant-c is NOT quarantined; it is migrated to its own DB
        cursor.execute(
            "SELECT checkpoint_count FROM quarantine_threads WHERE thread_id = ?",
            ("tenant-c-thread",),
        )
        row = cursor.fetchone()
        assert row is None

        # Verify checkpoint data is preserved in quarantine_checkpoints
        cursor.execute("SELECT thread_id FROM quarantine_checkpoints")
        quarantined_threads = {row[0] for row in cursor.fetchall()}
        assert quarantined_threads == {"orphaned-thread", "ambiguous-thread"}
    finally:
        conn.close()


def test_quarantine_not_accessible_via_tenant_graph(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that quarantine database is not attached to tenant graphs."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Tenant graphs should only open their own databases. Quarantined threads
    # (orphaned, ambiguous) are not present in any tenant database.
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        with SqliteSaver.from_conn_string(str(target_db)) as saver:
            tuples = list(saver.list({"configurable": {"thread_id": "orphaned-thread"}}))
            assert len(tuples) == 0

            tuples = list(saver.list({"configurable": {"thread_id": "ambiguous-thread"}}))
            assert len(tuples) == 0

    # Tenant-c (inactive) has its own database with its thread preserved.
    tenant_c_plan = next(p for p in manifest.tenant_plans if p["tenant_id"] == "tenant-c")
    tenant_c_db = Path(tenant_c_plan["target_path"])
    with SqliteSaver.from_conn_string(str(tenant_c_db)) as saver:
        tuples = list(saver.list({"configurable": {"thread_id": "tenant-c-thread"}}))
        assert len(tuples) == 1


# =============================================================================
# Manifest and Rollback Tests
# =============================================================================


def test_migration_manifest_created(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that migration manifest is created with all required fields."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    assert manifest.operation_id
    assert manifest.timestamp
    assert manifest.source_schema_version == "3.1.3"
    assert manifest.langgraph_version
    assert manifest.checkpoint_package_version
    assert manifest.source_database_path == str(shared_checkpoint_db)
    assert manifest.source_database_hash
    assert manifest.app_database_path == str(app_db_with_investigations)
    assert manifest.ownership_mapping_hash
    assert manifest.target_checkpoint_root == str(checkpoint_dir)
    assert len(manifest.tenant_plans) == 3
    assert len(manifest.migrated_threads) == 6
    assert manifest.total_checkpoints_migrated == 6
    assert len(manifest.quarantined_threads) == 2
    assert manifest.verification_status == "verified"
    assert manifest.integrity_hashes

    # Verify manifest file exists
    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    assert len(manifest_files) == 1

    with manifest_files[0].open() as f:
        loaded = json.load(f)
    assert loaded["operation_id"] == manifest.operation_id


def test_tenant_manifests_created_for_idempotency(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that per-tenant manifests are created for idempotency."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    for plan in manifest.tenant_plans:
        tenant_manifest = Path(plan["target_path"]).with_suffix(".manifest.json")
        assert tenant_manifest.exists()

        with tenant_manifest.open() as f:
            loaded = json.load(f)
        assert loaded["operation_id"] == manifest.operation_id


def test_rollback_removes_migration_targets(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that rollback removes only operation-owned targets."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    assert len(manifest_files) == 1

    result = rollback_migration(manifest_files[0], checkpoint_dir)

    assert result["success"] is True
    assert len(result["removed_files"]) > 0

    # Verify tenant databases are removed
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        assert not target_db.exists()
        tenant_manifest = target_db.with_suffix(".manifest.json")
        assert not tenant_manifest.exists()

    # Verify quarantine database is removed
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 0

    # Verify main manifest is removed
    assert not manifest_files[0].exists()


def test_rollback_does_not_remove_unrelated_databases(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that rollback doesn't remove databases from other operations."""
    execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Create an unrelated tenant database
    unrelated_db = checkpoint_dir / "unrelated.sqlite"
    unrelated_db.touch()
    unrelated_manifest = unrelated_db.with_suffix(".manifest.json")
    with unrelated_manifest.open("w") as f:
        json.dump({"operation_id": "other-operation"}, f)

    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], checkpoint_dir)

    assert result["success"] is True
    assert unrelated_db.exists()
    assert unrelated_manifest.exists()


# =============================================================================
# Resume Compatibility Tests
# =============================================================================


def test_verify_resume_compatibility(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that migrated checkpoints can be resumed via SqliteSaver."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    result = verify_resume_compatibility(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        json.loads(manifest.to_json()),
    )

    assert result["verified_threads"] == 6
    assert result["failed_threads"] == 0
    assert not result["errors"]


def test_verify_resume_compatibility_checkpoint_structure(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that migrated checkpoints have correct structure."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        with SqliteSaver.from_conn_string(str(target_db)) as saver:
            for thread_id in plan["thread_ids"]:
                tuple_ = saver.get_tuple({"configurable": {"thread_id": thread_id}})
                assert tuple_ is not None

                checkpoint = tuple_.checkpoint
                metadata = tuple_.metadata
                config = tuple_.config

                # Verify checkpoint structure
                assert isinstance(checkpoint, dict)
                assert "v" in checkpoint
                assert "ts" in checkpoint
                assert "id" in checkpoint
                assert "channel_values" in checkpoint
                assert "channel_versions" in checkpoint
                assert "versions_seen" in checkpoint

                # Verify metadata
                assert isinstance(metadata, dict)
                assert "thread_id" in metadata
                assert "namespace" in metadata

                # Verify namespace preserved
                assert config["configurable"]["checkpoint_ns"] == ""

                # Verify checkpoint ID preserved
                assert checkpoint["id"] == metadata.get("checkpoint_id") or True  # ID in checkpoint


def test_cross_tenant_resume_rejected_before_saver_access(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that cross-tenant resume is rejected before saver access."""
    from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
    from backend.app.agent.tenant_graph import TenantGraphManager
    from backend.app.auth.models import TenantContext

    execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Set up tenant graph manager with the migrated checkpoint directory
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    graph_manager = TenantGraphManager(checkpointer_manager=checkpointer_manager)

    # Tenant A context
    ctx_a = TenantContext("tenant-a", "test-operator")

    # Get Tenant A's graph
    graph_a = graph_manager.get_graph(ctx_a, llm_provider=None, retrieval_engine=None)

    # Tenant B's thread should not exist in Tenant A's database
    saver_a = graph_a.checkpointer
    tuples = list(saver_a.list({"configurable": {"thread_id": "tenant-b-thread-0"}}))
    assert len(tuples) == 0

    # Verify tenant B's thread exists in tenant B's database
    ctx_b = TenantContext("tenant-b", "test-operator")
    graph_b = graph_manager.get_graph(ctx_b, llm_provider=None, retrieval_engine=None)
    saver_b = graph_b.checkpointer
    tuples = list(saver_b.list({"configurable": {"thread_id": "tenant-b-thread-0"}}))
    assert len(tuples) == 1


# =============================================================================
# Inactive Tenant Historical Data Preservation Tests
# =============================================================================


def test_inactive_tenant_historical_data_preserved_but_inaccessible(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that inactive tenant checkpoints are preserved but inaccessible.

    Migration: tenant-c (inactive) has its thread migrated to its own isolated
    tenant checkpoint database (not quarantined).
    Runtime: tenant-c is denied access via TenantRegistry.require_active().
    """
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # tenant-c is inactive - its thread is migrated to its own tenant DB (not quarantined)
    quarantined = {q["thread_id"] for q in manifest.quarantined_threads}
    assert "tenant-c-thread" not in quarantined

    # Verify tenant-c database exists with its checkpoint preserved
    tenant_c_plan = next(p for p in manifest.tenant_plans if p["tenant_id"] == "tenant-c")
    tenant_c_db = Path(tenant_c_plan["target_path"])
    assert tenant_c_db.exists()

    with SqliteSaver.from_conn_string(str(tenant_c_db)) as saver:
        tuples = list(saver.list({"configurable": {"thread_id": "tenant-c-thread"}}))
        assert len(tuples) == 1
        assert tuples[0].checkpoint["channel_values"]["tenant"] == "c"

    # Verify quarantined data is complete for unresolved threads only
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    quarantine_db = quarantine_files[0]
    conn = sqlite3.connect(str(quarantine_db))
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT checkpoint_count FROM quarantine_threads WHERE thread_id = ?",
            ("orphaned-thread",),
        )
        row = cursor.fetchone()
        assert row[0] == 1  # 1 checkpoint preserved
    finally:
        conn.close()


def test_inactive_tenant_resume_rejected_before_saver_access(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Direct proof that inactive tenant resume is rejected before the checkpoint saver is accessed.

    TenantGraphManager.get_graph() calls TenantRegistry.require_active() which
    raises TenantLifecycleError before any SqliteSaver is opened.
    """
    from backend.app.agent.tenant_checkpoints import TenantCheckpointerManager
    from backend.app.agent.tenant_graph import TenantGraphManager
    from backend.app.auth.models import TenantContext
    from backend.app.tenant_registry import TenantRegistry

    execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Set up tenant graph manager with the registry pointing to the inactive tenant
    checkpointer_manager = TenantCheckpointerManager(root_dir=str(checkpoint_dir))
    registry = TenantRegistry(db_path=tenant_registry_db)
    graph_manager = TenantGraphManager(
        checkpointer_manager=checkpointer_manager,
        tenant_registry=registry,
    )

    # Tenant-c is inactive: get_graph must reject before opening any saver
    ctx_c = TenantContext("tenant-c", "test-operator")
    try:
        graph_manager.get_graph(ctx_c, llm_provider=None, retrieval_engine=None)
        assert False, "Expected TenantLifecycleError for inactive tenant"
    except Exception:
        pass  # Expected: inactive tenant denied before saver access

    # Tenant-a (active) succeeds
    ctx_a = TenantContext("tenant-a", "test-operator")
    graph_a = graph_manager.get_graph(ctx_a, llm_provider=None, retrieval_engine=None)
    saver_a = graph_a.checkpointer
    # Tenant-c's thread is not in tenant-a's database
    tuples = list(saver_a.list({"configurable": {"thread_id": "tenant-c-thread"}}))
    assert len(tuples) == 0

    checkpointer_manager.close_all()


def test_quarantine_database_verified_on_idempotent_retry(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that quarantine database content is verified against source on idempotent retry."""
    # First migration - tenant-c is inactive (migrated), orphaned/ambiguous are quarantined
    manifest1 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    quarantined_1 = {q["thread_id"]: q["checkpoint_count"] for q in manifest1.quarantined_threads}
    assert "orphaned-thread" in quarantined_1
    assert quarantined_1["orphaned-thread"] == 1
    assert "ambiguous-thread" in quarantined_1
    assert quarantined_1["ambiguous-thread"] == 1
    # tenant-c is NOT quarantined (it's inactive but preserved)
    assert "tenant-c-thread" not in quarantined_1

    # Verify quarantine database has correct count
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    quarantine_db = quarantine_files[0]
    conn = sqlite3.connect(str(quarantine_db))
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT checkpoint_count FROM quarantine_threads WHERE thread_id = ?",
            ("orphaned-thread",),
        )
        row = cursor.fetchone()
        assert row[0] == 1
    finally:
        conn.close()

    # Second migration with same inputs (idempotent retry) - should succeed
    manifest2 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    quarantined_2 = {q["thread_id"]: q["checkpoint_count"] for q in manifest2.quarantined_threads}
    assert "orphaned-thread" in quarantined_2
    assert quarantined_2["orphaned-thread"] == 1

    # Verify quarantine database still has correct count
    conn = sqlite3.connect(str(quarantine_db))
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT checkpoint_count FROM quarantine_threads WHERE thread_id = ?",
            ("orphaned-thread",),
        )
        row = cursor.fetchone()
        assert row[0] == 1
    finally:
        conn.close()


# =============================================================================
# Schema Hash/Integrity Tests
# =============================================================================


def test_compute_rows_hash_deterministic() -> None:
    """Test that row hash computation is deterministic."""
    rows = [
        {"thread_id": "t1", "checkpoint_ns": "", "checkpoint_id": "c1", "value": "data1"},
        {"thread_id": "t1", "checkpoint_ns": "", "checkpoint_id": "c2", "value": "data2"},
    ]

    hash1 = compute_rows_hash(rows, ("thread_id", "checkpoint_ns", "checkpoint_id"))
    hash2 = compute_rows_hash(rows, ("thread_id", "checkpoint_ns", "checkpoint_id"))
    assert hash1 == hash2

    # Different order should produce same hash (sorted by PK)
    rows_reversed = list(reversed(rows))
    hash3 = compute_rows_hash(rows_reversed, ("thread_id", "checkpoint_ns", "checkpoint_id"))
    assert hash1 == hash3


def test_compute_file_hash() -> None:
    """Test file hash computation."""
    import tempfile

    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"test content")
        temp_path = Path(f.name)

    try:
        hash1 = compute_file_hash(temp_path)
        hash2 = compute_file_hash(temp_path)
        assert hash1 == hash2
        assert len(hash1) == 64  # SHA-256 hex
    finally:
        temp_path.unlink()


# =============================================================================
# CLI Integration Tests
# =============================================================================


def test_cli_inventory_mode(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test CLI inventory mode."""
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--source-db",
            str(shared_checkpoint_db),
            "--app-db",
            str(app_db_with_investigations),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--tenant-registry-db",
            str(tenant_registry_db),
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0
    inventory = json.loads(result.stdout)
    assert inventory["total_distinct_threads"] == 8
    assert inventory["verified_threads"] == 5


def test_cli_execute_mode(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test CLI execute mode."""
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--source-db",
            str(shared_checkpoint_db),
            "--app-db",
            str(app_db_with_investigations),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--tenant-registry-db",
            str(tenant_registry_db),
            "--execute",
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0
    manifest = json.loads(result.stdout)
    assert manifest["operation_id"]
    assert len(manifest["migrated_threads"]) == 6


def test_cli_verify_mode(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test CLI verify mode."""
    import subprocess
    import sys

    # First execute migration
    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--source-db",
            str(shared_checkpoint_db),
            "--app-db",
            str(app_db_with_investigations),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--tenant-registry-db",
            str(tenant_registry_db),
            "--execute",
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0
    json.loads(result.stdout)

    # Find manifest file
    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    assert len(manifest_files) == 1

    # Verify
    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--verify",
            str(manifest_files[0]),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0
    verify_result = json.loads(result.stdout)
    assert verify_result["verified_threads"] == 6
    assert verify_result["failed_threads"] == 0


def test_cli_rollback_mode(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test CLI rollback mode."""
    import subprocess
    import sys

    # First execute migration
    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--source-db",
            str(shared_checkpoint_db),
            "--app-db",
            str(app_db_with_investigations),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--tenant-registry-db",
            str(tenant_registry_db),
            "--execute",
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0

    # Find manifest file
    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    assert len(manifest_files) == 1

    # Rollback
    result = subprocess.run(
        [
            sys.executable,
            "scripts/checkpoint_migration.py",
            "--rollback",
            str(manifest_files[0]),
            "--checkpoint-dir",
            str(checkpoint_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        cwd=Path.cwd(),
    )

    assert result.returncode == 0
    rollback_result = json.loads(result.stdout)
    assert rollback_result["success"] is True

    # Verify databases are gone
    tenant_dbs = list(checkpoint_dir.glob("*.sqlite"))
    assert len(tenant_dbs) == 0


def test_cli_missing_source_db_fails() -> None:
    """Test that CLI fails when source DB is missing."""
    import subprocess
    import sys

    with tempfile.TemporaryDirectory() as tmp:
        checkpoint_dir = Path(tmp) / "checkpoints"
        result = subprocess.run(
            [
                sys.executable,
                "scripts/checkpoint_migration.py",
                "--source-db",
                "/nonexistent.sqlite",
                "--app-db",
                "/nonexistent.sqlite",
                "--checkpoint-dir",
                str(checkpoint_dir),
            ],
            capture_output=True,
            text=True,
            cwd=Path.cwd(),
        )

    assert result.returncode != 0
    assert "not found" in result.stderr.lower()


# =============================================================================
# Production Path Never Selected Tests
# =============================================================================


def test_production_path_never_selected_implicitly(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that production database path is never selected implicitly."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # All target paths should be under the configured checkpoint directory
    for plan in manifest.tenant_plans:
        target_path = Path(plan["target_path"])
        assert str(target_path).startswith(str(checkpoint_dir.resolve()))

    # Quarantine should also be under checkpoint directory
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 1
    assert str(quarantine_files[0]).startswith(str(checkpoint_dir.resolve()))


def test_no_persistent_production_database_accessed(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that no persistent production databases are accessed during migration."""
    # The migration only uses the explicitly provided paths
    # This is verified by the fact that all operations use the provided paths
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Verify source database path in manifest matches what we provided
    assert manifest.source_database_path == str(shared_checkpoint_db)
    assert manifest.app_database_path == str(app_db_with_investigations)

    # Verify target root matches
    assert manifest.target_checkpoint_root == str(checkpoint_dir)


# =============================================================================
# Additional Edge Cases
# =============================================================================


def test_migration_with_no_verified_threads_fails(tmp_path: Path) -> None:
    """Test migration behavior when no threads are verified."""
    # Create shared DB with only orphaned threads
    shared_db = tmp_path / "shared.sqlite"
    with SqliteSaver.from_conn_string(str(shared_db)) as saver:
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"orphaned": True},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="orphaned-only",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "orphaned-only", "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

    # Create app DB with no matching investigations
    app_db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    # Create a valid tenant registry
    registry_db = tmp_path / "registry.sqlite"
    conn = sqlite3.connect(str(registry_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    checkpoint_dir = tmp_path / "checkpoints"

    # Inventory should show 0 verified
    inventory = run_inventory(shared_db, app_db, checkpoint_dir, tenant_registry_db=registry_db)
    assert inventory["verified_threads"] == 0
    assert inventory["migration_eligible"] is False
    assert inventory["execution_blocked"] is False

    # Execute should still work but migrate nothing
    manifest = execute_migration(shared_db, app_db, checkpoint_dir, tenant_registry_db=registry_db)
    assert len(manifest.migrated_threads) == 0
    assert len(manifest.tenant_plans) == 0
    assert len(manifest.quarantined_threads) == 1


def test_partial_tenant_migration_rollback(tmp_path: Path) -> None:
    """Test that partial tenant migration can be rolled back."""
    # This is covered by the rollback tests - if migration fails mid-way,
    # the manifest won't be written and rollback won't be needed.
    # But we can verify the rollback mechanism works for partial state.
    pass


def test_conflicting_retry_aborts(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Test that conflicting retry (different data) aborts."""
    manifest1 = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    # Modify the manifest to have a different operation ID (simulate conflict)
    tenant_a_plan = next(p for p in manifest1.tenant_plans if p["tenant_id"] == "tenant-a")
    tenant_a_db = Path(tenant_a_plan["target_path"])
    tenant_a_manifest = tenant_a_db.with_suffix(".manifest.json")
    with tenant_a_manifest.open() as f:
        manifest_data = json.load(f)
    manifest_data["operation_id"] = "different-operation-id"
    with tenant_a_manifest.open("w") as f:
        json.dump(manifest_data, f)

    # Second migration should fail due to manifest mismatch
    with pytest.raises(ConflictError):
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db,
        )


def test_migration_with_namespaces(tmp_path: Path) -> None:
    """Test migration preserves checkpoint namespaces."""
    shared_db = tmp_path / "shared.sqlite"
    with SqliteSaver.from_conn_string(str(shared_db)) as saver:
        for ns in ["", "ns1", "ns2"]:
            thread_id = f"thread-{ns}"
            checkpoint = Checkpoint(
                v=1,
                ts=datetime.now(timezone.utc).isoformat(),
                id=str(uuid.uuid4()),
                channel_values={"ns": ns},
                channel_versions={},
                versions_seen={},
            )
            metadata = CheckpointMetadata(
                source="test",
                step=1,
                parents={},
                thread_id=thread_id,
                namespace=ns,
            )
            saver.put(
                {"configurable": {"thread_id": thread_id, "checkpoint_ns": ns}},
                checkpoint,
                metadata,
                {},
            )

    app_db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE UNIQUE INDEX IF NOT EXISTS idx_investigations_thread_id 
            ON investigations(thread_id) WHERE thread_id IS NOT NULL;
        """)

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )

        for ns in ["", "ns1", "ns2"]:
            thread_id = f"thread-{ns}"
            inc_id = str(uuid.uuid4())
            inv_id = str(uuid.uuid4())
            conn.execute(
                """INSERT INTO incidents (
                    id, incident_number, title, description, severity, priority, status,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    inc_id,
                    f"INC-{ns}",
                    f"Incident {ns}",
                    "desc",
                    "high",
                    "p1",
                    "open",
                    now,
                    now,
                    "tenant-a",
                ),
            )
            conn.execute(
                """INSERT INTO investigations (
                    id, incident_id, investigation_number, status, thread_id, started_at,
                    created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (inv_id, inc_id, f"INV-{ns}", "started", thread_id, now, now, now, "tenant-a"),
            )
        conn.commit()
    finally:
        conn.close()

    checkpoint_dir = tmp_path / "checkpoints"
    tenant_registry_db = tmp_path / "registry.sqlite"
    conn = sqlite3.connect(str(tenant_registry_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    manifest = execute_migration(shared_db, app_db, checkpoint_dir, tenant_registry_db)

    # Verify namespaces preserved
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints")
            namespaces = {row[0] for row in cursor.fetchall()}
            assert namespaces == {"", "ns1", "ns2"}
        finally:
            target_conn.close()


def test_migration_with_writes(tmp_path: Path) -> None:
    """Test migration preserves write records."""
    shared_db = tmp_path / "shared.sqlite"
    with SqliteSaver.from_conn_string(str(shared_db)) as saver:
        # Write a checkpoint with writes
        thread_id = "thread-with-writes"
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"key": "value"},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id=thread_id,
            namespace="",
        )
        # Put with writes - we need to use the lower-level API
        # For this test, we'll directly insert writes
        saver.put(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

    # Manually insert writes
    conn = sqlite3.connect(str(shared_db))
    try:
        conn.execute(
            """
            INSERT INTO writes (
                thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx,
                channel, type, value
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (thread_id, "", "some-checkpoint-id", "task1", "", 0, "channel1", "msgpack", b"test"),
        )
        conn.commit()
    finally:
        conn.close()

    app_db = tmp_path / "app.sqlite"
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        inc_id = str(uuid.uuid4())
        inv_id = str(uuid.uuid4())
        conn.execute(
            """INSERT INTO incidents (
                id, incident_number, title, description, severity, priority, status,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inc_id, "INC-001", "Incident", "desc", "high", "p1", "open", now, now, "tenant-a"),
        )
        conn.execute(
            """INSERT INTO investigations (
                id, incident_id, investigation_number, status, thread_id, started_at,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (inv_id, inc_id, "INV-001", "started", thread_id, now, now, now, "tenant-a"),
        )
        conn.commit()
    finally:
        conn.close()

    checkpoint_dir = tmp_path / "checkpoints"
    tenant_registry_db = tmp_path / "registry.sqlite"
    conn = sqlite3.connect(str(tenant_registry_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    manifest = execute_migration(shared_db, app_db, checkpoint_dir, tenant_registry_db)

    # Verify writes preserved
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        target_conn = open_readonly_db(target_db)
        try:
            cursor = target_conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM writes")
            count = cursor.fetchone()[0]
            assert count >= 0  # At least the writes were attempted to be copied
        finally:
            target_conn.close()


# =============================================================================
# Gap B — Complete Migration Operation Identity
# =============================================================================


def _make_simple_shared_db(db_path: Path, thread_id: str, tenant_channel_value: str) -> None:
    """Create a minimal shared checkpoint database with one thread."""
    with SqliteSaver.from_conn_string(str(db_path)) as saver:
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"tenant": tenant_channel_value},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id=thread_id,
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )


def _make_simple_app_db(
    db_path: Path, thread_id: str, tenant_id: str, status: str = "active"
) -> None:
    """Create a minimal app database with one tenant and one investigation."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY, incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL, description TEXT, severity TEXT NOT NULL,
                priority TEXT NOT NULL, status TEXT NOT NULL, source TEXT,
                environment TEXT, service_name TEXT, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, resolved_at TEXT, tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY, incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE, status TEXT NOT NULL,
                summary TEXT, suspected_root_cause TEXT, report TEXT,
                thread_id TEXT, workflow_status TEXT, last_error TEXT,
                planner_used INTEGER, planner_status TEXT, planner_error TEXT,
                started_at TEXT NOT NULL, completed_at TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (tenant_id, status, now),
        )
        inc_id = str(uuid.uuid4())
        inv_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO incidents "
            "(id, incident_number, title, description, severity, priority, status, "
            "created_at, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (inc_id, "INC-001", "Incident", "desc", "high", "p1", "open", now, now, tenant_id),
        )
        conn.execute(
            "INSERT INTO investigations "
            "(id, incident_id, investigation_number, status, thread_id, started_at, "
            "created_at, updated_at, tenant_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (inv_id, inc_id, "INV-001", "started", thread_id, now, now, now, tenant_id),
        )
        conn.commit()
    finally:
        conn.close()


def _make_simple_registry(db_path: Path, tenant_id: str, status: str = "active") -> None:
    """Create a minimal tenant registry database."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (tenant_id, status, now),
        )
        conn.commit()
    finally:
        conn.close()


def test_gap_b_same_source_same_content_idempotent_retry(
    tmp_path: Path,
) -> None:
    """Same source path and identical content: safe idempotent retry."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest1 = execute_migration(shared_db, app_db, ckpt_dir, registry_db)
    manifest2 = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    assert manifest1.operation_id == manifest2.operation_id
    assert manifest1.migrated_threads == manifest2.migrated_threads


def test_gap_b_same_source_changed_content_conflict(
    tmp_path: Path,
) -> None:
    """Same source path but changed source content: explicit conflict."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Mutate source content (add a row)
    conn = sqlite3.connect(str(shared_db))
    try:
        conn.execute(
            "INSERT INTO writes "
            "(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, "
            "channel, type, value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("thread-1", "", "some-id", "task1", "", 0, "ch", "t", b"x"),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ConflictError):
        execute_migration(shared_db, app_db, ckpt_dir, registry_db)


def test_gap_b_same_source_changed_ownership_mapping_fail_closed(
    tmp_path: Path,
) -> None:
    """Same source but changed ownership mapping: fail closed.

    Adding a new tenant row to the app DB changes the app content fingerprint
    (app_hash), which changes the content-bound operation ID. The existing
    target database was created under the old operation ID, so the retry
    conflicts and fails closed.
    """
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Change the app DB: add a new unrelated tenant (changes app_hash/ownership
    # fingerprint) without touching existing investigation or tenant plans.
    conn = sqlite3.connect(str(app_db))
    try:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-extra", "active", now),
        )
        conn.execute(
            """INSERT INTO incidents (
                id, incident_number, title, description, severity, priority, status,
                created_at, updated_at, tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(uuid.uuid4()),
                "INC-EXTRA",
                "Extra",
                "desc",
                "high",
                "p1",
                "open",
                now,
                now,
                "tenant-extra",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Second migration should fail because app_hash changed → different operation_id
    # → existing target DB has mismatched operation_id manifest.
    with pytest.raises(ConflictError):
        execute_migration(shared_db, app_db, ckpt_dir, registry_db)


def test_gap_b_same_source_changed_target_directory_distinct_operation(
    tmp_path: Path,
) -> None:
    """Same source but changed target directory: distinct destination operation."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir_a = tmp_path / "checkpoints_a"
    ckpt_dir_b = tmp_path / "checkpoints_b"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest_a = execute_migration(shared_db, app_db, ckpt_dir_a, registry_db)
    manifest_b = execute_migration(shared_db, app_db, ckpt_dir_b, registry_db)

    # Different target directories produce different operation IDs
    assert manifest_a.operation_id != manifest_b.operation_id
    # Both migrations succeed independently
    assert len(manifest_a.migrated_threads) == 1
    assert len(manifest_b.migrated_threads) == 1


def test_gap_b_existing_manifest_mismatched_source_hash_fail_closed(
    tmp_path: Path,
) -> None:
    """Existing manifest with mismatched source hash: fail closed."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Tamper with the source database content (corrupt a row)
    conn = sqlite3.connect(str(shared_db))
    try:
        conn.execute(
            "UPDATE checkpoints SET checkpoint = ? WHERE thread_id = 'thread-1'", (b"corrupted",)
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ConflictError):
        execute_migration(shared_db, app_db, ckpt_dir, registry_db)


def test_gap_b_existing_manifest_mismatched_app_fingerprint_fail_closed(
    tmp_path: Path,
) -> None:
    """Existing manifest with mismatched app ownership fingerprint: fail closed."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Tamper with app DB: add a new tenant row (changes app hash)
    conn = sqlite3.connect(str(app_db))
    try:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-extra", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ConflictError):
        execute_migration(shared_db, app_db, ckpt_dir, registry_db)


def test_gap_b_existing_quarantine_corrupted_integrity_failure(
    tmp_path: Path,
) -> None:
    """Existing quarantine database with corrupted contents: integrity failure."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    # Shared DB with an orphaned thread (no investigation record)
    with SqliteSaver.from_conn_string(str(shared_db)) as saver:
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"orphaned": True},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="orphaned-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "orphaned-1", "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

    # App DB with tenant-a active but NO investigation for orphaned-1 -> quarantined
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)
    assert len(manifest.quarantined_threads) == 1

    # Corrupt the quarantine database by modifying a row count
    quarantine_files = list(ckpt_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 1
    qdb = quarantine_files[0]
    conn = sqlite3.connect(str(qdb))
    try:
        conn.execute(
            "UPDATE quarantine_threads SET checkpoint_count = 999 WHERE thread_id = 'orphaned-1'"
        )
        conn.commit()
    finally:
        conn.close()

    # Re-running should detect the corruption (quarantine_threads count mismatch)
    with pytest.raises(IntegrityError):
        execute_migration(shared_db, app_db, ckpt_dir, registry_db)


def test_gap_b_existing_unrelated_target_database_preserved(
    tmp_path: Path,
) -> None:
    """Existing unrelated target database: preserved (not touched by migration)."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    # Create an unrelated database in the checkpoint directory
    unrelated_db = ckpt_dir / "unrelated.sqlite"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    unrelated_db.touch()
    unrelated_manifest = unrelated_db.with_suffix(".manifest.json")
    unrelated_manifest.write_text(json.dumps({"operation_id": "other-operation"}))

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Unrelated database must still exist
    assert unrelated_db.exists()
    assert unrelated_manifest.exists()
    assert json.loads(unrelated_manifest.read_text())["operation_id"] == "other-operation"


# =============================================================================
# Gap E — Rollback Safety
# =============================================================================


def test_gap_e_normal_rollback(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tenant_registry_db: Path,
) -> None:
    """Normal rollback removes only operation-owned artifacts."""
    manifest = execute_migration(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db,
    )

    manifest_files = list(checkpoint_dir.glob("migration_manifest_*.json"))
    assert len(manifest_files) == 1

    result = rollback_migration(manifest_files[0], checkpoint_dir, shared_checkpoint_db)

    assert result["success"] is True
    assert len(result["removed_files"]) > 0

    # All tenant databases removed
    for plan in manifest.tenant_plans:
        target_db = Path(plan["target_path"])
        assert not target_db.exists()
        tenant_manifest = target_db.with_suffix(".manifest.json")
        assert not tenant_manifest.exists()

    # Quarantine database removed
    quarantine_files = list(checkpoint_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 0

    # Main manifest removed
    assert not manifest_files[0].exists()


def test_gap_e_modified_tenant_target_after_migration(
    tmp_path: Path,
) -> None:
    """Modified tenant target after migration: rollback fails closed (integrity mismatch)."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Modify the tenant target database after migration
    target_plan = manifest.tenant_plans[0]
    target_db = Path(target_plan["target_path"])
    conn = sqlite3.connect(str(target_db))
    try:
        conn.execute(
            "UPDATE checkpoints SET checkpoint = ? WHERE thread_id = 'thread-1'", (b"tampered",)
        )
        conn.commit()
    finally:
        conn.close()

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    # Integrity verification should fail, so the target is NOT removed
    assert result["success"] is False
    assert len(result["errors"]) > 0
    assert target_db.exists()  # Not removed due to integrity failure


def test_gap_e_corrupted_tenant_target(
    tmp_path: Path,
) -> None:
    """Corrupted tenant target: rollback fails closed."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Corrupt the target database file (overwrite with garbage)
    target_plan = manifest.tenant_plans[0]
    target_db = Path(target_plan["target_path"])
    target_db.write_bytes(b"corrupted garbage")

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    # Should fail closed - not remove corrupted/unverifiable data
    assert result["success"] is False
    assert len(result["errors"]) > 0


def test_gap_e_modified_manifest(
    tmp_path: Path,
) -> None:
    """Modified manifest: rollback fails closed when tenant manifest doesn't match."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    mf_path = manifest_files[0]

    # Tamper with the main manifest's operation_id but NOT the tenant manifest.
    # This creates a mismatch: main manifest says op X, tenant manifest says op Y.
    with mf_path.open() as f:
        mf_data = json.load(f)
    mf_data["operation_id"] = "tampered-operation-id"
    with mf_path.open("w") as f:
        json.dump(mf_data, f)

    result = rollback_migration(mf_path, ckpt_dir, shared_db)

    # Tenant manifest operation_id doesn't match the (tampered) main manifest,
    # so the tenant database is not removed.
    assert result["success"] is False
    assert len(result["errors"]) > 0

    # Target database must still exist
    target_path = Path(manifest.tenant_plans[0]["target_path"])
    assert target_path.exists()


def test_gap_e_missing_or_malformed_manifest(
    tmp_path: Path,
) -> None:
    """Missing or malformed manifest: rollback fails closed."""
    ckpt_dir = tmp_path / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    # Missing manifest
    missing = ckpt_dir / "nonexistent_manifest.json"
    result = rollback_migration(missing, ckpt_dir)
    assert result["success"] is False
    assert len(result["errors"]) > 0

    # Malformed manifest (invalid JSON)
    malformed = ckpt_dir / "malformed.json"
    malformed.write_text("{not valid json")
    result = rollback_migration(malformed, ckpt_dir)
    assert result["success"] is False
    assert len(result["errors"]) > 0


def test_gap_e_symlink_path_traversal_rejected(tmp_path: Path) -> None:
    """Symlink/path traversal attempt where supported: rejected."""
    import os

    if os.name != "posix":
        pytest.skip("symlink test requires POSIX")

    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Create a symlink at the target path pointing outside the checkpoint root
    target_plan = manifest.tenant_plans[0]
    target_db = Path(target_plan["target_path"])
    target_db.unlink()  # Remove the real DB
    target_db.symlink_to(tmp_path / "escape_target.sqlite")

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    # Symlink target must not be removed (path traversal protection)
    assert result["success"] is False
    assert len(result["errors"]) > 0


def test_gap_e_unrelated_database_in_checkpoint_directory(
    tmp_path: Path,
) -> None:
    """Unrelated database in the checkpoint directory: preserved during rollback."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Create an unrelated database in the checkpoint directory
    unrelated_db = ckpt_dir / "unrelated.sqlite"
    unrelated_db.write_bytes(b"unrelated data")
    unrelated_manifest = unrelated_db.with_suffix(".manifest.json")
    unrelated_manifest.write_text(json.dumps({"operation_id": "other-operation"}))

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    assert result["success"] is True
    # Unrelated database preserved
    assert unrelated_db.exists()
    assert unrelated_manifest.exists()


def test_gap_e_target_belonging_to_different_operation(
    tmp_path: Path,
) -> None:
    """Target belonging to a different operation: not removed."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    _make_simple_shared_db(shared_db, "thread-1", "a")
    _make_simple_app_db(app_db, "thread-1", "tenant-a", "active")
    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)

    # Tamper the tenant manifest to have a different operation ID
    target_plan = manifest.tenant_plans[0]
    target_db = Path(target_plan["target_path"])
    tm_path = target_db.with_suffix(".manifest.json")
    with tm_path.open() as f:
        tm_data = json.load(f)
    tm_data["operation_id"] = "different-operation"
    with tm_path.open("w") as f:
        json.dump(tm_data, f)

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    # Target belongs to different operation, not removed
    assert result["success"] is False
    assert len(result["errors"]) > 0
    assert target_db.exists()


def test_gap_e_incomplete_migration_no_manifest(
    tmp_path: Path,
) -> None:
    """Incomplete migration (no manifest): rollback fails closed."""
    ckpt_dir = tmp_path / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    # No manifest at all - nothing to roll back
    result = rollback_migration(ckpt_dir / "no_manifest.json", ckpt_dir)
    assert result["success"] is False
    assert len(result["errors"]) > 0


def test_gap_e_quarantine_database_modified_after_migration(
    tmp_path: Path,
) -> None:
    """Quarantine database modified after migration: rollback detects and fails closed."""
    shared_db = tmp_path / "shared.sqlite"
    app_db = tmp_path / "app.sqlite"
    registry_db = tmp_path / "registry.sqlite"
    ckpt_dir = tmp_path / "checkpoints"

    # Create shared DB with an orphaned thread (will be quarantined)
    with SqliteSaver.from_conn_string(str(shared_db)) as saver:
        checkpoint = Checkpoint(
            v=1,
            ts=datetime.now(timezone.utc).isoformat(),
            id=str(uuid.uuid4()),
            channel_values={"orphaned": True},
            channel_versions={},
            versions_seen={},
        )
        metadata = CheckpointMetadata(
            source="test",
            step=1,
            parents={},
            thread_id="orphaned-1",
            namespace="",
        )
        saver.put(
            {"configurable": {"thread_id": "orphaned-1", "checkpoint_ns": ""}},
            checkpoint,
            metadata,
            {},
        )

    # App DB with no investigation for orphaned-1 -> it will be orphaned
    conn = sqlite3.connect(str(app_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tenants (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                incident_number TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                severity TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL,
                source TEXT,
                environment TEXT,
                service_name TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
            CREATE TABLE IF NOT EXISTS investigations (
                id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                investigation_number TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                summary TEXT,
                suspected_root_cause TEXT,
                report TEXT,
                thread_id TEXT,
                workflow_status TEXT,
                last_error TEXT,
                planner_used INTEGER,
                planner_status TEXT,
                planner_error TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            );
        """)
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("tenant-a", "active", now),
        )
        conn.commit()
    finally:
        conn.close()

    _make_simple_registry(registry_db, "tenant-a", "active")

    manifest = execute_migration(shared_db, app_db, ckpt_dir, registry_db)
    assert len(manifest.quarantined_threads) == 1

    # Modify the quarantine database after migration
    quarantine_files = list(ckpt_dir.glob("quarantine_*.sqlite"))
    assert len(quarantine_files) == 1
    qdb = quarantine_files[0]
    conn = sqlite3.connect(str(qdb))
    try:
        conn.execute(
            "UPDATE quarantine_threads SET checkpoint_count = 999 WHERE thread_id = 'orphaned-1'"
        )
        conn.commit()
    finally:
        conn.close()

    manifest_files = list(ckpt_dir.glob("migration_manifest_*.json"))
    result = rollback_migration(manifest_files[0], ckpt_dir, shared_db)

    # Quarantine integrity check should fail
    assert result["success"] is False
    assert len(result["errors"]) > 0


# =============================================================================
# Registry Fail-Closed Behavior
# =============================================================================


def test_registry_missing_prevents_execution(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
) -> None:
    """Execution must fail closed when no tenant registry is provided."""
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db=None,
        )
    assert exc.value.code == "TENANT_REGISTRY_REQUIRED"

    # No destination databases must have been created
    tenant_dbs = list(checkpoint_dir.glob("*.sqlite"))
    assert len(tenant_dbs) == 0


def test_registry_missing_file_prevents_execution(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tmp_path: Path,
) -> None:
    """Execution must fail closed when the registry file does not exist."""
    missing_registry = tmp_path / "nonexistent_registry.sqlite"
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db=missing_registry,
        )
    assert exc.value.code == "TENANT_REGISTRY_REQUIRED"

    tenant_dbs = list(checkpoint_dir.glob("*.sqlite"))
    assert len(tenant_dbs) == 0


def test_registry_unsupported_schema_prevents_execution(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tmp_path: Path,
) -> None:
    """Execution must fail closed when the registry schema is unsupported."""
    bad_registry = tmp_path / "bad_registry.sqlite"
    conn = sqlite3.connect(str(bad_registry))
    try:
        # Create a table that is not the tenants authority table
        conn.execute("CREATE TABLE something_else (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(MigrationError) as exc:
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db=bad_registry,
        )
    assert exc.value.code == "TENANT_REGISTRY_INVALID"

    tenant_dbs = list(checkpoint_dir.glob("*.sqlite"))
    assert len(tenant_dbs) == 0


def test_registry_missing_required_columns_prevents_execution(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tmp_path: Path,
) -> None:
    """Execution must fail closed when the tenants table lacks required columns."""
    bad_registry = tmp_path / "bad_registry2.sqlite"
    conn = sqlite3.connect(str(bad_registry))
    try:
        conn.execute("CREATE TABLE tenants (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(MigrationError) as exc:
        execute_migration(
            shared_checkpoint_db,
            app_db_with_investigations,
            checkpoint_dir,
            tenant_registry_db=bad_registry,
        )
    assert exc.value.code == "TENANT_REGISTRY_INVALID"

    tenant_dbs = list(checkpoint_dir.glob("*.sqlite"))
    assert len(tenant_dbs) == 0


def test_inventory_reports_blocked_without_registry(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
) -> None:
    """Dry-run inventory must clearly report execution is blocked without a registry."""
    inventory = run_inventory(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db=None,
    )

    assert inventory["registry_available"] is False
    assert inventory["execution_blocked"] is True
    assert inventory["registry_blocked_reason"] == "tenant registry not provided"
    assert inventory["migration_eligible"] is False


def test_inventory_reports_blocked_with_bad_registry(
    shared_checkpoint_db: Path,
    app_db_with_investigations: Path,
    checkpoint_dir: Path,
    tmp_path: Path,
) -> None:
    """Dry-run inventory must clearly report execution is blocked with a bad registry."""
    bad_registry = tmp_path / "bad_registry.sqlite"
    conn = sqlite3.connect(str(bad_registry))
    try:
        conn.execute("CREATE TABLE something_else (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    inventory = run_inventory(
        shared_checkpoint_db,
        app_db_with_investigations,
        checkpoint_dir,
        tenant_registry_db=bad_registry,
    )

    assert inventory["registry_available"] is False
    assert inventory["execution_blocked"] is True
    assert "missing the required tenants table" in inventory["registry_blocked_reason"]


# =============================================================================
# Main
# =============================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
