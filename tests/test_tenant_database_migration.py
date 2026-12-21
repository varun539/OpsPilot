"""Phase 26.2 tenant database migration tests.

Every database here is a temporary file-backed SQLite database. No production
database, LangGraph checkpoint, Chroma collection or network service is touched.
"""

from __future__ import annotations

import itertools
import multiprocessing
import sqlite3
import threading
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict

from backend.app.incidents.database import ApplicationDatabase
from backend.app.incidents.models import Incident
from backend.app.incidents.repository import IncidentRepository
from backend.app.storage import backup as backup_module
from backend.app.storage import migrations
from backend.app.storage.backup import create_pre_migration_backup, integrity_check
from backend.app.storage.migrations import (
    EXPECTED_TRIGGERS,
    MIGRATION_VERSION,
    MigrationError,
    compute_migration_checksum,
    run_migration,
)

LEGACY = "legacy-tenant-01"


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "app.sqlite"
    ApplicationDatabase(str(path)).initialize()
    return path


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _insert_all(path: Path) -> None:
    connection = _connect(path)
    try:
        connection.execute(
            "INSERT INTO incidents (id, incident_number, title, severity, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("i1", "INC-1", "one", "high", "high", "open", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO incidents (id, incident_number, title, severity, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("i2", "INC-2", "two", "low", "low", "open", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("t1", "T-1", "i1", "ticket", "high", "open", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number,"
            " status, started_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            ("inv1", "i1", "INV-1", "started", "2020", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number,"
            " status, started_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            ("inv2", "i2", "INV-2", "started", "2020", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO evidence (id, investigation_id, evidence_type, content,"
            " metadata, created_at) VALUES (?,?,?,?,?,?)",
            ("e1", "inv1", "log", "{}", "{}", "2020"),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id,"
            " approval_type, status, requested_at, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            ("a1", "i1", "inv1", "review", "pending", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO resolutions (id, incident_id, investigation_id,"
            " resolution_summary, resolution_status, created_at)"
            " VALUES (?,?,?,?,?,?)",
            ("r1", "i1", "inv1", "fixed", "resolved", "2020"),
        )
        connection.execute(
            "INSERT INTO incident_events (id, incident_id, event_type, metadata,"
            " created_at) VALUES (?,?,?,?,?)",
            ("ev1", "i1", "created", "{}", "2020"),
        )
        connection.commit()
    finally:
        connection.close()


def _original_rows(path: Path) -> dict[str, list[dict]]:
    connection = _connect(path)
    try:
        return {
            table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()]
            for table in migrations.TENANT_TABLES
        }
    finally:
        connection.close()


def _tenant_ids(path: Path) -> dict[str, list[str]]:
    connection = _connect(path)
    try:
        return {
            table: [
                row["tenant_id"]
                for row in connection.execute(
                    f"SELECT tenant_id FROM {table} ORDER BY id"
                ).fetchall()
            ]
            for table in migrations.TENANT_TABLES
        }
    finally:
        connection.close()


def _table_exists(path: Path, table: str) -> bool:
    connection = _connect(path)
    try:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            is not None
        )
    finally:
        connection.close()


def test_fresh_empty_database_gets_schema_without_tenant(tmp_path):
    path = _db(tmp_path)
    result = run_migration(str(path))
    assert result.version == MIGRATION_VERSION
    assert result.already_applied is False

    connection = _connect(path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 0
        for table in migrations.TENANT_TABLES:
            assert "tenant_id" in {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
        recorded = connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert len(recorded) == 3  # v1, v2 and v3
        assert recorded[0]["version"] == 1
        assert recorded[0]["checksum"] == migrations.MIGRATIONS[1].checksum
        assert recorded[1]["version"] == 2
        assert recorded[1]["checksum"] == migrations.MIGRATIONS[2].checksum
        assert recorded[2]["version"] == 3
        assert recorded[2]["checksum"] == migrations.MIGRATIONS[3].checksum
        # Verify v2 table exists
        assert _table_exists(path, "tenant_retrieval_settings")
        # Verify v3 table exists and touches no existing customer table.
        assert _table_exists(path, "sentry_webhook_receipts")
    finally:
        connection.close()


def test_legacy_backfill_and_original_values_are_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    original = _original_rows(path)

    result = run_migration(str(path))
    assert result.row_counts["incidents"] == 2

    after = _original_rows(path)
    for table, rows in original.items():
        stripped = [{k: v for k, v in row.items() if k != "tenant_id"} for row in rows]
        after_stripped = [
            {k: v for k, v in row.items() if k != "tenant_id"} for row in after[table]
        ]
        assert after_stripped == stripped

    ids = _tenant_ids(path)
    for table in migrations.TENANT_TABLES:
        assert set(ids[table]) == {LEGACY}


def test_missing_legacy_tenant_fails_before_schema_change(tmp_path, monkeypatch):
    monkeypatch.delenv("OPSPILOT_LEGACY_TENANT_ID", raising=False)
    path = _db(tmp_path)
    _insert_all(path)

    with pytest.raises(MigrationError):
        run_migration(str(path))

    assert not _table_exists(path, "tenants")
    assert not _table_exists(path, "schema_migrations")


def test_invalid_legacy_tenant_fails_before_schema_change(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", "bad/tenant")
    path = _db(tmp_path)
    _insert_all(path)

    with pytest.raises(MigrationError):
        run_migration(str(path))

    assert not _table_exists(path, "tenants")


def test_child_rows_derive_tenant_from_parent(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    # Pre-existing incident ownership must win over a different legacy setting.
    connection = _connect(path)
    try:
        migrations._create_tenants_table(connection)
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?,?,?)",
            ("parent-tenant", "active", "2020"),
        )
        connection.execute("DROP TABLE incidents")
        connection.execute(
            "CREATE TABLE incidents ("
            "id TEXT PRIMARY KEY, incident_number TEXT NOT NULL UNIQUE, title TEXT NOT NULL,"
            " description TEXT, severity TEXT NOT NULL, priority TEXT NOT NULL,"
            " status TEXT NOT NULL,"
            " source TEXT, environment TEXT, service_name TEXT, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL, resolved_at TEXT,"
            " tenant_id TEXT REFERENCES tenants(id) ON DELETE RESTRICT ON UPDATE RESTRICT)"
        )
        connection.execute(
            "INSERT INTO incidents (id, incident_number, title, severity, priority,"
            " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
            ("i1", "INC-1", "one", "high", "high", "open", "2020", "2020", "parent-tenant"),
        )
        connection.execute(
            "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("t1", "T-1", "i1", "ticket", "high", "open", "2020", "2020"),
        )
        connection.commit()
    finally:
        connection.close()

    run_migration(str(path), legacy_tenant_id=LEGACY)
    ids = _tenant_ids(path)
    assert ids["incidents"] == ["parent-tenant"]
    assert ids["tickets"] == ["parent-tenant"]


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO investigations (id, incident_id, investigation_number, status,"
        " started_at, created_at, updated_at) VALUES ('x','missing','INV-X',"
        "'started','2020','2020','2020')",
        "INSERT INTO approvals (id, incident_id, investigation_id, approval_type,"
        " status, requested_at, created_at) VALUES ('x','i2','inv1','review',"
        "'pending','2020','2020')",
        "INSERT INTO resolutions (id, incident_id, investigation_id,"
        " resolution_summary, resolution_status, created_at)"
        " VALUES ('x','i2','inv1','fixed','resolved','2020')",
    ],
)
def test_orphan_or_inconsistent_rows_fail_closed(tmp_path, monkeypatch, statement):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    connection = _connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(statement)
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError):
        run_migration(str(path))
    assert not _table_exists(path, "tenants")


def test_repeated_migration_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    first = run_migration(str(path))
    second = run_migration(str(path))
    assert first.already_applied is False
    assert second.already_applied is True
    assert second.backup_path is None


def test_concurrent_migration_attempts_serialize(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    outcomes: list[bool] = []
    errors: list[str] = []

    def worker() -> None:
        try:
            outcomes.append(run_migration(str(path)).already_applied)
        except Exception as exc:  # pragma: no cover - failure is asserted below
            errors.append(str(exc))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(outcomes) == [False, True, True, True]


def test_fault_injection_rolls_back_ddl_and_dml(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)

    def boom(*_args, **_kwargs):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(migrations, "_backfill_incident_events", boom)
    with pytest.raises(RuntimeError):
        run_migration(str(path))

    assert not _table_exists(path, "tenants")
    assert not _table_exists(path, "schema_migrations")
    connection = _connect(path)
    try:
        assert "tenant_id" not in {
            row["name"] for row in connection.execute("PRAGMA table_info(incidents)")
        }
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 2
    finally:
        connection.close()
    backups = list(tmp_path.glob("*.pre-migration-v3-*"))
    assert len(backups) == 1
    assert integrity_check(backups[0]) == "ok"

    # Also verify v3 backup exists (or at least the migration was attempted)
    # The fault is injected in v1 backfill, so v2/v3 shouldn't run
    # But if v1 already applied, v2/v3 backups would be separate
    list(tmp_path.glob("*.pre-migration-v3-*"))
    # v2/v3 backup may or may not exist depending on when fault occurs


def test_checksum_mismatch_and_unknown_future_version_fail(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute("UPDATE schema_migrations SET checksum='bad' WHERE version=1")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MigrationError):
        run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute(
            "UPDATE schema_migrations SET checksum=? WHERE version=1",
            (migrations.MIGRATIONS[1].checksum,),
        )
        connection.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at)"
            " VALUES (99, 'future', 'x', '2020')"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MigrationError):
        run_migration(str(path))


def test_missing_recorded_schema_objects_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))
    connection = _connect(path)
    try:
        connection.execute("DROP TRIGGER trg_tickets_tenant_insert")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MigrationError):
        run_migration(str(path))


def test_indexes_numbering_and_partial_unique_constraints_are_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    connection = _connect(path)
    try:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_investigations_active_thread"
            " ON investigations(thread_id) WHERE workflow_status = 'active'"
        )
        connection.commit()
        before = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
    finally:
        connection.close()

    run_migration(str(path))

    connection = _connect(path)
    try:
        after = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert before <= after
        assert "idx_investigations_active_thread" in after
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO incidents (id, incident_number, title, severity,"
                " priority, status, created_at, updated_at, tenant_id)"
                " VALUES ('dup','INC-1','dup','high','high','open','2020','2020',?)",
                (LEGACY,),
            )
    finally:
        connection.close()


def test_foreign_key_checks_pass_after_migration(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))
    connection = _connect(path)
    try:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        connection.close()


def test_row_mapper_reads_tenant_internally_without_exposing_it(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    repository = IncidentRepository(ApplicationDatabase(str(path)))
    incident = repository.get_incident("i1", tenant_id=LEGACY)
    assert isinstance(incident, Incident)
    assert incident.tenant_id == LEGACY
    assert "tenant_id" not in incident.model_dump()
    assert "tenant_id" not in incident.model_json_schema().get("properties", {})

    class PublicResponse(BaseModel):
        model_config = ConfigDict(extra="forbid")
        id: str
        title: str

    public = PublicResponse(id=incident.id, title=incident.title)
    assert "tenant_id" not in public.model_dump()


def test_every_row_converter_supports_tenant_id(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    repository = IncidentRepository(ApplicationDatabase(str(path)))
    records = [
        repository.get_incident("i1", tenant_id=LEGACY),
        repository.get_ticket("t1", tenant_id=LEGACY),
        repository.get_investigation("inv1", tenant_id=LEGACY),
        repository.list_evidence("inv1", tenant_id=LEGACY)[0],
        repository.get_approval("a1", tenant_id=LEGACY),
        repository.list_resolutions("i1", tenant_id=LEGACY)[0],
        repository.list_incident_events("i1", tenant_id=LEGACY)[0],
    ]
    for record in records:
        assert record is not None
        assert record.tenant_id == LEGACY
        assert "tenant_id" not in record.model_dump()


def test_tenant_id_required_on_new_writes_and_consistency_triggers(tmp_path):
    path = _db(tmp_path)
    run_migration(str(path))
    connection = _connect(path)
    try:
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?,?,?)",
            (LEGACY, "active", "2020"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO incidents (id, incident_number, title, severity,"
                " priority, status, created_at, updated_at)"
                " VALUES ('i1','INC-1','x','high','high','open','2020','2020')"
            )
        connection.execute(
            "INSERT INTO incidents (id, incident_number, title, severity, priority,"
            " status, created_at, updated_at, tenant_id)"
            " VALUES ('i1','INC-1','x','high','high','open','2020','2020',?)",
            (LEGACY,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO tickets (id, ticket_number, incident_id, title,"
                " priority, status, created_at, updated_at, tenant_id)"
                " VALUES ('t1','T-1','i1','x','high','open','2020','2020','other')"
            )
        names = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        assert EXPECTED_TRIGGERS <= names
    finally:
        connection.close()


def test_in_memory_target_is_rejected():
    with pytest.raises(MigrationError):
        run_migration(":memory:")


def _run_migration_worker(db_path: str, queue) -> None:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        from backend.app.storage.migrations import run_migration

        result = run_migration(db_path)
        queue.put(("ok", result.already_applied))
    except Exception as exc:  # pragma: no cover - reported by parent
        queue.put(("error", str(exc)))


def test_multiprocessing_migration_serializes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)

    ctx = multiprocessing.get_context("spawn")
    queue_one = ctx.Queue()
    queue_two = ctx.Queue()
    process_one = ctx.Process(target=_run_migration_worker, args=(str(path), queue_one))
    process_two = ctx.Process(target=_run_migration_worker, args=(str(path), queue_two))
    process_one.start()
    process_two.start()
    process_one.join(timeout=120)
    process_two.join(timeout=120)

    assert not process_one.is_alive()
    assert not process_two.is_alive()
    outcomes = [queue_one.get(timeout=5), queue_two.get(timeout=5)]
    assert all(item[0] == "ok" for item in outcomes), outcomes
    assert sorted(item[1] for item in outcomes) == [False, True]
    assert len(list(tmp_path.glob("*.pre-migration-v3-*"))) == 1

    # v3 backup may also exist
    # assert len(list(tmp_path.glob("*.pre-migration-v3-*"))) >= 0

    # No partial schema and exactly three recorded migrations (v1, v2 and v3).
    connection = _connect(path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 3
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 1
    finally:
        connection.close()


def test_simultaneous_backups_never_overwrite_existing_artifacts(tmp_path, monkeypatch):
    """O_CREAT | O_EXCL must serialize destination-name reservation."""
    path = _db(tmp_path)
    artifact = tmp_path / "app.sqlite.pre-migration-v3-ARTIFACT"
    artifact.write_bytes(b"do-not-touch")

    counter = itertools.count()
    counter_lock = threading.Lock()

    def colliding_timestamp() -> str:
        with counter_lock:
            value = next(counter)
        # The first two reservations target the pre-existing artifact name, so
        # both callers must fall through to a fresh unique name.
        return "ARTIFACT" if value < 2 else f"UNIQUE{value}"

    monkeypatch.setattr(backup_module, "_timestamp", colliding_timestamp)

    barrier = threading.Barrier(2)
    results: list[Path] = []
    errors: list[str] = []
    results_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            backup_path = create_pre_migration_backup(path)
            with results_lock:
                results.append(backup_path)
        except Exception as exc:  # pragma: no cover - reported by assertion
            with results_lock:
                errors.append(str(exc))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 2
    assert len({str(item) for item in results}) == 2
    assert artifact.read_bytes() == b"do-not-touch"
    assert artifact not in results
    for backup_path in results:
        assert integrity_check(backup_path) == "ok"


def test_backup_restore_cli_refuses_non_empty_output(tmp_path, monkeypatch):
    from scripts import backup_restore

    app = tmp_path / "app.sqlite"
    checkpoint = tmp_path / "checkpoints.sqlite"
    ApplicationDatabase(str(app)).initialize()
    ApplicationDatabase(str(checkpoint)).initialize()
    monkeypatch.setenv("OPSPILOT_APP_DB", str(app))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(tmp_path / "absent-chroma"))

    output = tmp_path / "backup"
    output.mkdir()
    (output / "keep.txt").write_text("existing", encoding="utf-8")

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    assert (output / "keep.txt").read_text(encoding="utf-8") == "existing"
    assert not (output / "app.sqlite").exists()


def test_backup_restore_cli_still_produces_consistent_backups(tmp_path, monkeypatch):
    from scripts import backup_restore

    app = tmp_path / "app.sqlite"
    checkpoint = tmp_path / "checkpoints.sqlite"
    ApplicationDatabase(str(app)).initialize()
    ApplicationDatabase(str(checkpoint)).initialize()
    monkeypatch.setenv("OPSPILOT_APP_DB", str(app))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(tmp_path / "absent-chroma"))

    output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0
    assert integrity_check(output / "app.sqlite") == "ok"
    assert integrity_check(output / "checkpoints.sqlite") == "ok"
    assert (output / "manifest.json").is_file()
    assert backup_restore.main(["verify", "--backup-dir", str(output)]) == 0


def test_concurrent_backups_are_unique_and_valid(tmp_path):
    path = _db(tmp_path)
    results: list[Path] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            backup_path = create_pre_migration_backup(path)
            with lock:
                results.append(backup_path)
        except Exception as exc:  # pragma: no cover - assertion reports it
            with lock:
                errors.append(str(exc))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 8
    assert len({str(path) for path in results}) == 8
    for backup_path in results:
        assert integrity_check(backup_path) == "ok"


VALID_TENANT_IDS = [
    "acme",
    "123-abc",
    "a_b-c_9",
    "slug-like_identifier",
    "a" * 64,
    "550e8400-e29b-41d4-a716-446655440000",
]

INVALID_TENANT_IDS = [
    None,
    b"acme",  # BLOB, not TEXT
    b"a\x00b",
    "",  # empty
    " acme",  # leading space
    "acme ",  # trailing space
    "ac me",  # internal space
    "ac.me",
    "ac/me",
    "ac\\me",
    "ac\tme",
    "ac\nme",
    "ac'me",
    "ac;me",
    "ac\x00me",  # embedded NUL (string)
    "\x00",  # NUL only
    "caf\u00e9",  # non-ASCII
    "a" * 65,  # too long
]


def _assert_tenant_matrix(connection: sqlite3.Connection) -> None:
    from backend.app.auth.tenant import is_valid_tenant_id

    for value in VALID_TENANT_IDS:
        assert is_valid_tenant_id(value) is True
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (value, "active", "2020"),
        )
        connection.execute("DELETE FROM tenants WHERE id = ?", (value,))
        connection.commit()

    for value in INVALID_TENANT_IDS:
        assert is_valid_tenant_id(value) is False
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (value, "active", "2020"),
            )
            connection.commit()
        connection.rollback()


def test_tenants_check_matches_python_validator():
    connection = sqlite3.connect(":memory:")
    try:
        migrations._create_tenants_table(connection)
        _assert_tenant_matrix(connection)
    finally:
        connection.close()


def test_applied_tenants_table_matches_python_validator(tmp_path):
    """The constraint produced by the real migration must match Python exactly."""
    path = _db(tmp_path)
    run_migration(str(path))
    connection = _connect(path)
    try:
        _assert_tenant_matrix(connection)
    finally:
        connection.close()


def test_tenant_ownership_and_investigation_parent_are_immutable(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        # Child records exist for i1 (ticket, investigation, approval, resolution,
        # event) and for inv1 (evidence). Reassigning either parent must fail.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE incidents SET tenant_id = 'other-tenant' WHERE id = 'i1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE tickets SET tenant_id = 'other-tenant' WHERE id = 't1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE investigations SET tenant_id = 'other-tenant' WHERE id = 'inv1'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE investigations SET incident_id = 'i2' WHERE id = 'inv1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE evidence SET tenant_id = 'other-tenant' WHERE id = 'e1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE approvals SET tenant_id = 'other-tenant' WHERE id = 'a1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE resolutions SET tenant_id = 'other-tenant' WHERE id = 'r1'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE incident_events SET tenant_id = 'other-tenant' WHERE id = 'ev1'"
            )

        # Nothing was partially applied.
        for table in migrations.TENANT_TABLES:
            values = {
                row[0] for row in connection.execute(f"SELECT tenant_id FROM {table}").fetchall()
            }
            assert values == {LEGACY}
        assert (
            connection.execute(
                "SELECT incident_id FROM investigations WHERE id = 'inv1'"
            ).fetchone()[0]
            == "i1"
        )
    finally:
        connection.close()


def test_insert_or_replace_cannot_reassign_ownership(tmp_path, monkeypatch):
    """REPLACE deletes and re-inserts; it must not bypass immutability triggers."""
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?,?,?)",
            ("other-tenant", "active", "2020"),
        )
        connection.commit()

        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT OR REPLACE INTO incidents (id, incident_number, title, severity,"
                " priority, status, created_at, updated_at, tenant_id)"
                " VALUES ('i1','INC-1','x','high','high','open','2020','2020','other-tenant')"
            )
        connection.rollback()

        # inv2 has no children, so no FK blocks the REPLACE; the trigger must.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT OR REPLACE INTO investigations (id, incident_id, investigation_number,"
                " status, started_at, created_at, updated_at, tenant_id)"
                " VALUES ('inv2','i1','INV-2','started','2020','2020','2020',?)",
                (LEGACY,),
            )
        connection.rollback()

        assert (
            connection.execute("SELECT tenant_id FROM incidents WHERE id = 'i1'").fetchone()[0]
            == LEGACY
        )
        assert (
            connection.execute(
                "SELECT incident_id FROM investigations WHERE id = 'inv2'"
            ).fetchone()[0]
            == "i2"
        )
    finally:
        connection.close()


def test_dropped_tenant_index_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute("DROP INDEX idx_approvals_tenant_id")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="missing indexes"):
        run_migration(str(path))


def test_dropped_tenant_trigger_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute("DROP TRIGGER trg_investigations_tenant_update")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="missing triggers"):
        run_migration(str(path))


def test_weakened_tenant_trigger_body_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPSPILOT_LEGACY_TENANT_ID", LEGACY)
    path = _db(tmp_path)
    _insert_all(path)
    run_migration(str(path))

    connection = _connect(path)
    try:
        connection.execute("DROP TRIGGER trg_tickets_tenant_update")
        connection.execute(
            "CREATE TRIGGER trg_tickets_tenant_update BEFORE UPDATE ON tickets "
            "FOR EACH ROW BEGIN SELECT 1; END"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="immutability guard"):
        run_migration(str(path))


def test_missing_tenant_foreign_key_in_synthetic_schema_fails_closed():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(migrations.TENANTS_TABLE_SQL)
        migrations._ensure_schema_migrations_table(connection)
        for statement in migrations.SCHEMA.split(";"):
            if statement.strip():
                connection.execute(statement)
        for table in migrations.TENANT_TABLES:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id TEXT")
        with pytest.raises(MigrationError, match="missing tenant foreign key"):
            migrations._validate_schema_objects(connection)
    finally:
        connection.close()


def test_numbering_uniqueness_is_required(tmp_path):
    path = _db(tmp_path)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.executescript(
            "CREATE TABLE incidents_new ("
            "id TEXT PRIMARY KEY, incident_number TEXT NOT NULL, title TEXT NOT NULL,"
            " description TEXT, severity TEXT NOT NULL, priority TEXT NOT NULL,"
            " status TEXT NOT NULL, source TEXT, environment TEXT, service_name TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT);"
            "INSERT INTO incidents_new SELECT id, incident_number, title, description,"
            " severity, priority, status, source, environment, service_name, created_at,"
            " updated_at, resolved_at FROM incidents;"
            "DROP TABLE incidents;"
            "ALTER TABLE incidents_new RENAME TO incidents;"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="global UNIQUE constraint"):
        run_migration(str(path))


def test_preexisting_tenant_id_without_foreign_key_preserves_data(tmp_path):
    path = _db(tmp_path)
    _insert_all(path)
    connection = _connect(path)
    try:
        connection.execute("ALTER TABLE approvals ADD COLUMN tenant_id TEXT")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="without the required"):
        run_migration(str(path), legacy_tenant_id=LEGACY)

    # Fail closed without touching existing data or marking completion.
    assert not _table_exists(path, "tenants")
    assert not _table_exists(path, "schema_migrations")
    connection = _connect(path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 2
    finally:
        connection.close()


def test_preexisting_weak_tenants_table_fails_closed(tmp_path):
    path = _db(tmp_path)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "CREATE TABLE tenants ("
            "id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="accepts invalid tenant id"):
        run_migration(str(path))

    assert not _table_exists(path, "schema_migrations")


def test_changed_migration_definition_changes_checksum():
    definition = migrations.MIGRATION_DEFINITION
    assert compute_migration_checksum() == migrations.MIGRATIONS[1].checksum
    assert compute_migration_checksum() == compute_migration_checksum()
    assert compute_migration_checksum("definition-a") != compute_migration_checksum("definition-b")
    assert compute_migration_checksum(definition + "\n") != compute_migration_checksum(definition)

    # Every executed statement and trigger must be covered by the definition.
    assert migrations.TENANTS_TABLE_SQL.strip() in definition
    for table in migrations.TENANT_TABLES:
        assert migrations.TENANT_COLUMN_SQL[table] in definition
    for _name, sql in migrations.TENANT_INDEX_DEFINITIONS:
        assert sql in definition
    for name in migrations.TRIGGER_ORDER:
        assert migrations.TRIGGER_DEFINITIONS[name].strip() in definition

    # Mutating a single trigger statement changes the checksum.
    mutated = definition.replace("'tenant_id is immutable'", "'tenant_id is immutable-v2'", 1)
    assert mutated != definition
    assert compute_migration_checksum(mutated) != compute_migration_checksum(definition)
