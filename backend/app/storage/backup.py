"""Reusable SQLite backup helpers for OpsPilot.

Extracted from ``scripts/backup_restore.py`` so migration code can take a
consistent pre-migration backup using the SQLite online backup API.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from backend.app.incidents.database import restrict_file_permissions


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def integrity_check(path: Path | str) -> str:
    """Return the SQLite ``integrity_check`` result for ``path``."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        connection.close()


def sqlite_backup(source: Path | str, destination: Path | str) -> None:
    """Copy a SQLite database through the online backup API."""
    source_path = Path(source)
    destination_path = Path(destination)
    if not source_path.is_file():
        raise FileNotFoundError(f"database not found: {source_path}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(str(source_path), timeout=30)
    try:
        destination_connection = sqlite3.connect(str(destination_path))
        try:
            source_connection.backup(destination_connection)
        finally:
            destination_connection.close()
    finally:
        source_connection.close()


def _reserve_destination(db_path: Path, *, version: int, attempts: int = 100) -> Path:
    """Atomically reserve a brand-new destination filename.

    ``O_CREAT | O_EXCL`` makes the name reservation an atomic filesystem
    primitive: among any number of concurrent processes/threads, exactly one
    can create a given path. A loser observes ``FileExistsError`` and retries
    with a fresh timestamp, so no caller can ever overwrite another's file or a
    pre-existing backup artifact.
    """
    for _ in range(attempts):
        candidate = db_path.with_name(f"{db_path.name}.pre-migration-v{version}-{_timestamp()}")
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise RuntimeError(
        f"unable to reserve a unique pre-migration backup name after {attempts} attempts"
    )


def create_pre_migration_backup(
    db_path: str | Path,
    *,
    version: int = 1,
    source_connection: sqlite3.Connection | None = None,
) -> Path:
    """Create a unique, verified pre-migration backup next to ``db_path``.

    The destination name is reserved atomically before anything is written, so
    concurrent migrations/backups can never overwrite each other or an existing
    backup artifact. File permissions are tightened on POSIX.
    """
    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"database not found: {db_path}")

    candidate = _reserve_destination(db_path, version=version)

    try:
        if source_connection is not None:
            dest_connection = sqlite3.connect(str(candidate))
            try:
                source_connection.backup(dest_connection)
            finally:
                dest_connection.close()
        else:
            sqlite_backup(db_path, candidate)
    except Exception:
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    restrict_file_permissions(candidate)

    result = integrity_check(candidate)
    if result != "ok":
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"pre-migration backup failed integrity check: {result}")
    return candidate


# Aliases for callers/tests that expect other names.
create_backup = create_pre_migration_backup
backup_database = sqlite_backup
verify_backup = integrity_check
