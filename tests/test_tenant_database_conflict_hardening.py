"""Phase 26.2.1 adversarial tests: SQLite conflict-resolution hardening.

Every database here is a temporary, synthetic file-backed SQLite database.
No application database, network service or LLM provider is used.

The tests exercise destructive REPLACE paths against real schema constraints:
primary keys, global UNIQUE business identifiers, and the two partial UNIQUE
investigation indexes. A rejected statement must leave every row (and every
related child row) exactly as it was, and must not insert a replacement row.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.app.incidents.database import ApplicationDatabase
from backend.app.storage import migrations
from backend.app.storage.migrations import (
    CONFLICT_PRIMARY_KEY_MESSAGE,
    CONFLICT_UNIQUE_MESSAGE,
    MIGRATION_VERSION,
    MigrationError,
    run_migration,
)

LEGACY = "legacy-tenant-01"
OTHER = "other-tenant-02"

SNAPSHOT_TABLES = (*migrations.TENANT_TABLES, "tenants")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _seed_legacy(path: Path) -> None:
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
        # Childless incident: used as a REPLACE/UPDATE source.
        connection.execute(
            "INSERT INTO incidents (id, incident_number, title, severity, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("i4", "INC-4", "four", "low", "low", "open", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("t1", "T-1", "i1", "ticket", "high", "open", "2020", "2020"),
        )
        # inv1 owns evidence/approval/resolution children and holds the partial
        # unique thread_id plus the active-incident slot for i1.
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " thread_id, workflow_status, started_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "inv1",
                "i1",
                "INV-1",
                "started",
                "thread-legacy-1",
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
        # Childless investigation on i1 with no active workflow.
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " thread_id, workflow_status, started_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("inv4", "i1", "INV-4", "started", None, "completed", "2020", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO evidence (id, investigation_id, evidence_type, content,"
            " metadata, created_at) VALUES (?,?,?,?,?,?)",
            ("e1", "inv1", "log", "content-one", "{}", "2020"),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type,"
            " status, requested_at, created_at) VALUES (?,?,?,?,?,?,?)",
            ("a1", "i1", "inv1", "review", "pending", "2020", "2020"),
        )
        connection.execute(
            "INSERT INTO resolutions (id, incident_id, investigation_id,"
            " resolution_summary, resolution_status, created_at) VALUES (?,?,?,?,?,?)",
            ("r1", "i1", "inv1", "fixed-one", "resolved", "2020"),
        )
        connection.execute(
            "INSERT INTO incident_events (id, incident_id, event_type, metadata,"
            " created_at) VALUES (?,?,?,?,?)",
            ("ev1", "i1", "created-one", "{}", "2020"),
        )
        connection.commit()
    finally:
        connection.close()


def _seed_second_tenant(path: Path) -> None:
    """Add a second tenant, cross-tenant victims and same-tenant extras."""
    connection = _connect(path)
    try:
        connection.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?,?,?)",
            (OTHER, "active", "2020"),
        )
        # Second-tenant incidents: i3 has children, i5 is childless.
        for incident_id, number in (("i3", "INC-3"), ("i5", "INC-5")):
            connection.execute(
                "INSERT INTO incidents (id, incident_number, title, severity, priority,"
                " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (incident_id, number, incident_id, "low", "low", "open", "2020", "2020", OTHER),
            )
        connection.execute(
            "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
            " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
            ("t2", "T-2", "i3", "ticket-two", "low", "open", "2020", "2020", OTHER),
        )
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " started_at, created_at, updated_at, tenant_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("inv3", "i3", "INV-3", "started", "2020", "2020", "2020", OTHER),
        )
        connection.execute(
            "INSERT INTO investigations (id, incident_id, investigation_number, status,"
            " thread_id, workflow_status, started_at, created_at, updated_at, tenant_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "inv5",
                "i5",
                "INV-5",
                "started",
                "thread-other-1",
                "completed",
                "2020",
                "2020",
                "2020",
                OTHER,
            ),
        )
        connection.execute(
            "INSERT INTO evidence (id, investigation_id, evidence_type, content,"
            " metadata, created_at, tenant_id) VALUES (?,?,?,?,?,?,?)",
            ("e2", "inv3", "log", "content-two", "{}", "2020", OTHER),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type,"
            " status, requested_at, created_at, tenant_id) VALUES (?,?,?,?,?,?,?,?)",
            ("a2", "i3", None, "review", "pending", "2020", "2020", OTHER),
        )
        connection.execute(
            "INSERT INTO resolutions (id, incident_id, investigation_id,"
            " resolution_summary, resolution_status, created_at, tenant_id)"
            " VALUES (?,?,?,?,?,?,?)",
            ("r2", "i3", None, "fixed-two", "resolved", "2020", OTHER),
        )
        connection.execute(
            "INSERT INTO incident_events (id, incident_id, event_type, metadata,"
            " created_at, tenant_id) VALUES (?,?,?,?,?,?)",
            ("ev2", "i3", "created-two", "{}", "2020", OTHER),
        )

        # Same-tenant extras so UPDATE sources exist for every table.
        connection.execute(
            "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
            " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
            ("t3", "T-3", "i2", "ticket-three", "low", "open", "2020", "2020", LEGACY),
        )
        connection.execute(
            "INSERT INTO evidence (id, investigation_id, evidence_type, content,"
            " metadata, created_at, tenant_id) VALUES (?,?,?,?,?,?,?)",
            ("e3", "inv2", "log", "content-three", "{}", "2020", LEGACY),
        )
        connection.execute(
            "INSERT INTO approvals (id, incident_id, investigation_id, approval_type,"
            " status, requested_at, created_at, tenant_id) VALUES (?,?,?,?,?,?,?,?)",
            ("a3", "i2", None, "review", "pending", "2020", "2020", LEGACY),
        )
        connection.execute(
            "INSERT INTO resolutions (id, incident_id, investigation_id,"
            " resolution_summary, resolution_status, created_at, tenant_id)"
            " VALUES (?,?,?,?,?,?,?)",
            ("r3", "i2", None, "fixed-three", "resolved", "2020", LEGACY),
        )
        connection.execute(
            "INSERT INTO incident_events (id, incident_id, event_type, metadata,"
            " created_at, tenant_id) VALUES (?,?,?,?,?,?)",
            ("ev3", "i2", "created-three", "{}", "2020", LEGACY),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "app.sqlite"
    ApplicationDatabase(str(path)).initialize()
    _seed_legacy(path)
    result = run_migration(str(path), legacy_tenant_id=LEGACY)
    assert result.version == MIGRATION_VERSION
    _seed_second_tenant(path)
    return path


@pytest.fixture()
def conn(db: Path):
    connection = _connect(db)
    try:
        yield connection
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _snapshot(connection: sqlite3.Connection) -> dict[str, list[tuple]]:
    snapshot = {}
    for table in SNAPSHOT_TABLES:
        snapshot[table] = [tuple(row) for row in connection.execute(f"SELECT * FROM {table}")]
    return snapshot


def _row(connection: sqlite3.Connection, table: str, row_id: str) -> dict:
    row = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    assert row is not None, f"{table}.{row_id} missing"
    return dict(row)


def _insert_or_replace(connection: sqlite3.Connection, table: str, row: dict) -> None:
    columns = list(row)
    placeholders = ", ".join("?" for _ in columns)
    connection.execute(
        f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
        [row[column] for column in columns],
    )


def _expect_rejected(
    connection: sqlite3.Connection,
    sql: str,
    parameters: list | tuple,
    *,
    expected_message: str | None = None,
) -> None:
    """Assert the statement is rejected and *nothing* in the database changed."""
    before = _snapshot(connection)
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        connection.execute(sql, parameters)
    connection.rollback()
    message = str(excinfo.value)
    if expected_message is not None:
        assert message == expected_message
    # Generic messages must not leak tenant IDs, record IDs or business values.
    for leaked in (LEGACY, OTHER, "INC-", "T-", "INV-", "thread-", "i1", "inv1"):
        assert leaked not in message, message
    after = _snapshot(connection)
    assert after == before


def _insert_replacement(connection: sqlite3.Connection, table: str, source_id: str, **changes):
    row = _row(connection, table, source_id)
    row.update(changes)
    return row


# ---------------------------------------------------------------------------
# INSERT OR REPLACE — primary keys
# ---------------------------------------------------------------------------


PRIMARY_KEY_INSERT_CASES = [
    # Same tenant, victim with children.
    ("incidents", "i1", "title"),
    ("investigations", "inv1", "summary"),
    ("evidence", "e1", "content"),
    ("approvals", "a1", "approval_type"),
    ("resolutions", "r1", "resolution_summary"),
    ("incident_events", "ev1", "event_type"),
    # Same tenant, childless victim.
    ("incidents", "i4", "title"),
    ("investigations", "inv4", "summary"),
    ("tickets", "t1", "title"),
]


@pytest.mark.parametrize(("table", "victim_id", "mutated_column"), PRIMARY_KEY_INSERT_CASES)
def test_insert_or_replace_same_tenant_primary_key_is_rejected(
    conn, table, victim_id, mutated_column
):
    row = _insert_replacement(conn, table, victim_id, **{mutated_column: "replacement"})
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )
    # The victim row is byte-identical (tenant_id, id and children untouched).
    assert _row(conn, table, victim_id)[mutated_column] != "replacement"


CROSS_TENANT_INSERT_CASES = [
    ("incidents", "i3", "title"),
    ("incidents", "i5", "title"),
    ("tickets", "t2", "title"),
    ("investigations", "inv3", "summary"),
    ("investigations", "inv5", "summary"),
    ("evidence", "e2", "content"),
    ("approvals", "a2", "approval_type"),
    ("resolutions", "r2", "resolution_summary"),
    ("incident_events", "ev2", "event_type"),
]


@pytest.mark.parametrize(("table", "victim_id", "mutated_column"), CROSS_TENANT_INSERT_CASES)
def test_insert_or_replace_cross_tenant_primary_key_is_rejected(
    conn, table, victim_id, mutated_column
):
    row = _insert_replacement(
        conn,
        table,
        victim_id,
        tenant_id=LEGACY,
        **{mutated_column: "replacement"},
    )
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
    )
    assert _row(conn, table, victim_id)["tenant_id"] == OTHER


def test_insert_or_replace_cannot_replace_a_tenant(conn):
    before = _row(conn, "tenants", LEGACY)
    _expect_rejected(
        conn,
        "INSERT OR REPLACE INTO tenants (id, status, created_at) VALUES (?,?,?)",
        (LEGACY, "suspended", "2021"),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )
    assert _row(conn, "tenants", LEGACY) == before
    assert before["created_at"] != "2021"


# ---------------------------------------------------------------------------
# INSERT OR REPLACE — global UNIQUE business identifiers (new primary key)
# ---------------------------------------------------------------------------


UNIQUE_INSERT_CASES = [
    ("incidents", "i4", "incident_number", "INC-1"),
    ("tickets", "t1", "ticket_number", "T-3"),
    ("investigations", "inv2", "investigation_number", "INV-4"),
]


@pytest.mark.parametrize(("table", "source_id", "column", "conflicting_value"), UNIQUE_INSERT_CASES)
def test_insert_or_replace_same_tenant_unique_identifier_is_rejected(
    conn, table, source_id, column, conflicting_value
):
    """A different primary key must not let REPLACE delete the existing row."""
    row = _insert_replacement(conn, table, source_id, id=f"{source_id}-replacement")
    row[column] = conflicting_value
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    assert (
        conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE id = ?", (f"{source_id}-replacement",)
        ).fetchone()[0]
        == 0
    )


CROSS_TENANT_UNIQUE_CASES = [
    ("incidents", "i4", "incident_number", "INC-3"),
    ("tickets", "t1", "ticket_number", "T-2"),
    ("investigations", "inv2", "investigation_number", "INV-3"),
]


@pytest.mark.parametrize(
    ("table", "source_id", "column", "conflicting_value"), CROSS_TENANT_UNIQUE_CASES
)
def test_insert_or_replace_cross_tenant_unique_identifier_is_rejected(
    conn, table, source_id, column, conflicting_value
):
    # The proposal stays a valid *legacy* row (correct parent) so only the
    # global UNIQUE conflict can reject it.
    row = _insert_replacement(conn, table, source_id, id=f"{source_id}-replacement")
    row[column] = conflicting_value
    row["tenant_id"] = LEGACY
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )


# ---------------------------------------------------------------------------
# INSERT OR REPLACE — partial UNIQUE indexes on investigations
# ---------------------------------------------------------------------------


def _new_investigation(inv_id: str, number: str, incident_id: str, **overrides) -> dict:
    row = {
        "id": inv_id,
        "incident_id": incident_id,
        "investigation_number": number,
        "status": "started",
        "summary": None,
        "suspected_root_cause": None,
        "report": None,
        "thread_id": None,
        "workflow_status": None,
        "last_error": None,
        "planner_used": None,
        "planner_status": None,
        "planner_error": None,
        "started_at": "2020",
        "completed_at": None,
        "created_at": "2020",
        "updated_at": "2020",
        "tenant_id": LEGACY,
    }
    row.update(overrides)
    return row


def test_insert_or_replace_partial_thread_id_same_tenant_is_rejected(conn):
    row = _new_investigation("inv-new", "INV-NEW", "i2", thread_id="thread-legacy-1")
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO investigations ({', '.join(row)}) "
        f"VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )


def test_insert_or_replace_partial_thread_id_cross_tenant_is_rejected(conn):
    row = _new_investigation("inv-new", "INV-NEW", "i2", thread_id="thread-other-1")
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO investigations ({', '.join(row)}) "
        f"VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )


def test_insert_or_replace_partial_active_investigation_is_rejected(conn):
    """The predicate must be exact: i1 already has an active thread."""
    row = _new_investigation(
        "inv-new",
        "INV-NEW",
        "i1",
        thread_id="thread-new-1",
        workflow_status="running",
    )
    _expect_rejected(
        conn,
        f"INSERT OR REPLACE INTO investigations ({', '.join(row)}) "
        f"VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"thread_id": "thread-new-2", "workflow_status": "completed"},
        {"thread_id": None, "workflow_status": "running"},
        {"thread_id": None, "workflow_status": None},
    ],
)
def test_insert_outside_partial_index_predicates_is_allowed(conn, overrides):
    row = _new_investigation("inv-allowed", "INV-ALLOWED", "i2", **overrides)
    conn.execute(
        f"INSERT INTO investigations ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
    )
    count = conn.execute("SELECT COUNT(*) FROM investigations WHERE id = 'inv-allowed'").fetchone()[
        0
    ]
    assert count == 1
    conn.rollback()


# ---------------------------------------------------------------------------
# UPDATE OR REPLACE — primary-key collisions
# ---------------------------------------------------------------------------


UPDATE_PRIMARY_KEY_CASES = [
    ("incidents", "i4", "i2"),
    ("tickets", "t3", "t1"),
    ("investigations", "inv2", "inv4"),
    ("evidence", "e3", "e1"),
    ("approvals", "a3", "a1"),
    ("resolutions", "r3", "r1"),
    ("incident_events", "ev3", "ev1"),
]


@pytest.mark.parametrize(("table", "source_id", "victim_id"), UPDATE_PRIMARY_KEY_CASES)
def test_update_or_replace_same_tenant_primary_key_is_rejected(conn, table, source_id, victim_id):
    _expect_rejected(
        conn,
        f"UPDATE OR REPLACE {table} SET id = ? WHERE id = ?",
        (victim_id, source_id),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )
    assert _row(conn, table, source_id)["id"] == source_id
    assert _row(conn, table, victim_id)["id"] == victim_id


@pytest.mark.parametrize(
    ("table", "source_id", "victim_id"),
    [
        ("incidents", "i4", "i5"),
        ("tickets", "t3", "t2"),
        ("investigations", "inv2", "inv5"),
    ],
)
def test_update_or_replace_cross_tenant_primary_key_is_rejected(conn, table, source_id, victim_id):
    _expect_rejected(
        conn,
        f"UPDATE OR REPLACE {table} SET id = ? WHERE id = ?",
        (victim_id, source_id),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )
    assert _row(conn, table, victim_id)["tenant_id"] == OTHER


def test_update_or_replace_cannot_reassign_a_tenant_identity(conn):
    _expect_rejected(
        conn,
        "UPDATE OR REPLACE tenants SET id = ? WHERE id = ?",
        (LEGACY, OTHER),
    )
    assert _row(conn, "tenants", OTHER)["id"] == OTHER
    assert _row(conn, "tenants", LEGACY)["id"] == LEGACY


# ---------------------------------------------------------------------------
# UPDATE OR REPLACE — secondary UNIQUE targets
# ---------------------------------------------------------------------------


UPDATE_UNIQUE_CASES = [
    ("incidents", "i4", "incident_number", "INC-1"),
    ("incidents", "i4", "incident_number", "INC-3"),
    ("tickets", "t3", "ticket_number", "T-1"),
    ("tickets", "t3", "ticket_number", "T-2"),
    ("investigations", "inv2", "investigation_number", "INV-1"),
    ("investigations", "inv2", "investigation_number", "INV-3"),
]


@pytest.mark.parametrize(("table", "source_id", "column", "conflicting_value"), UPDATE_UNIQUE_CASES)
def test_update_or_replace_unique_identifier_is_rejected(
    conn, table, source_id, column, conflicting_value
):
    original = _row(conn, table, source_id)[column]
    _expect_rejected(
        conn,
        f"UPDATE OR REPLACE {table} SET {column} = ? WHERE id = ?",
        (conflicting_value, source_id),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    assert _row(conn, table, source_id)[column] == original


def test_update_or_replace_partial_thread_id_is_rejected(conn):
    _expect_rejected(
        conn,
        "UPDATE OR REPLACE investigations SET thread_id = ? WHERE id = ?",
        ("thread-legacy-1", "inv2"),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    assert _row(conn, "investigations", "inv2")["thread_id"] is None


def test_update_or_replace_partial_thread_id_cross_tenant_is_rejected(conn):
    _expect_rejected(
        conn,
        "UPDATE OR REPLACE investigations SET thread_id = ? WHERE id = ?",
        ("thread-other-1", "inv2"),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    assert _row(conn, "investigations", "inv2")["thread_id"] is None


def test_update_or_replace_partial_active_investigation_is_rejected(conn):
    _expect_rejected(
        conn,
        "UPDATE OR REPLACE investigations SET thread_id = ?, workflow_status = ? WHERE id = ?",
        ("thread-new-3", "running", "inv4"),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    row = _row(conn, "investigations", "inv4")
    assert row["thread_id"] is None
    assert row["workflow_status"] == "completed"


# ---------------------------------------------------------------------------
# Legitimate behavior
# ---------------------------------------------------------------------------


def test_ordinary_inserts_and_updates_still_work(conn):
    conn.execute(
        "INSERT INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("i9", "INC-9", "nine", "low", "low", "open", "2020", "2020", LEGACY),
    )
    conn.execute(
        "INSERT INTO tickets (id, ticket_number, incident_id, title, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("t9", "T-9", "i1", "nine", "low", "open", "2020", "2020", LEGACY),
    )
    # Non-conflicting unique value change.
    conn.execute("UPDATE incidents SET incident_number = 'INC-40' WHERE id = 'i4'")
    # Non-identity field changes, including a partial-index column leaving the
    # active-status set.
    conn.execute("UPDATE incidents SET title = 'renamed' WHERE id = 'i1'")
    conn.execute("UPDATE investigations SET workflow_status = 'completed' WHERE id = 'inv1'")
    conn.execute("UPDATE tenants SET status = 'suspended' WHERE id = ?", (OTHER,))
    conn.commit()

    assert _row(conn, "incidents", "i4")["incident_number"] == "INC-40"
    assert _row(conn, "incidents", "i1")["title"] == "renamed"
    assert _row(conn, "tenants", OTHER)["status"] == "suspended"


def test_update_or_replace_without_a_conflict_is_allowed(conn):
    """UPDATE OR REPLACE must keep working when no unique target collides."""
    conn.execute("UPDATE OR REPLACE incidents SET title = 'ok' WHERE id = 'i4'")
    conn.commit()
    assert _row(conn, "incidents", "i4")["title"] == "ok"


def test_update_reusing_a_rows_own_unique_values_is_allowed(conn):
    """The row being updated must be excluded from its own conflict check."""
    conn.execute(
        "UPDATE investigations SET investigation_number = 'INV-1', thread_id = ?,"
        " workflow_status = 'running' WHERE id = 'inv1'",
        ("thread-legacy-1",),
    )
    conn.execute("UPDATE incidents SET incident_number = 'INC-1' WHERE id = 'i1'")
    conn.execute("UPDATE tenants SET status = 'active' WHERE id = ?", (LEGACY,))
    conn.commit()

    investigation = _row(conn, "investigations", "inv1")
    assert investigation["investigation_number"] == "INV-1"
    assert investigation["thread_id"] == "thread-legacy-1"
    assert _row(conn, "incidents", "i1")["incident_number"] == "INC-1"


def test_replace_into_alias_is_rejected(conn):
    row = _insert_replacement(conn, "tickets", "t1", title="replacement")
    _expect_rejected(
        conn,
        f"REPLACE INTO tickets ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        list(row.values()),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )


def test_conflicting_ordinary_insert_raises_the_generic_trigger_error(conn):
    # Native UNIQUE errors are replaced by the guard's generic message; this is
    # the documented API-visible behavior change.
    _expect_rejected(
        conn,
        "INSERT INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("i9", "INC-1", "dup", "low", "low", "open", "2020", "2020", LEGACY),
        expected_message=CONFLICT_UNIQUE_MESSAGE,
    )
    _expect_rejected(
        conn,
        "INSERT INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("i1", "INC-9", "dup", "low", "low", "open", "2020", "2020", LEGACY),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )


def test_insert_or_ignore_and_upsert_are_also_rejected_on_conflict(conn):
    """Trigger guards cannot distinguish these from REPLACE; pinned behavior."""
    _expect_rejected(
        conn,
        "INSERT OR IGNORE INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("i1", "INC-9", "dup", "low", "low", "open", "2020", "2020", LEGACY),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )
    _expect_rejected(
        conn,
        "INSERT INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(id) DO UPDATE SET title = 'upserted'",
        ("i1", "INC-9", "dup", "low", "low", "open", "2020", "2020", LEGACY),
        expected_message=CONFLICT_PRIMARY_KEY_MESSAGE,
    )


def test_delete_releases_a_childless_primary_key(conn):
    """Documented limitation: DELETE + INSERT is a new record, not a transfer."""
    conn.execute("DELETE FROM incidents WHERE id = 'i4'")
    conn.execute(
        "INSERT INTO incidents (id, incident_number, title, severity, priority,"
        " status, created_at, updated_at, tenant_id) VALUES (?,?,?,?,?,?,?,?,?)",
        ("i4", "INC-4", "reborn", "low", "low", "open", "2020", "2020", LEGACY),
    )
    conn.commit()
    assert _row(conn, "incidents", "i4")["title"] == "reborn"


# ---------------------------------------------------------------------------
# Migration-level fail-closed checks
# ---------------------------------------------------------------------------


def test_unguarded_unique_index_fails_closed(db: Path):
    connection = _connect(db)
    try:
        connection.execute(
            "CREATE UNIQUE INDEX ux_incidents_title ON incidents(title) WHERE title IS NOT NULL"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="conflict targets"):
        run_migration(str(db), legacy_tenant_id=LEGACY)


def test_new_guarded_trigger_definitions_are_required(db: Path):
    connection = _connect(db)
    try:
        connection.execute("DROP TRIGGER trg_tenants_identity_update")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="missing triggers"):
        run_migration(str(db), legacy_tenant_id=LEGACY)


def test_weakened_tenants_identity_trigger_fails_closed(db: Path):
    """A weaker body that keeps the marker text is still rejected."""
    connection = _connect(db)
    try:
        connection.execute("DROP TRIGGER trg_tenants_identity_insert")
        connection.execute(
            "CREATE TRIGGER trg_tenants_identity_insert BEFORE INSERT ON tenants "
            "FOR EACH ROW BEGIN SELECT CASE WHEN 0 THEN "
            "RAISE(ABORT, 'conflict: primary key already exists') END; END"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(MigrationError, match="canonical definition"):
        run_migration(str(db), legacy_tenant_id=LEGACY)


def test_conflict_guards_are_part_of_the_checksum():
    definition = migrations.MIGRATION_DEFINITION
    assert "section=unique_conflict_targets" in definition
    assert "validate=insert-conflict-guards" in definition
    assert "validate=update-conflict-guards" in definition
    assert "validate=tenant-identity-immutability" in definition
    for name in ("trg_tenants_identity_insert", "trg_tenants_identity_update"):
        assert name in migrations.TRIGGER_ORDER
        assert migrations.TRIGGER_DEFINITIONS[name].strip() in definition
    assert "incidents: (id), (incident_number)" in definition
    assert "tenants: (id)" in definition
    assert "WHERE {alias}thread_id IS NOT NULL" in definition
    assert "validate=unique-conflict-targets" in definition
    assert "validate=unique-index-key-order" in definition
    assert "validate=unique-index-collation" in definition
