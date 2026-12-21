"""Additive, versioned SQLite migrations for OpsPilot.

Phase 26.2 introduces tenant ownership. This module provides the migration
framework and the v1 tenant-ownership migration. Migrations are never run
automatically by application startup; they are invoked explicitly by an
operator through the CLI entry point in this module.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from backend.app.auth.tenant import is_valid_tenant_id

# Keep the schema inline to avoid a migrations/persistence import cycle.
SCHEMA = """
PRAGMA foreign_keys = ON;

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
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    ticket_number TEXT NOT NULL UNIQUE,
    incident_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    assignee TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT,
    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT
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
    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    investigation_id TEXT NOT NULL,
    evidence_type TEXT NOT NULL,
    source TEXT,
    content TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (investigation_id) REFERENCES investigations(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    investigation_id TEXT,
    approval_type TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    decision_reason TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
    FOREIGN KEY (investigation_id) REFERENCES investigations(id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS resolutions (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    investigation_id TEXT,
    resolution_summary TEXT NOT NULL,
    resolution_details TEXT,
    resolved_by TEXT,
    resolution_status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT,
    FOREIGN KEY (investigation_id) REFERENCES investigations(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);
CREATE INDEX IF NOT EXISTS idx_incidents_severity ON incidents(severity);
CREATE INDEX IF NOT EXISTS idx_tickets_incident_id ON tickets(incident_id);
CREATE INDEX IF NOT EXISTS idx_investigations_incident_id ON investigations(incident_id);
CREATE INDEX IF NOT EXISTS idx_evidence_investigation_id ON evidence(investigation_id);
CREATE INDEX IF NOT EXISTS idx_approvals_incident_id ON approvals(incident_id);
CREATE INDEX IF NOT EXISTS idx_resolutions_incident_id ON resolutions(incident_id);

CREATE TABLE IF NOT EXISTS incident_events (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (incident_id) REFERENCES incidents(id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_incident_events_incident_id ON incident_events(incident_id);
"""
from backend.app.storage.backup import create_pre_migration_backup  # noqa: E402
from backend.app.storage.migration_constants import (  # noqa: E402
    CONFLICT_PRIMARY_KEY_MESSAGE,
    CONFLICT_UNIQUE_MESSAGE,
    MIGRATION_NAME,
    MIGRATION_VERSION,
    SENTRY_WEBHOOK_RECEIPTS_MIGRATION_NAME,
    SENTRY_WEBHOOK_RECEIPTS_MIGRATION_VERSION,
)
from backend.app.storage.settings import StorageSettings, get_storage_settings  # noqa: E402

HISTORICAL_INVESTIGATION_COLUMNS = {
    "thread_id": "TEXT",
    "workflow_status": "TEXT",
    "last_error": "TEXT",
    "planner_used": "INTEGER",
    "planner_status": "TEXT",
    "planner_error": "TEXT",
}

TENANT_TABLES = (
    "incidents",
    "tickets",
    "investigations",
    "evidence",
    "approvals",
    "resolutions",
    "incident_events",
)

# Global human-facing numbering columns that must stay UNIQUE across tenants for
# the lifetime of the baseline schema. v1 does not rebuild tables, so a missing
# uniqueness constraint on a pre-existing table must fail closed rather than be
# silently accepted.
NUMBERING_UNIQUE_COLUMNS: dict[str, str] = {
    "incidents": "incident_number",
    "tickets": "ticket_number",
    "investigations": "investigation_number",
}

# Partial UNIQUE indexes from earlier phases must survive the migration.
# They are also conflict targets: REPLACE must never delete a row through them.
ACTIVE_INVESTIGATION_STATUSES = ("created", "running", "awaiting_approval", "resuming")
_ACTIVE_STATUS_SQL_LIST = (
    "(" + ", ".join(f"'{value}'" for value in ACTIVE_INVESTIGATION_STATUSES) + ")"
)

PARTIAL_UNIQUE_INDEX_SQL: dict[str, str] = {
    "idx_investigations_thread_id": (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_investigations_thread_id "
        "ON investigations(thread_id) WHERE thread_id IS NOT NULL"
    ),
    "idx_investigations_active_thread": (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_investigations_active_thread "
        "ON investigations(incident_id) "
        f"WHERE thread_id IS NOT NULL AND workflow_status IN {_ACTIVE_STATUS_SQL_LIST}"
    ),
}

PARTIAL_UNIQUE_INDEXES = set(PARTIAL_UNIQUE_INDEX_SQL)


# ---------------------------------------------------------------------------
# Unique conflict targets
#
# SQLite's REPLACE conflict resolution deletes every row that conflicts with
# the new row *while* the statement runs. A BEFORE INSERT/UPDATE trigger
# observes the victim row before that deletion (verified against the bundled
# SQLite), so a trigger that aborts on any primary-key or UNIQUE conflict stops
# the deletion entirely.
#
# ``predicate`` mirrors the exact partial-index predicate, with ``{alias}``
# receiving the row qualifier (``prev.``, ``NEW.``) or an empty string when the
# definition is compared against the live schema. Only rows that the partial
# index itself covers can conflict, so the predicate is required on both sides
# of the comparison.
# ---------------------------------------------------------------------------

class UniqueConflictTarget(NamedTuple):
    columns: tuple[str, ...]
    predicate: str | None = None


# v1 only guarantees conflict coverage for the canonical schema: every key
# column compared with BINARY collation in ascending order. A unique index with
# any other effective equality semantics (NOCASE/RTRIM, DESC, an expression
# key, or a different predicate) cannot be reproduced by the trigger guards and
# must fail closed instead of being approximated.
CANONICAL_INDEX_COLLATION = "BINARY"
CANONICAL_INDEX_DESCENDING = False


class UniqueIndexKey(NamedTuple):
    """One key column of a unique index, as reported by PRAGMA index_xinfo."""

    column: str
    collation: str
    descending: bool


class UniqueIndexSpec(NamedTuple):
    """Complete equality semantics of one unique target.

    Two unique indexes guard the same conflicts only when the table, the
    ordered key columns, each key's collation and sort direction, and the exact
    partial-index predicate all match. Collation is part of the identity, so an
    index on the same columns with a different collation is a distinct target
    and can never disappear through set deduplication.
    """

    table: str
    keys: tuple[UniqueIndexKey, ...]
    predicate: str | None


UNIQUE_CONFLICT_TARGETS: dict[str, tuple[UniqueConflictTarget, ...]] = {
    "incidents": (
        UniqueConflictTarget(("id",)),
        UniqueConflictTarget(("incident_number",)),
    ),
    "tickets": (
        UniqueConflictTarget(("id",)),
        UniqueConflictTarget(("ticket_number",)),
    ),
    "investigations": (
        UniqueConflictTarget(("id",)),
        UniqueConflictTarget(("investigation_number",)),
        UniqueConflictTarget(("thread_id",), "{alias}thread_id IS NOT NULL"),
        UniqueConflictTarget(
            ("incident_id",),
            "{alias}thread_id IS NOT NULL AND {alias}workflow_status IN "
            f"{_ACTIVE_STATUS_SQL_LIST}",
        ),
    ),
    "evidence": (UniqueConflictTarget(("id",)),),
    "approvals": (UniqueConflictTarget(("id",)),),
    "resolutions": (UniqueConflictTarget(("id",)),),
    "incident_events": (UniqueConflictTarget(("id",)),),
    # tenants is a security boundary as well as a table: its primary-key
    # identity may never be replaced or reassigned.
    "tenants": (UniqueConflictTarget(("id",)),),
}

# Canonical tenant-ID constraint. This mirrors the Phase 26.1 Python validator
# ``^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`` exactly:
#   * NOT NULL and TEXT affinity are checked explicitly (a non-INTEGER PRIMARY
#     KEY column accepts NULL in SQLite unless guarded).
#   * Byte length is checked so non-ASCII and embedded NUL values cannot pass.
#   * ``instr(CAST(id AS BLOB), x'00') = 0`` rejects embedded NUL explicitly:
#     ``length()`` stops at NUL, so it can never be used alone for this check.
#   * GLOB rejects spaces, dots, slashes, backslashes, controls and all other
#     punctuation outside ``[A-Za-z0-9_-]``.
TENANTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (
        id IS NOT NULL
        AND typeof(id) = 'text'
        AND length(CAST(id AS BLOB)) BETWEEN 1 AND 64
        AND instr(CAST(id AS BLOB), x'00') = 0
        AND substr(id, 1, 1) GLOB '[A-Za-z0-9]'
        AND id NOT GLOB '*[^A-Za-z0-9_-]*'
    )
)
"""

TENANT_COLUMN_SQL: dict[str, str] = {
    table: (
        f"ALTER TABLE {table} ADD COLUMN tenant_id TEXT "
        "REFERENCES tenants(id) ON DELETE RESTRICT ON UPDATE RESTRICT"
    )
    for table in TENANT_TABLES
}

TENANT_INDEX_DEFINITIONS: tuple[tuple[str, str], ...] = (
    (
        "idx_tenants_status",
        "CREATE INDEX IF NOT EXISTS idx_tenants_status ON tenants(status)",
    ),
    *tuple(
        (
            f"idx_{table}_tenant_id",
            f"CREATE INDEX IF NOT EXISTS idx_{table}_tenant_id ON {table}(tenant_id)",
        )
        for table in TENANT_TABLES
    ),
    *tuple(
        (
            f"idx_{table}_tenant_incident",
            f"CREATE INDEX IF NOT EXISTS idx_{table}_tenant_incident "
            f"ON {table}(tenant_id, incident_id)",
        )
        for table in (
            "tickets",
            "investigations",
            "approvals",
            "resolutions",
            "incident_events",
        )
    ),
)

EXPECTED_TENANT_INDEXES = {name for name, _sql in TENANT_INDEX_DEFINITIONS}

ORIGINAL_INDEXES = {
    "idx_incidents_status",
    "idx_incidents_severity",
    "idx_tickets_incident_id",
    "idx_investigations_incident_id",
    "idx_evidence_investigation_id",
    "idx_approvals_incident_id",
    "idx_resolutions_incident_id",
    "idx_incident_events_incident_id",
    "idx_investigations_thread_id",
    "idx_investigations_active_thread",
}


# ---------------------------------------------------------------------------
# Trigger definitions
#
# Three guarantees are enforced with BEFORE INSERT / BEFORE UPDATE triggers on
# every tenant-owned table, plus identity triggers on the ``tenants`` authority
# table:
#
#   1. Tenant ownership is immutable once a row exists.
#      The UPDATE trigger rejects ``NEW.tenant_id IS NOT OLD.tenant_id``. The
#      INSERT trigger additionally rejects re-inserting an existing primary key
#      with a different tenant.
#   2. Investigation parentage is immutable. ``investigations.incident_id``
#      cannot change via UPDATE once the row exists.
#   3. Every primary key and UNIQUE target (including partial unique indexes) is
#      collision-guarded, so INSERT OR REPLACE / UPDATE OR REPLACE cannot delete
#      an existing row to make room for the new one. Triggers cannot distinguish
#      REPLACE from ordinary INSERT/UPDATE, therefore a conflicting ordinary
#      INSERT/UPDATE is also rejected with the (generic) trigger error instead
#      of SQLite's native UNIQUE error.
#
# Moving ownership between tenants therefore requires a future dedicated,
# audited, transactional transfer operation. Ordinary SQL cannot do it.
# ---------------------------------------------------------------------------

_TENANT_REQUIRED_CLAUSE = ("NEW.tenant_id IS NULL", "tenant_id is required")
_TENANT_IMMUTABLE_UPDATE_CLAUSE = (
    "NEW.tenant_id IS NOT OLD.tenant_id",
    "tenant_id is immutable",
)
_INCIDENT_IMMUTABLE_UPDATE_CLAUSE = (
    "NEW.incident_id IS NOT OLD.incident_id",
    "incident_id is immutable",
)


def _tenant_immutable_insert_clause(table: str) -> tuple[str, str]:
    return (
        f"EXISTS (SELECT 1 FROM {table} prev WHERE prev.id = NEW.id "
        "AND prev.tenant_id IS NOT NEW.tenant_id)",
        "tenant_id is immutable",
    )


def _incident_immutable_insert_clause() -> tuple[str, str]:
    return (
        "EXISTS (SELECT 1 FROM investigations prev WHERE prev.id = NEW.id "
        "AND prev.incident_id IS NOT NEW.incident_id)",
        "incident_id is immutable",
    )


_TENANT_IDENTITY_IMMUTABLE_UPDATE_CLAUSE = (
    "NEW.id IS NOT OLD.id",
    "tenant identity is immutable",
)


def _unique_conflict_clauses(table: str, event: str) -> list[tuple[str, str]]:
    """BEFORE INSERT/UPDATE guards for every unique target on ``table``.

    An INSERT is rejected when its proposed values match an existing row on any
    primary key or UNIQUE index. An UPDATE is rejected when NEW values match a
    *different* existing row (the row being updated is excluded by primary key).
    Messages never contain tenant IDs, record IDs or business identifiers.
    """
    clauses: list[tuple[str, str]] = []
    for target in UNIQUE_CONFLICT_TARGETS[table]:
        conditions = [f"prev.{column} IS NEW.{column}" for column in target.columns]
        if target.predicate is not None:
            conditions.append(target.predicate.format(alias="prev."))
        if event == "UPDATE":
            conditions.append("prev.id IS NOT OLD.id")
        condition = f"EXISTS (SELECT 1 FROM {table} prev WHERE {' AND '.join(conditions)})"
        if target.predicate is not None:
            condition = f"{target.predicate.format(alias='NEW.')} AND {condition}"
        message = (
            CONFLICT_PRIMARY_KEY_MESSAGE
            if target.columns == ("id",) and target.predicate is None
            else CONFLICT_UNIQUE_MESSAGE
        )
        clauses.append((condition, message))
    return clauses


def _tenant_consistency_clauses(table: str) -> list[tuple[str, str]]:
    """Parent/child tenant-consistency predicates for ``table``."""
    if table == "incidents":
        return [
            (
                "NOT EXISTS (SELECT 1 FROM tenants t WHERE t.id = NEW.tenant_id)",
                "unknown tenant",
            )
        ]
    if table == "evidence":
        return [
            (
                "NOT EXISTS (SELECT 1 FROM investigations inv "
                "WHERE inv.id = NEW.investigation_id "
                "AND inv.tenant_id = NEW.tenant_id)",
                "tenant mismatch: evidence -> investigations",
            )
        ]
    if table in ("approvals", "resolutions"):
        return [
            (
                "NOT EXISTS (SELECT 1 FROM incidents i WHERE i.id = NEW.incident_id "
                "AND i.tenant_id = NEW.tenant_id)",
                f"tenant mismatch: {table} -> incidents",
            ),
            (
                "NEW.investigation_id IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM investigations inv WHERE inv.id = NEW.investigation_id "
                "AND inv.incident_id = NEW.incident_id "
                "AND inv.tenant_id = NEW.tenant_id)",
                f"tenant mismatch: {table} -> investigations",
            ),
        ]
    return [
        (
            "NOT EXISTS (SELECT 1 FROM incidents i WHERE i.id = NEW.incident_id "
            "AND i.tenant_id = NEW.tenant_id)",
            f"tenant mismatch: {table} -> incidents",
        )
    ]


def _trigger_sql(
    table: str,
    name: str,
    event: str,
    clauses: list[tuple[str, str]],
) -> str:
    when_lines = "\n        ".join(
        f"WHEN {condition} THEN RAISE(ABORT, '{message}')" for condition, message in clauses
    )
    return (
        f"CREATE TRIGGER IF NOT EXISTS {name}\n"
        f"BEFORE {event} ON {table}\n"
        "FOR EACH ROW\n"
        "BEGIN\n"
        "    SELECT CASE\n"
        f"        {when_lines}\n"
        "    END;\n"
        "END"
    )


def _build_trigger_definitions() -> tuple[dict[str, str], tuple[str, ...]]:
    definitions: dict[str, str] = {}
    order: list[str] = []
    for table in TENANT_TABLES:
        insert_name = f"trg_{table}_tenant_insert"
        insert_clauses = [_TENANT_REQUIRED_CLAUSE, _tenant_immutable_insert_clause(table)]
        if table == "investigations":
            insert_clauses.append(_incident_immutable_insert_clause())
        insert_clauses.extend(_tenant_consistency_clauses(table))
        insert_clauses.extend(_unique_conflict_clauses(table, "INSERT"))
        definitions[insert_name] = _trigger_sql(table, insert_name, "INSERT", insert_clauses)
        order.append(insert_name)

        update_name = f"trg_{table}_tenant_update"
        update_clauses = [_TENANT_REQUIRED_CLAUSE, _TENANT_IMMUTABLE_UPDATE_CLAUSE]
        if table == "investigations":
            update_clauses.append(_INCIDENT_IMMUTABLE_UPDATE_CLAUSE)
        update_clauses.extend(_tenant_consistency_clauses(table))
        update_clauses.extend(_unique_conflict_clauses(table, "UPDATE"))
        definitions[update_name] = _trigger_sql(table, update_name, "UPDATE", update_clauses)
        order.append(update_name)

    # Tenant identity (primary key) is immutable and cannot be replaced.
    tenants_insert_name = "trg_tenants_identity_insert"
    definitions[tenants_insert_name] = _trigger_sql(
        "tenants",
        tenants_insert_name,
        "INSERT",
        _unique_conflict_clauses("tenants", "INSERT"),
    )
    order.append(tenants_insert_name)

    tenants_update_name = "trg_tenants_identity_update"
    definitions[tenants_update_name] = _trigger_sql(
        "tenants",
        tenants_update_name,
        "UPDATE",
        [
            _TENANT_IDENTITY_IMMUTABLE_UPDATE_CLAUSE,
            *_unique_conflict_clauses("tenants", "UPDATE"),
        ],
    )
    order.append(tenants_update_name)
    return definitions, tuple(order)


TRIGGER_DEFINITIONS, TRIGGER_ORDER = _build_trigger_definitions()
EXPECTED_TRIGGERS = set(TRIGGER_ORDER)


class MigrationError(Exception):
    """Raised when a migration cannot be applied safely."""


@dataclass
class MigrationResult:
    version: int
    checksum: str
    backup_path: Path | None = None
    row_counts: dict[str, int] = field(default_factory=dict)
    already_applied: bool = False


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


MIGRATION_V1_CHECKSUM: str | None = None

MIGRATIONS: dict[int, Migration] = {
    1: Migration(version=1, name=MIGRATION_NAME, checksum="pending"),
}

MIGRATION_DEFINITION: str = ""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_memory(db_path: str | Path) -> bool:
    return str(db_path).strip() == ":memory:"


def _connect(db_path: str | Path) -> sqlite3.Connection:
    if _is_memory(db_path):
        raise MigrationError("in-memory databases are not supported for migration")
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _column_info(conn: sqlite3.Connection, table: str) -> dict[str, sqlite3.Row]:
    return {str(r[1]): r for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _foreign_keys(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()


def _has_tenant_foreign_key(conn: sqlite3.Connection, table: str) -> bool:
    for row in _foreign_keys(conn, table):
        if row["from"] == "tenant_id" and row["table"] == "tenants" and row["to"] == "id":
            return True
    return False


def _has_foreign_key(
    conn: sqlite3.Connection, table: str, column: str, parent_table: str, parent_column: str = "id"
) -> bool:
    for row in _foreign_keys(conn, table):
        if row["from"] == column and row["table"] == parent_table and row["to"] == parent_column:
            return True
    return False


def _index_list(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return conn.execute(f"PRAGMA index_list({table})").fetchall()


def _index_columns(conn: sqlite3.Connection, index_name: str) -> list[str]:
    return [
        str(row[2])
        for row in conn.execute(f"PRAGMA index_info({index_name})").fetchall()
        if row[2] is not None
    ]


def _has_unique_index(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> bool:
    for row in _index_list(conn, table):
        # PRAGMA index_list columns: seq, name, unique, origin, partial
        if not int(row[2]):
            continue
        if _index_columns(conn, str(row[1])) == list(columns):
            return True
    return False


def _is_partial_index(conn: sqlite3.Connection, table: str, name: str) -> bool | None:
    for row in _index_list(conn, table):
        if str(row[1]) == name:
            return bool(int(row[4]))
    return None


def _normalize_sql(text: str) -> str:
    """Whitespace/case-insensitive form used for schema comparisons."""
    collapsed = " ".join(text.split())
    collapsed = re.sub(r"\bif\s+not\s+exists\b\s*", "", collapsed, flags=re.IGNORECASE)
    return collapsed.lower()


def _index_sql(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name = ?", (name,)
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def _partial_index_predicate(sql: str) -> str | None:
    match = re.search(r"\bwhere\b(.*)$", sql, flags=re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    return _normalize_sql(match.group(1))


def _index_key_specs(
    conn: sqlite3.Connection, table: str, index_name: str
) -> tuple[UniqueIndexKey, ...]:
    """Ordered key metadata for one unique index.

    ``PRAGMA index_xinfo`` rows with ``key = 0`` are auxiliary rowid/primary-key
    entries, not indexed key columns, and are ignored. Expression keys (``name``
    is NULL, ``cid = -2``) cannot be reproduced by the triggers, so they fail
    closed rather than being skipped or approximated.
    """
    keys: list[UniqueIndexKey] = []
    for row in conn.execute(f"PRAGMA index_xinfo({index_name})").fetchall():
        if not int(row["key"]):
            continue
        column = row["name"]
        if column is None:
            raise MigrationError(
                f"unique index {index_name} on {table} uses an expression key, "
                "which v1 cannot guard"
            )
        collation = row["coll"]
        if not isinstance(collation, str) or not collation:
            raise MigrationError(
                f"cannot determine the key collation of unique index {index_name} on {table}"
            )
        keys.append(
            UniqueIndexKey(
                column=str(column),
                collation=collation.upper(),
                descending=bool(int(row["desc"])),
            )
        )
    if not keys:
        raise MigrationError(f"unique index {index_name} on {table} has no key columns")
    return tuple(keys)


def _actual_unique_specs(conn: sqlite3.Connection, table: str) -> set[UniqueIndexSpec]:
    """Every primary-key/UNIQUE target that exists on ``table``.

    Key order, effective collation and sort direction come from
    ``PRAGMA index_xinfo`` (key columns only). Partial indexes contribute their
    *exact* predicate, taken verbatim from ``sqlite_master``, so the guards are
    compared against the real index rather than an approximation.
    """
    specs: set[UniqueIndexSpec] = set()
    for row in _index_list(conn, table):
        if not int(row[2]):
            continue
        name = str(row[1])
        keys = _index_key_specs(conn, table, name)
        predicate: str | None = None
        if int(row[4]):
            sql = _index_sql(conn, name)
            predicate = _partial_index_predicate(sql) if sql else None
            if predicate is None:
                raise MigrationError(
                    f"cannot determine the predicate of partial unique index {name}"
                )
        specs.add(UniqueIndexSpec(table, keys, predicate))
    return specs


def _canonical_unique_specs(table: str) -> set[UniqueIndexSpec]:
    return {
        UniqueIndexSpec(
            table,
            tuple(
                UniqueIndexKey(column, CANONICAL_INDEX_COLLATION, CANONICAL_INDEX_DESCENDING)
                for column in target.columns
            ),
            None if target.predicate is None else _normalize_sql(target.predicate.format(alias="")),
        )
        for target in UNIQUE_CONFLICT_TARGETS[table]
    }


def _validate_unique_index_semantics(conn: sqlite3.Connection) -> None:
    """Fail closed before DDL on indexes the BINARY guards cannot reproduce.

    This preflight runs on the seven baseline tables and, when it already
    exists, the ``tenants`` authority table. It runs before the pre-migration
    backup or any tenant DDL, so an unsupported collation, key order or
    expression leaves the stored schema and rows unchanged. Missing or extra
    BINARY targets are left to the full target-set comparison after DDL, which
    has the more specific diagnostics for them.
    """
    tables = list(TENANT_TABLES)
    if "tenants" in _tables(conn):
        tables.append("tenants")
    for table in tables:
        for spec in _actual_unique_specs(conn, table):
            for key in spec.keys:
                if key.collation != CANONICAL_INDEX_COLLATION or key.descending:
                    raise MigrationError(
                        f"{table} has unique constraints that do not match the canonical "
                        f"conflict targets (unsupported={spec})"
                    )


def _validate_unique_conflict_targets(conn: sqlite3.Connection) -> None:
    """Fail closed if a unique target exists that the triggers do not guard.

    Key order, effective collation, sort direction and the exact partial
    predicate all participate in the comparison instead of being normalized to
    the canonical BINARY form.
    """
    for table in (*TENANT_TABLES, "tenants"):
        actual = _actual_unique_specs(conn, table)
        expected = _canonical_unique_specs(table)
        if actual != expected:
            unguarded = sorted(actual - expected)
            missing = sorted(expected - actual)
            raise MigrationError(
                f"{table} has unique constraints that do not match the canonical "
                f"conflict targets (unguarded={unguarded}, missing={missing})"
            )


def _validate_existing_partial_schema(conn: sqlite3.Connection) -> None:
    """Fail closed for partially prepared tenant schemas that v1 cannot upgrade."""
    tables = _tables(conn)
    if "tenants" in tables:
        _validate_tenants_table(conn)
    for table in TENANT_TABLES:
        if table not in tables:
            continue
        columns = _columns(conn, table)
        if "tenant_id" not in columns:
            continue
        if not _has_tenant_foreign_key(conn, table):
            raise MigrationError(
                f"{table} already has tenant_id without the required "
                "REFERENCES tenants(id) constraint; v1 cannot safely upgrade it"
            )
        info = _column_info(conn, table)
        if str(info["tenant_id"][2]).upper() != "TEXT":
            raise MigrationError(f"{table}.tenant_id must use TEXT affinity")


def _validate_tenants_table(conn: sqlite3.Connection) -> None:
    if "tenants" not in _tables(conn):
        return
    columns = _columns(conn, "tenants")
    if not {"id", "status", "created_at"}.issubset(columns):
        raise MigrationError("tenants table missing required columns")

    # A tenant foreign key requires a TEXT, unique parent key. A table lacking
    # either cannot be corrected without a rebuild, so fail closed.
    info = _column_info(conn, "tenants")
    if str(info["id"][2]).upper() != "TEXT":
        raise MigrationError("tenants.id must use TEXT affinity")
    if not int(info["id"][5]) and not _has_unique_index(conn, "tenants", ("id",)):
        raise MigrationError("tenants.id must be PRIMARY KEY or UNIQUE")

    # Behavioral validation: the existing table must reject every invalid tenant
    # ID and accept a valid one. All changes are rolled back to a savepoint.
    probe = "opspilot-tenant-validation-probe-0123456789abcdef"
    invalid_values = [
        None,
        b"acme",
        b"a\x00b",
        "",
        " acme",
        "acme ",
        "ac me",
        "ac.me",
        "ac/me",
        "ac\\me",
        "ac\tme",
        "ac\nme",
        "ac'me",
        "ac;me",
        "abc\x00def",
        "\x00",
        "caf\u00e9",
        "a" * 65,
    ]
    conn.execute("SAVEPOINT tenant_table_validation")
    try:
        for value in invalid_values:
            try:
                conn.execute(
                    "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                    (value, "active", "2020-01-01T00:00:00+00:00"),
                )
            except sqlite3.Error:
                continue
            raise MigrationError(f"existing tenants table accepts invalid tenant id: {value!r}")
        if probe not in {r[0] for r in conn.execute("SELECT id FROM tenants").fetchall()}:
            conn.execute(
                "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
                (probe, "active", "2020-01-01T00:00:00+00:00"),
            )
    except Exception:
        conn.execute("ROLLBACK TO tenant_table_validation")
        conn.execute("RELEASE tenant_table_validation")
        raise
    conn.execute("ROLLBACK TO tenant_table_validation")
    conn.execute("RELEASE tenant_table_validation")


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _ensure_baseline_schema(conn: sqlite3.Connection) -> None:
    """Create the pre-tenant baseline schema if it is missing."""
    for stmt in SCHEMA.split(";"):
        statement = stmt.strip()
        if statement:
            conn.execute(statement)

    # Normalize historical investigation schema variations.
    if "investigations" in _tables(conn):
        columns = _columns(conn, "investigations")
        for column, ddl in HISTORICAL_INVESTIGATION_COLUMNS.items():
            if column not in columns:
                conn.execute(f"ALTER TABLE investigations ADD COLUMN {column} {ddl}")

    # Recreate the phase-11 unique indexes (idempotent).
    conn.execute("DROP INDEX IF EXISTS idx_investigations_active_incident")
    for name in ("idx_investigations_thread_id", "idx_investigations_active_thread"):
        conn.execute(PARTIAL_UNIQUE_INDEX_SQL[name])


def _ensure_schema_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )


def _check_versions(conn: sqlite3.Connection) -> tuple[int, dict[int, str]]:
    """Return (max_applied_version, {version: checksum})."""
    _ensure_schema_migrations_table(conn)
    rows = conn.execute(
        "SELECT version, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    versions = [int(r["version"]) for r in rows]
    checksums = {int(r["version"]): str(r["checksum"]) for r in rows}
    for version in versions:
        if version not in MIGRATIONS:
            raise MigrationError(f"unknown migration version recorded: {version}")
    if versions and max(versions) > MIGRATION_VERSION:
        raise MigrationError("newer migration version recorded than this build supports")
    max_version = max(versions) if versions else 0
    return max_version, checksums


def _create_tenants_table(conn: sqlite3.Connection) -> None:
    conn.execute(TENANTS_TABLE_SQL)


def _add_tenant_columns(conn: sqlite3.Connection) -> None:
    for table in TENANT_TABLES:
        if table not in _tables(conn):
            raise MigrationError(f"missing required table: {table}")
        if "tenant_id" not in _columns(conn, table):
            conn.execute(TENANT_COLUMN_SQL[table])


def _create_tenant_indexes(conn: sqlite3.Connection) -> None:
    for _name, statement in TENANT_INDEX_DEFINITIONS:
        conn.execute(statement)


def _provision_legacy_tenant(conn: sqlite3.Connection, legacy_tenant_id: str) -> None:
    exists = conn.execute("SELECT 1 FROM tenants WHERE id = ?", (legacy_tenant_id,)).fetchone()
    if exists is None:
        conn.execute(
            "INSERT INTO tenants (id, status, created_at) VALUES (?, ?, ?)",
            (legacy_tenant_id, "active", _utc_now()),
        )


def _backfill_incidents(conn: sqlite3.Connection, legacy_tenant_id: str) -> int:
    rows = conn.execute("SELECT id, tenant_id FROM incidents").fetchall()
    updated = 0
    for row in rows:
        if row["tenant_id"] is None:
            conn.execute(
                "UPDATE incidents SET tenant_id = ? WHERE id = ?",
                (legacy_tenant_id, row["id"]),
            )
            updated += 1
        elif row["tenant_id"] != legacy_tenant_id:
            if not is_valid_tenant_id(row["tenant_id"]):
                raise MigrationError("invalid tenant_id on existing incident row")
    return updated


def _backfill_tickets(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT id, incident_id, tenant_id FROM tickets").fetchall()
    updated = 0
    errors = 0
    for row in rows:
        parent = conn.execute(
            "SELECT tenant_id FROM incidents WHERE id = ?", (row["incident_id"],)
        ).fetchone()
        if parent is None or parent["tenant_id"] is None:
            errors += 1
            continue
        expected = parent["tenant_id"]
        if row["tenant_id"] is None:
            conn.execute("UPDATE tickets SET tenant_id = ? WHERE id = ?", (expected, row["id"]))
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(f"tickets backfill failed: {errors} orphan or inconsistent rows")
    return updated


def _backfill_investigations(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT id, incident_id, tenant_id FROM investigations").fetchall()
    updated = 0
    errors = 0
    for row in rows:
        parent = conn.execute(
            "SELECT tenant_id FROM incidents WHERE id = ?", (row["incident_id"],)
        ).fetchone()
        if parent is None or parent["tenant_id"] is None:
            errors += 1
            continue
        expected = parent["tenant_id"]
        if row["tenant_id"] is None:
            conn.execute(
                "UPDATE investigations SET tenant_id = ? WHERE id = ?",
                (expected, row["id"]),
            )
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(
            f"investigations backfill failed: {errors} orphan or inconsistent rows"
        )
    return updated


def _backfill_evidence(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT id, investigation_id, tenant_id FROM evidence").fetchall()
    updated = 0
    errors = 0
    for row in rows:
        parent = conn.execute(
            "SELECT tenant_id, incident_id FROM investigations WHERE id = ?",
            (row["investigation_id"],),
        ).fetchone()
        if parent is None or parent["tenant_id"] is None:
            errors += 1
            continue
        expected = parent["tenant_id"]
        if row["tenant_id"] is None:
            conn.execute("UPDATE evidence SET tenant_id = ? WHERE id = ?", (expected, row["id"]))
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(f"evidence backfill failed: {errors} orphan or inconsistent rows")
    return updated


def _backfill_approvals(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, incident_id, investigation_id, tenant_id FROM approvals"
    ).fetchall()
    updated = 0
    errors = 0
    for row in rows:
        incident = conn.execute(
            "SELECT tenant_id FROM incidents WHERE id = ?", (row["incident_id"],)
        ).fetchone()
        if incident is None or incident["tenant_id"] is None:
            errors += 1
            continue
        expected = incident["tenant_id"]
        if row["investigation_id"] is not None:
            investigation = conn.execute(
                "SELECT incident_id, tenant_id FROM investigations WHERE id = ?",
                (row["investigation_id"],),
            ).fetchone()
            if (
                investigation is None
                or investigation["incident_id"] != row["incident_id"]
                or investigation["tenant_id"] != expected
            ):
                errors += 1
                continue
        if row["tenant_id"] is None:
            conn.execute("UPDATE approvals SET tenant_id = ? WHERE id = ?", (expected, row["id"]))
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(f"approvals backfill failed: {errors} orphan or inconsistent rows")
    return updated


def _backfill_resolutions(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT id, incident_id, investigation_id, tenant_id FROM resolutions"
    ).fetchall()
    updated = 0
    errors = 0
    for row in rows:
        incident = conn.execute(
            "SELECT tenant_id FROM incidents WHERE id = ?", (row["incident_id"],)
        ).fetchone()
        if incident is None or incident["tenant_id"] is None:
            errors += 1
            continue
        expected = incident["tenant_id"]
        if row["investigation_id"] is not None:
            investigation = conn.execute(
                "SELECT incident_id, tenant_id FROM investigations WHERE id = ?",
                (row["investigation_id"],),
            ).fetchone()
            if (
                investigation is None
                or investigation["incident_id"] != row["incident_id"]
                or investigation["tenant_id"] != expected
            ):
                errors += 1
                continue
        if row["tenant_id"] is None:
            conn.execute("UPDATE resolutions SET tenant_id = ? WHERE id = ?", (expected, row["id"]))
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(f"resolutions backfill failed: {errors} orphan or inconsistent rows")
    return updated


def _backfill_incident_events(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT id, incident_id, tenant_id FROM incident_events").fetchall()
    updated = 0
    errors = 0
    for row in rows:
        incident = conn.execute(
            "SELECT tenant_id FROM incidents WHERE id = ?", (row["incident_id"],)
        ).fetchone()
        if incident is None or incident["tenant_id"] is None:
            errors += 1
            continue
        expected = incident["tenant_id"]
        if row["tenant_id"] is None:
            conn.execute(
                "UPDATE incident_events SET tenant_id = ? WHERE id = ?",
                (expected, row["id"]),
            )
            updated += 1
        elif row["tenant_id"] != expected:
            errors += 1
    if errors:
        raise MigrationError(
            f"incident_events backfill failed: {errors} orphan or inconsistent rows"
        )
    return updated


def _create_triggers(conn: sqlite3.Connection) -> None:
    """Create tenant triggers in canonical order, after backfill only."""
    for name in TRIGGER_ORDER:
        conn.execute(TRIGGER_DEFINITIONS[name])


def _validate_schema_objects(conn: sqlite3.Connection) -> None:
    tables = _tables(conn)
    required_tables = set(TENANT_TABLES) | {"tenants", "schema_migrations"}
    missing_tables = required_tables - tables
    if missing_tables:
        raise MigrationError(f"missing tables: {sorted(missing_tables)}")
    for table in TENANT_TABLES:
        info = _column_info(conn, table)
        if "tenant_id" not in info:
            raise MigrationError(f"missing tenant_id column on {table}")
        if str(info["tenant_id"][2]).upper() != "TEXT":
            raise MigrationError(f"{table}.tenant_id must use TEXT affinity")
        if not _has_tenant_foreign_key(conn, table):
            raise MigrationError(f"missing tenant foreign key on {table}.tenant_id -> tenants.id")
    # tenants columns
    tenant_cols = _columns(conn, "tenants")
    if not {"id", "status", "created_at"}.issubset(tenant_cols):
        raise MigrationError("tenants table missing required columns")
    _validate_tenants_table(conn)

    trigger_rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
    ).fetchall()
    trigger_sql = {str(r[0]): str(r[1]) for r in trigger_rows}
    missing_triggers = EXPECTED_TRIGGERS - set(trigger_sql)
    if missing_triggers:
        raise MigrationError(f"missing triggers: {sorted(missing_triggers)}")

    # Existence is not enough: a trigger whose body was replaced with a weaker
    # one must fail closed too.
    for table in TENANT_TABLES:
        for name in (f"trg_{table}_tenant_insert", f"trg_{table}_tenant_update"):
            body = trigger_sql[name].upper()
            if "TENANT_ID IS IMMUTABLE" not in body:
                raise MigrationError(f"trigger {name} lost its tenant immutability guard")
            if table == "investigations" and "INCIDENT_ID IS IMMUTABLE" not in body:
                raise MigrationError(f"trigger {name} lost its incident_id immutability guard")
            if CONFLICT_PRIMARY_KEY_MESSAGE.upper() not in body:
                raise MigrationError(f"trigger {name} lost its primary key conflict guard")
            if len(UNIQUE_CONFLICT_TARGETS[table]) > 1 and (
                CONFLICT_UNIQUE_MESSAGE.upper() not in body
            ):
                raise MigrationError(f"trigger {name} lost its unique conflict guard")

    for name in ("trg_tenants_identity_insert", "trg_tenants_identity_update"):
        body = trigger_sql[name].upper()
        if CONFLICT_PRIMARY_KEY_MESSAGE.upper() not in body:
            raise MigrationError(f"trigger {name} lost its primary key conflict guard")
    if "TENANT IDENTITY IS IMMUTABLE" not in trigger_sql["trg_tenants_identity_update"].upper():
        raise MigrationError(
            "trigger trg_tenants_identity_update lost its tenant identity immutability guard"
        )

    # The trigger bodies must be byte-for-byte equivalent (after normalization)
    # to the canonical definitions, so no guard clause can be silently dropped.
    for name in TRIGGER_ORDER:
        if _normalize_sql(trigger_sql[name]) != _normalize_sql(TRIGGER_DEFINITIONS[name]):
            raise MigrationError(f"trigger {name} does not match the canonical definition")

    indexes = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    missing_indexes = (ORIGINAL_INDEXES | EXPECTED_TENANT_INDEXES) - indexes
    if missing_indexes:
        raise MigrationError(f"missing indexes: {sorted(missing_indexes)}")

    # Partial UNIQUE indexes from earlier phases must remain UNIQUE and partial.
    for name in sorted(PARTIAL_UNIQUE_INDEXES):
        table = "investigations"
        partial = _is_partial_index(conn, table, name)
        if partial is None:
            raise MigrationError(f"missing partial unique index: {name}")
        if not partial:
            raise MigrationError(f"index {name} is no longer partial")
        if not any(str(row[1]) == name and int(row[2]) for row in _index_list(conn, table)):
            raise MigrationError(f"index {name} is no longer UNIQUE")

    # Global human-facing numbering must stay UNIQUE (never tenant-scoped).
    for table, column in NUMBERING_UNIQUE_COLUMNS.items():
        if not _has_unique_index(conn, table, (column,)):
            raise MigrationError(f"missing global UNIQUE constraint on {table}.{column}")

    # Every unique target must be exactly the canonical, trigger-guarded set.
    _validate_unique_conflict_targets(conn)

    # Parent-child protections for baseline relationships.
    parent_checks = [
        ("tickets", "incident_id", "incidents"),
        ("investigations", "incident_id", "incidents"),
        ("evidence", "investigation_id", "investigations"),
        ("approvals", "incident_id", "incidents"),
        ("resolutions", "incident_id", "incidents"),
        ("incident_events", "incident_id", "incidents"),
    ]
    for table, column, parent in parent_checks:
        if not _has_foreign_key(conn, table, column, parent):
            raise MigrationError(f"missing parent foreign key on {table}.{column} -> {parent}.id")
    for table, column in (
        ("approvals", "investigation_id"),
        ("resolutions", "investigation_id"),
    ):
        # Optional relationship: validate only when the column is non-null in a
        # row; schema-level FK existence is still required.
        if not _has_foreign_key(conn, table, column, "investigations"):
            raise MigrationError(
                f"missing optional parent foreign key on {table}.{column} -> investigations.id"
            )


def _verify_post_migration(conn: sqlite3.Connection, before_counts: dict[str, int]) -> None:
    # Every row must have tenant_id.
    for table in TENANT_TABLES:
        null_count = int(
            conn.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id IS NULL").fetchone()[0]
        )
        if null_count:
            raise MigrationError(f"{table} has {null_count} rows without tenant_id")
        # tenants reference validity is covered by FK check, but verify explicitly.
        orphan_tenants = int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} t LEFT JOIN tenants tn "
                f"ON tn.id = t.tenant_id WHERE tn.id IS NULL"
            ).fetchone()[0]
        )
        if orphan_tenants:
            raise MigrationError(f"{table} has {orphan_tenants} rows with unknown tenant")

    # Child-parent tenant consistency.
    checks = [
        (
            "tickets",
            "SELECT COUNT(*) FROM tickets t JOIN incidents i ON i.id=t.incident_id "
            "WHERE i.tenant_id IS NULL OR t.tenant_id != i.tenant_id",
        ),
        (
            "investigations",
            "SELECT COUNT(*) FROM investigations inv JOIN incidents i ON i.id=inv.incident_id "
            "WHERE i.tenant_id IS NULL OR inv.tenant_id != i.tenant_id",
        ),
        (
            "evidence",
            "SELECT COUNT(*) FROM evidence e JOIN investigations inv ON inv.id=e.investigation_id "
            "WHERE inv.tenant_id IS NULL OR e.tenant_id != inv.tenant_id",
        ),
        (
            "approvals",
            "SELECT COUNT(*) FROM approvals a JOIN incidents i ON i.id=a.incident_id "
            "WHERE i.tenant_id IS NULL OR a.tenant_id != i.tenant_id",
        ),
        (
            "resolutions",
            "SELECT COUNT(*) FROM resolutions r JOIN incidents i ON i.id=r.incident_id "
            "WHERE i.tenant_id IS NULL OR r.tenant_id != i.tenant_id",
        ),
        (
            "incident_events",
            "SELECT COUNT(*) FROM incident_events e JOIN incidents i ON i.id=e.incident_id "
            "WHERE i.tenant_id IS NULL OR e.tenant_id != i.tenant_id",
        ),
    ]
    for name, sql in checks:
        count = int(conn.execute(sql).fetchone()[0])
        if count:
            raise MigrationError(f"{name} has {count} tenant mismatches")

    # Nullable investigation relationships.
    for table in ("approvals", "resolutions"):
        bad = int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} x "
                "WHERE x.investigation_id IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM investigations inv WHERE inv.id = x.investigation_id "
                "AND inv.incident_id = x.incident_id AND inv.tenant_id = x.tenant_id)"
            ).fetchone()[0]
        )
        if bad:
            raise MigrationError(f"{table} has {bad} invalid investigation relationships")

    # Foreign keys.
    fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_rows:
        raise MigrationError(f"foreign_key_check failed: {len(fk_rows)} rows")

    # Integrity.
    db_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if str(db_integrity) != "ok":
        raise MigrationError(f"integrity_check failed: {db_integrity}")

    # Row counts preserved.
    for table, before in before_counts.items():
        after = _count(conn, table)
        if after != before:
            raise MigrationError(f"row count changed for {table}: {before} -> {after}")

    _validate_schema_objects(conn)


def _run_single_migration(
    conn: sqlite3.Connection,
    version: int,
    path: Path,
    backup_path: Path | None,
    before_counts: dict[str, int],
    legacy_tenant_id: str | None,
    total_rows: int,
) -> tuple[MigrationResult, Path | None]:
    """Run a single migration version."""
    migration = MIGRATIONS[version]
    migration_name = migration.name
    migration_checksum = migration.checksum

    if version == 1:
        # v1 DDL.
        _create_tenants_table(conn)
        _add_tenant_columns(conn)
        _create_tenant_indexes(conn)

        # Backfill if legacy records exist.
        if total_rows > 0 and legacy_tenant_id is not None:
            _provision_legacy_tenant(conn, legacy_tenant_id)
            _backfill_incidents(conn, legacy_tenant_id)
            _backfill_tickets(conn)
            _backfill_investigations(conn)
            _backfill_evidence(conn)
            _backfill_approvals(conn)
            _backfill_resolutions(conn)
            _backfill_incident_events(conn)

        # Triggers after backfill.
        _create_triggers(conn)

        # Record migration.
        conn.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
            "VALUES (?, ?, ?, ?)",
            (version, migration_name, migration_checksum, _utc_now()),
        )

        # Pre-commit verification.
        _verify_post_migration(conn, before_counts)

    elif version == 2:
        # v2 DDL: tenant retrieval settings table.
        conn.execute(TENANT_RETRIEVAL_SETTINGS_TABLE_SQL)
        conn.execute(TENANT_RETRIEVAL_SETTINGS_INDEX_SQL[1])

        # Record migration.
        conn.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
            "VALUES (?, ?, ?, ?)",
            (version, migration_name, migration_checksum, _utc_now()),
        )

        # Pre-commit verification for v2.
        _verify_post_migration_v2(conn)

    elif version == 3:
        # v3 DDL: sentry_webhook_receipts table for durable idempotent ingestion.
        conn.executescript(SENTRY_WEBHOOK_RECEIPTS_TABLE_SQL)

        # Record migration.
        conn.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
            "VALUES (?, ?, ?, ?)",
            (version, MIGRATIONS[version].name, MIGRATIONS[version].checksum, _utc_now()),
        )

        # Pre-commit verification. The receipts table is additive and touches no
        # existing customer record, so the v1 post-migration guarantees still
        # apply unchanged.
        _verify_post_migration(conn, before_counts)

    else:
        raise MigrationError(f"unsupported migration version: {version}")

    conn.commit()

    # Post-commit read-only checks (additional defense).
    verify_conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        verify_conn.row_factory = sqlite3.Row
        if verify_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("post-commit integrity check failed")
        if verify_conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationError("post-commit foreign key check failed")
    finally:
        verify_conn.close()

    _vc = _connect(path)
    try:
        row_counts = {t: _count(_vc, t) for t in TENANT_TABLES}
    finally:
        _vc.close()

    return MigrationResult(
        version=version,
        checksum=migration_checksum,
        backup_path=backup_path,
        row_counts=row_counts,
        already_applied=False,
    ), path


def _verify_post_migration_v2(conn: sqlite3.Connection) -> None:
    """Verify v2 migration: tenant_retrieval_settings table exists with correct schema."""
    tables = _tables(conn)
    if "tenant_retrieval_settings" not in tables:
        raise MigrationError("missing tenant_retrieval_settings table")

    # Check columns.
    columns = _columns(conn, "tenant_retrieval_settings")
    required_columns = {"tenant_id", "retrieval_enabled", "updated_at", "updated_by"}
    if not required_columns.issubset(columns):
        raise MigrationError(
            f"tenant_retrieval_settings missing required columns: {required_columns - columns}"
        )

    # Check FK to tenants.
    fks = _foreign_keys(conn, "tenant_retrieval_settings")
    has_tenant_fk = any(
        row["from"] == "tenant_id" and row["table"] == "tenants" and row["to"] == "id"
        for row in fks
    )
    if not has_tenant_fk:
        raise MigrationError("missing FK tenant_retrieval_settings.tenant_id -> tenants.id")

    # Check CHECK constraints on retrieval_enabled.
    # Note: SQLite doesn't expose CHECK constraints via PRAGMA, so we verify via insert test.
    # First, ensure a valid tenant exists in the tenants table for FK test.
    conn.execute("SAVEPOINT v2_check_constraints")
    try:
        # Insert a valid test tenant (using a valid tenant ID format).
        # The tenant ID must match the tenants table CHECK constraint.
        test_tenant_id = "v2checktenant"
        conn.execute(
            "INSERT OR IGNORE INTO tenants (id, status, created_at) "
            "VALUES (?, 'active', '2020-01-01T00:00:00+00:00')",
            (test_tenant_id,),
        )
        # Verify tenant was inserted.
        tenant_exists = conn.execute(
            "SELECT 1 FROM tenants WHERE id = ?", (test_tenant_id,)
        ).fetchone()
        if tenant_exists is None:
            raise MigrationError(f"failed to insert test tenant {test_tenant_id}")

        # Valid values should work.
        conn.execute(
            "INSERT INTO tenant_retrieval_settings "
            "(tenant_id, retrieval_enabled, updated_at, updated_by) "
            "VALUES (?, 0, '2020-01-01T00:00:00+00:00', 'migration-test')",
            (test_tenant_id,),
        )
        # Insert second test tenant for second settings row.
        test_tenant_id_2 = test_tenant_id + "2"
        conn.execute(
            "INSERT OR IGNORE INTO tenants (id, status, created_at) "
            "VALUES (?, 'active', '2020-01-01T00:00:00+00:00')",
            (test_tenant_id_2,),
        )
        conn.execute(
            "INSERT INTO tenant_retrieval_settings "
            "(tenant_id, retrieval_enabled, updated_at, updated_by) "
            "VALUES (?, 1, '2020-01-01T00:00:00+00:00', 'migration-test')",
            (test_tenant_id_2,),
        )
        # Invalid value should fail.
        test_tenant_id_3 = test_tenant_id + "3"
        conn.execute(
            "INSERT OR IGNORE INTO tenants (id, status, created_at) "
            "VALUES (?, 'active', '2020-01-01T00:00:00+00:00')",
            (test_tenant_id_3,),
        )
        try:
            conn.execute(
                "INSERT INTO tenant_retrieval_settings "
                "(tenant_id, retrieval_enabled, updated_at, updated_by) "
                "VALUES (?, 2, '2020-01-01T00:00:00+00:00', 'migration-test')",
                (test_tenant_id_3,),
            )
            raise MigrationError(
                "tenant_retrieval_settings.check constraint not enforced: accepted invalid value 2"
            )
        except sqlite3.IntegrityError:
            pass  # Expected
    except Exception:
        conn.execute("ROLLBACK TO v2_check_constraints")
        conn.execute("RELEASE v2_check_constraints")
        raise
    conn.execute("ROLLBACK TO v2_check_constraints")
    conn.execute("RELEASE v2_check_constraints")

    # Check index exists.
    indexes = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    if "idx_tenant_retrieval_settings_updated_at" not in indexes:
        raise MigrationError("missing idx_tenant_retrieval_settings_updated_at index")


def run_migration(
    db_path: str | Path,
    legacy_tenant_id: str | None = None,
    *,
    settings: StorageSettings | None = None,
) -> MigrationResult:
    """Apply (or verify) all migrations up to MIGRATION_VERSION on ``db_path``."""
    if db_path is None or not str(db_path).strip():
        raise MigrationError("database path is required for migration")
    if _is_memory(db_path):
        raise MigrationError("in-memory databases are not supported for migration")
    if legacy_tenant_id is None:
        if settings is None:
            settings = get_storage_settings()
        legacy_tenant_id = settings.legacy_tenant_id

    path = Path(db_path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create an empty database file so baseline schema can be prepared.
        conn = sqlite3.connect(str(path))
        conn.close()

    conn = _connect(path)
    backup_path: Path | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")

        # Baseline schema preparation (inside the same transaction).
        _ensure_baseline_schema(conn)
        _ensure_schema_migrations_table(conn)
        _validate_existing_partial_schema(conn)

        # Fail closed before any backup or tenant DDL if a unique index uses
        # comparison semantics the BINARY trigger guards cannot reproduce.
        _validate_unique_index_semantics(conn)

        already_applied_max, _ = _check_versions(conn)

        # Count only the seven pre-existing tenant-owned tables. The new
        # tenants registry may legitimately gain the legacy tenant row.
        before_counts = {table: _count(conn, table) for table in TENANT_TABLES}

        # Validate legacy tenant configuration before changing tenant schema.
        total_rows = sum(before_counts.get(t, 0) for t in TENANT_TABLES)
        if total_rows > 0:
            if legacy_tenant_id is None:
                raise MigrationError(
                    "OPSPILOT_LEGACY_TENANT_ID is required for databases with existing records"
                )
            if not is_valid_tenant_id(legacy_tenant_id):
                raise MigrationError("OPSPILOT_LEGACY_TENANT_ID is invalid")
        else:
            # Empty database: do not invent a tenant. Ignore any provided value.
            legacy_tenant_id = None

        # If already at latest version, verify and return.
        if already_applied_max >= MIGRATION_VERSION:
            if already_applied_max > MIGRATION_VERSION:
                raise MigrationError("newer migration version recorded than this build supports")
            # Verify all migrations up to current version.
            for version in range(1, MIGRATION_VERSION + 1):
                recorded_checksum = conn.execute(
                    "SELECT checksum FROM schema_migrations WHERE version = ?", (version,)
                ).fetchone()
                if recorded_checksum is None:
                    raise MigrationError(f"missing migration record for version {version}")
                if str(recorded_checksum[0]) != MIGRATIONS[version].checksum:
                    raise MigrationError(f"migration checksum mismatch for version {version}")
            _validate_schema_objects(conn)
            _verify_post_migration(conn, {t: _count(conn, t) for t in TENANT_TABLES})
            if MIGRATION_VERSION >= 2:
                _verify_post_migration_v2(conn)
            conn.commit()
            return MigrationResult(
                version=MIGRATION_VERSION,
                checksum=MIGRATIONS[MIGRATION_VERSION].checksum,
                backup_path=None,
                row_counts={t: _count(conn, t) for t in TENANT_TABLES},
                already_applied=True,
            )

        # Backup before DDL. Use a separate connection for the backup API so the
        # migration's write lock is not held by the backup source.
        backup_source = _connect(path)
        try:
            backup_path = create_pre_migration_backup(
                path, version=MIGRATION_VERSION, source_connection=backup_source
            )
        finally:
            backup_source.close()

        # Apply migrations sequentially from (already_applied_max + 1) to MIGRATION_VERSION.
        # For v1, we need the full before_counts. For v2+, we just need to verify.
        v1_before_counts = (
            before_counts
            if already_applied_max < 1
            else {t: _count(conn, t) for t in TENANT_TABLES}
        )

        for version in range(already_applied_max + 1, MIGRATION_VERSION + 1):
            if version == 1:
                _create_tenants_table(conn)
                _add_tenant_columns(conn)
                _create_tenant_indexes(conn)

                # Backfill if legacy records exist.
                if total_rows > 0 and legacy_tenant_id is not None:
                    _provision_legacy_tenant(conn, legacy_tenant_id)
                    _backfill_incidents(conn, legacy_tenant_id)
                    _backfill_tickets(conn)
                    _backfill_investigations(conn)
                    _backfill_evidence(conn)
                    _backfill_approvals(conn)
                    _backfill_resolutions(conn)
                    _backfill_incident_events(conn)

                # Triggers after backfill.
                _create_triggers(conn)

                # Record migration.
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    (version, MIGRATIONS[version].name, MIGRATIONS[version].checksum, _utc_now()),
                )

                # Pre-commit verification.
                _verify_post_migration(conn, v1_before_counts)

            elif version == 2:
                # v2 DDL: tenant retrieval settings table.
                conn.execute(TENANT_RETRIEVAL_SETTINGS_TABLE_SQL)
                conn.execute(TENANT_RETRIEVAL_SETTINGS_INDEX_SQL[1])

                # Record migration.
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    (version, MIGRATIONS[version].name, MIGRATIONS[version].checksum, _utc_now()),
                )

                # Pre-commit verification for v2.
                _verify_post_migration_v2(conn)

            elif version == 3:
                # v3 DDL: sentry_webhook_receipts table for durable idempotent
                # ingestion. Additive: no existing customer record is touched.
                conn.executescript(SENTRY_WEBHOOK_RECEIPTS_TABLE_SQL)

                # Record migration.
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum, applied_at) "
                    "VALUES (?, ?, ?, ?)",
                    (version, MIGRATIONS[version].name, MIGRATIONS[version].checksum, _utc_now()),
                )

                # Pre-commit verification. The receipts table is additive and
                # touches no existing customer record, so the v1 post-migration
                # guarantees still apply unchanged.
                _verify_post_migration(conn, v1_before_counts)

            else:
                raise MigrationError(f"unsupported migration version: {version}")

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    # Post-commit read-only checks (additional defense).
    verify_conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        verify_conn.row_factory = sqlite3.Row
        if verify_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise MigrationError("post-commit integrity check failed")
        if verify_conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationError("post-commit foreign key check failed")
    finally:
        verify_conn.close()

    _vc = _connect(path)
    try:
        row_counts = {t: _count(_vc, t) for t in TENANT_TABLES}
    finally:
        _vc.close()
    return MigrationResult(
        version=MIGRATION_VERSION,
        checksum=MIGRATIONS[MIGRATION_VERSION].checksum,
        backup_path=backup_path,
        row_counts=row_counts,
        already_applied=False,
    )


# Logical version of the backfill algorithm. Bump this whenever the *semantics*
# of any _backfill_* function change, so the migration checksum changes even if
# the SQL DDL did not. It is part of the canonical definition.
BACKFILL_ALGORITHM_VERSION = 1

# Ordered backfill algorithm identifiers. The exact ordering matters: each
# child derives its tenant from an already-backfilled parent.
BACKFILL_STEPS = (
    "provision_legacy_tenant",
    "backfill_incidents",
    "backfill_tickets",
    "backfill_investigations",
    "backfill_evidence",
    "backfill_approvals",
    "backfill_resolutions",
    "backfill_incident_events",
)

# Post-migration guarantees that must hold for the checksum to identify a
# complete migration.
VALIDATION_MARKERS = (
    "validation=post-migration-v1",
    "validate=all-tenant-id-columns",
    "validate=tenant-foreign-keys",
    "validate=tenant-indexes",
    "validate=tenant-insert-and-update-triggers",
    "validate=tenant-and-parent-immutability",
    "validate=original-indexes",
    "validate=partial-unique-indexes",
    "validate=global-numbering-uniqueness",
    "validate=unique-conflict-targets",
    "validate=unique-index-key-order",
    "validate=unique-index-collation",
    "validate=insert-conflict-guards",
    "validate=update-conflict-guards",
    "validate=tenant-identity-immutability",
)


def build_migration_definition() -> str:
    """Return the canonical, deterministic v1 migration definition.

    The definition is assembled from the same ordered SQL constants the
    migration executes, so changing any executed statement (or its order),
    the version identifier, a backfill step, or a validation guarantee changes
    the checksum. Nothing here depends on ``inspect.getsource`` formatting.
    """
    parts = [
        "opspilot-tenant-ownership-migration",
        f"version={MIGRATION_VERSION}",
        f"name={MIGRATION_NAME}",
        "section=tenants_table",
        TENANTS_TABLE_SQL.strip(),
        "section=tenant_columns",
        *[TENANT_COLUMN_SQL[table].strip() for table in TENANT_TABLES],
        "section=tenant_indexes",
        *[sql.strip() for _name, sql in TENANT_INDEX_DEFINITIONS],
        "section=partial_unique_indexes",
        *[PARTIAL_UNIQUE_INDEX_SQL[name].strip() for name in sorted(PARTIAL_UNIQUE_INDEX_SQL)],
        "section=unique_conflict_targets",
        *[
            f"{table}: "
            + ", ".join(
                "("
                + ", ".join(target.columns)
                + ")"
                + ("" if target.predicate is None else f" WHERE {target.predicate}")
                for target in UNIQUE_CONFLICT_TARGETS[table]
            )
            for table in (*TENANT_TABLES, "tenants")
        ],
        "section=triggers",
        *[TRIGGER_DEFINITIONS[name].strip() for name in TRIGGER_ORDER],
        "section=backfill",
        f"algorithm_version={BACKFILL_ALGORITHM_VERSION}",
        *BACKFILL_STEPS,
        "section=validation",
        *VALIDATION_MARKERS,
    ]
    return "\n".join(parts)


MIGRATION_DEFINITION = build_migration_definition()
MIGRATION_V1_CHECKSUM = _sha256_text(MIGRATION_DEFINITION)
MIGRATIONS[1] = Migration(
    version=1,
    name=MIGRATION_NAME,
    checksum=MIGRATION_V1_CHECKSUM,
)


# =============================================================================
# Migration v2: Tenant retrieval settings
# =============================================================================
# Additive migration that creates a tenant_retrieval_settings table.
# This migration does NOT modify any v1 DDL, checksums, or validation.
# It only adds a new table with FK to tenants(id).
# =============================================================================

MIGRATION_V2_NAME = "tenant_retrieval_settings_v2"
MIGRATION_V2_VERSION = 2

TENANT_RETRIEVAL_SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tenant_retrieval_settings (
    tenant_id TEXT PRIMARY KEY NOT NULL
        REFERENCES tenants(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    retrieval_enabled INTEGER NOT NULL DEFAULT 0 CHECK (retrieval_enabled IN (0, 1)),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    CHECK (
        tenant_id IS NOT NULL
        AND typeof(tenant_id) = 'text'
        AND length(CAST(tenant_id AS BLOB)) BETWEEN 1 AND 64
        AND instr(CAST(tenant_id AS BLOB), x'00') = 0
        AND substr(tenant_id, 1, 1) GLOB '[A-Za-z0-9]'
        AND tenant_id NOT GLOB '*[^A-Za-z0-9_-]*'
    )
)
"""

TENANT_RETRIEVAL_SETTINGS_INDEX_SQL = (
    "idx_tenant_retrieval_settings_updated_at",
    "CREATE INDEX IF NOT EXISTS idx_tenant_retrieval_settings_updated_at "
    "ON tenant_retrieval_settings(updated_at)",
)

# Backfill algorithm version for v2. Bump when backfill semantics change.
BACKFILL_V2_ALGORITHM_VERSION = 1
BACKFILL_V2_STEPS = (
    "create_tenant_retrieval_settings_table",
    "create_tenant_retrieval_settings_index",
)

VALIDATION_V2_MARKERS = (
    "validation=post-migration-v2",
    "validate=tenant-retrieval-settings-table",
    "validate=tenant-retrieval-settings-fk",
    "validate=tenant-retrieval-settings-check-constraints",
    "validate=tenant-retrieval-settings-index",
)


def _build_migration_v2_definition() -> str:
    """Return the canonical, deterministic v2 migration definition."""
    parts = [
        "opspilot-tenant-retrieval-settings-migration",
        f"version={MIGRATION_V2_VERSION}",
        f"name={MIGRATION_V2_NAME}",
        "section=tenant_retrieval_settings_table",
        TENANT_RETRIEVAL_SETTINGS_TABLE_SQL.strip(),
        "section=tenant_retrieval_settings_index",
        TENANT_RETRIEVAL_SETTINGS_INDEX_SQL[1].strip(),
        "section=backfill",
        f"algorithm_version={BACKFILL_V2_ALGORITHM_VERSION}",
        *BACKFILL_V2_STEPS,
        "section=validation",
        *VALIDATION_V2_MARKERS,
    ]
    return "\n".join(parts)


MIGRATION_V2_DEFINITION = _build_migration_v2_definition()
MIGRATION_V2_CHECKSUM = _sha256_text(MIGRATION_V2_DEFINITION)
MIGRATIONS[2] = Migration(
    version=2,
    name=MIGRATION_V2_NAME,
    checksum=MIGRATION_V2_CHECKSUM,
)


# =============================================================================
# Migration v3: Sentry webhook receipts
# =============================================================================
# Additive migration that creates the sentry_webhook_receipts table used for
# durable, idempotent Sentry webhook ingestion. It does not modify or delete any
# existing table, column, trigger, checksum, or customer record.
# =============================================================================

SENTRY_WEBHOOK_RECEIPTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sentry_webhook_receipts (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    sentry_installation_id TEXT NOT NULL,
    sentry_issue_id TEXT NOT NULL,
    sentry_event_id TEXT NOT NULL,
    sentry_action TEXT,
    sentry_resource TEXT,
    incident_id TEXT,
    tenant_id TEXT NOT NULL
        REFERENCES tenants(id) ON DELETE RESTRICT ON UPDATE RESTRICT,
    received_at TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sentry_webhook_receipts_request_id
    ON sentry_webhook_receipts(request_id);
CREATE INDEX IF NOT EXISTS idx_sentry_webhook_receipts_issue
    ON sentry_webhook_receipts(sentry_installation_id, sentry_issue_id, sentry_event_id);
CREATE INDEX IF NOT EXISTS idx_sentry_webhook_receipts_tenant
    ON sentry_webhook_receipts(tenant_id);
CREATE INDEX IF NOT EXISTS idx_sentry_webhook_receipts_incident
    ON sentry_webhook_receipts(incident_id);
"""


def _build_sentry_webhook_receipts_migration_definition() -> str:
    """Return the canonical, deterministic v3 migration definition."""
    parts = [
        "opspilot-sentry-webhook-receipts-migration",
        f"version={SENTRY_WEBHOOK_RECEIPTS_MIGRATION_VERSION}",
        f"name={SENTRY_WEBHOOK_RECEIPTS_MIGRATION_NAME}",
        "section=table",
        SENTRY_WEBHOOK_RECEIPTS_TABLE_SQL.strip(),
    ]
    return "\n".join(parts)


SENTRY_WEBHOOK_RECEIPTS_MIGRATION_DEFINITION = (
    _build_sentry_webhook_receipts_migration_definition()
)
SENTRY_WEBHOOK_RECEIPTS_MIGRATION_CHECKSUM = _sha256_text(
    SENTRY_WEBHOOK_RECEIPTS_MIGRATION_DEFINITION
)
MIGRATIONS[3] = Migration(
    version=3,
    name=SENTRY_WEBHOOK_RECEIPTS_MIGRATION_NAME,
    checksum=SENTRY_WEBHOOK_RECEIPTS_MIGRATION_CHECKSUM,
)


def compute_migration_checksum(definition: str | None = None) -> str:
    """Compute the SHA-256 checksum for a canonical v1 migration definition."""
    if definition is None:
        definition = MIGRATION_DEFINITION
    return _sha256_text(definition)


# Aliases for callers/tests that expect other names.
migrate = run_migration
migrate_database = run_migration
apply_migration = run_migration
run_tenant_migration = run_migration
apply_tenant_migration = run_migration
tenant_migration = run_migration

# Additional compatibility aliases.
run = run_migration
migrate_db = run_migration
apply = run_migration
apply_v1 = run_migration
apply_v1_migration = run_migration
migrate_tenant_database = run_migration


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, help="Explicit SQLite database file path")
    parser.add_argument(
        "--legacy-tenant-id",
        default=None,
        help="OPSPILOT_LEGACY_TENANT_ID value for legacy rows",
    )
    args = parser.parse_args(argv)

    if _is_memory(args.db_path):
        print("error: in-memory databases are not supported", file=sys.stderr)
        return 2
    if not str(args.db_path).strip():
        print("error: database path is required", file=sys.stderr)
        return 2

    # Read from storage settings if not explicitly passed.
    legacy_tenant_id = args.legacy_tenant_id
    if legacy_tenant_id is None:
        legacy_tenant_id = get_storage_settings().legacy_tenant_id

    try:
        result = run_migration(args.db_path, legacy_tenant_id=legacy_tenant_id)
    except Exception as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"migration complete: version={result.version} "
        f"checksum={result.checksum} already_applied={result.already_applied}"
    )
    if result.backup_path is not None:
        print(f"backup: {result.backup_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
