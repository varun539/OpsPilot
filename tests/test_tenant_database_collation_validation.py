"""Phase 26.2.2 tests: unique-index collation and key-metadata validation.

Every database here is a temporary, synthetic file-backed SQLite database.
No application database, network service or LLM provider is used.

The migration's conflict guards compare columns with BINARY equality in
ascending order. A unique index whose *effective* semantics differ (NOCASE or
RTRIM collation, DESC ordering, or an expression key) cannot be reproduced by
those guards. It must fail the migration closed before any backup or tenant
DDL, leaving rows, schema objects and ``schema_migrations`` untouched.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.app.incidents.database import ApplicationDatabase
from backend.app.storage import migrations
from backend.app.storage.migrations import MigrationError, run_migration

LEGACY = "legacy-tenant-01"
SNAPSHOT_TABLES = migrations.TENANT_TABLES


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _seed(path: Path) -> None:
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
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " thread_id, workflow_status, started_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "inv1",
                "i1",
                "INV-1",
                "started",
                "thread-1",
                "running",
                "2020",
                "2020",
                "2020",
            ),
        )
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " started_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("inv2", "i2", "INV-2", "started", "2020", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO evidence (id, investigation_id, evidence_type, content,"
            " metadata, created_at) VALUES (?,?,?,?,?,?)",
            ("e1", "inv1", "log", "content", "{}", "2020"),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type,"
            " status, requested_at, created_at) VALUES (?,?,?,?,?,?,?)",
            ("a1", "i1", "inv1", "review", "pending", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO resolutions (id, incident_id, investigation_id,"
            " resolution_summary, resolution_status, created_at) VALUES (?,?,?,?,?,?)",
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


def _new_db(tmp_path: Path) -> Path:
    path = tmp_path / "app.sqlite"
    ApplicationDatabase(str(path)).initialize()
    _seed(path)
    return path


def _rows(path: Path, tables: tuple[str, ...] = SNAPSHOT_TABLES) -> dict[str, list[dict]]:
    connection = _connect(path)
    try:
        return {
            table: [
                dict(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            ]
            for table in tables
        }
    finally:
        connection.close()


def _schema(path: Path) -> list[tuple]:
    connection = _connect(path)
    try:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
        ]
    finally:
        connection.close()


def _table_exists(path: Path, table: str) -> bool:
    connection = _connect(path)
    try:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is not None
        )
    finally:
        connection.close()


def _migration_versions(path: Path) -> list[tuple]:
    if not _table_exists(path, "schema_migrations"):
        return []
    connection = _connect(path)
    try:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT version, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    finally:
        connection.close()


def _add_index(path: Path, ddl: str) -> None:
    connection = _connect(path)
    try:
        connection.execute(ddl)
        connection.commit()
    finally:
        connection.close()


def _assert_failed_migration_left_everything_unchanged(
    path: Path, before_rows: dict[str, list[dict]], before_schema: list[tuple]
) -> None:
    assert _rows(path) == before_rows
    assert _schema(path) == before_schema
    assert _migration_versions(path) == []
    assert not _table_exists(path, "tenants")


# ---------------------------------------------------------------------------
# Extra unique indexes with a different effective collation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("incidents", "incident_number"),
        ("tickets", "ticket_number"),
        ("investigations", "investigation_number"),
    ],
)
def test_nocase_extra_unique_index_fails_closed(tmp_path: Path, table: str, column: str) -> None:
    path = _new_db(tmp_path)
    _add_index(
        path,
        f"CREATE UNIQUE INDEX ux_{table}_{column}_nocase ON {table}({column} COLLATE NOCASE)",
    )
    before_rows = _rows(path)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    assert "NOCASE" in str(excinfo.value)
    _assert_failed_migration_left_everything_unchanged(path, before_rows, before_schema)


def test_collation_override_on_partial_unique_index_fails_closed(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    connection = _connect(path)
    try:
        connection.execute("DROP INDEX idx_investigations_thread_id")
        connection.execute(
            "CREATE UNIQUE INDEX idx_investigations_thread_id "
            "ON investigations(thread_id COLLATE NOCASE) WHERE thread_id IS NOT NULL"
        )
        connection.commit()
    finally:
        connection.close()
    before_rows = _rows(path)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    assert "NOCASE" in str(excinfo.value)
    _assert_failed_migration_left_everything_unchanged(path, before_rows, before_schema)


def test_rtrim_extra_unique_index_fails_closed(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    _add_index(
        path,
        "CREATE UNIQUE INDEX ux_incidents_number_rtrim ON incidents(incident_number COLLATE RTRIM)",
    )
    before_rows = _rows(path)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    assert "RTRIM" in str(excinfo.value)
    _assert_failed_migration_left_everything_unchanged(path, before_rows, before_schema)


def test_descending_unique_index_fails_closed(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    _add_index(
        path,
        "CREATE UNIQUE INDEX ux_incidents_number_desc ON incidents(incident_number DESC)",
    )
    before_rows = _rows(path)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    assert "descending=True" in str(excinfo.value)
    _assert_failed_migration_left_everything_unchanged(path, before_rows, before_schema)


TENANTS_NOCASE_SQL = migrations.TENANTS_TABLE_SQL.replace(
    "id TEXT PRIMARY KEY NOT NULL",
    "id TEXT PRIMARY KEY NOT NULL COLLATE NOCASE",
)


def test_existing_tenants_table_with_nocase_primary_key_fails_closed(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    connection = _connect(path)
    try:
        connection.execute(TENANTS_NOCASE_SQL)
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            ("Acme", "active", "2020-01-01T00:00:00+00:00"),
        )
        connection.commit()
    finally:
        connection.close()

    tables = (*SNAPSHOT_TABLES, "tenants")
    before_rows = _rows(path, tables)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    message = str(excinfo.value)
    assert "tenants" in message
    assert "NOCASE" in message
    assert _rows(path, tables) == before_rows
    assert _schema(path) == before_schema
    assert _migration_versions(path) == []
    assert not _table_exists(path, "schema_migrations")
    assert not list(tmp_path.glob("*pre-migration*")), "preflight must run before backup"


def test_expression_unique_index_fails_closed(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    _add_index(
        path,
        "CREATE UNIQUE INDEX ux_incidents_lower_number ON incidents(lower(incident_number))",
    )
    before_rows = _rows(path)
    before_schema = _schema(path)

    with pytest.raises(MigrationError, match="expression key"):
        run_migration(str(path), legacy_tenant_id=LEGACY)

    _assert_failed_migration_left_everything_unchanged(path, before_rows, before_schema)


# ---------------------------------------------------------------------------
# Canonical BINARY schema still migrates, and remains idempotent
# ---------------------------------------------------------------------------


def test_canonical_binary_indexes_are_accepted(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    # An explicit BINARY duplicate has identical equality semantics and is
    # therefore interchangeable for conflict guarding.
    _add_index(
        path,
        "CREATE UNIQUE INDEX ux_incidents_number_binary "
        "ON incidents(incident_number COLLATE BINARY)",
    )

    result = run_migration(str(path), legacy_tenant_id=LEGACY)

    assert result.version == migrations.MIGRATION_VERSION
    assert result.already_applied is False
    connection = _connect(path)
    try:
        for name in ("idx_investigations_thread_id", "idx_investigations_active_thread"):
            key_rows = [
                row
                for row in connection.execute(f"PRAGMA index_xinfo({name})").fetchall()
                if int(row["key"])
            ]
            assert key_rows
            assert all(str(row["coll"]).upper() == "BINARY" for row in key_rows)
            assert all(int(row["desc"]) == 0 for row in key_rows)
        migrations._validate_unique_conflict_targets(connection)
    finally:
        connection.close()


def test_canonical_migration_remains_idempotent(tmp_path: Path) -> None:
    path = _new_db(tmp_path)

    first = run_migration(str(path), legacy_tenant_id=LEGACY)
    rows_after_first = _rows(path)
    second = run_migration(str(path), legacy_tenant_id=LEGACY)

    assert first.already_applied is False
    assert second.already_applied is True
    assert second.checksum == first.checksum
    assert _rows(path) == rows_after_first
    assert _migration_versions(path) == [
        (version, migrations.MIGRATIONS[version].checksum)
        for version in range(1, migrations.MIGRATION_VERSION + 1)
    ]


# ---------------------------------------------------------------------------
# Post-migration tampering with a guarded index
# ---------------------------------------------------------------------------


def test_post_migration_dropped_guarded_index_is_detected(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    run_migration(str(path), legacy_tenant_id=LEGACY)

    connection = _connect(path)
    try:
        connection.execute("DROP INDEX idx_investigations_thread_id")
        with pytest.raises(MigrationError, match="missing indexes"):
            migrations._validate_schema_objects(connection)
    finally:
        connection.close()


def test_post_migration_collation_override_is_detected_on_rerun(tmp_path: Path) -> None:
    path = _new_db(tmp_path)
    run_migration(str(path), legacy_tenant_id=LEGACY)

    connection = _connect(path)
    try:
        connection.execute("DROP INDEX idx_investigations_thread_id")
        connection.execute(
            "CREATE UNIQUE INDEX idx_investigations_thread_id "
            "ON investigations(thread_id COLLATE NOCASE) WHERE thread_id IS NOT NULL"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="conflict targets") as excinfo:
        run_migration(str(path), legacy_tenant_id=LEGACY)

    assert "NOCASE" in str(excinfo.value)
    assert _migration_versions(path) == [
        (version, migrations.MIGRATIONS[version].checksum)
        for version in range(1, migrations.MIGRATION_VERSION + 1)
    ]
