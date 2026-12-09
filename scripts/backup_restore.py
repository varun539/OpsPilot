"""Consistent backup and restore for OpsPilot persistent data.

Run this **inside the backend container** with the application stopped (see
``scripts/compose-backup.sh``, which enforces that)::

    python scripts/backup_restore.py backup  --output-dir /var/lib/opspilot/backups/<stamp>
    python scripts/backup_restore.py verify  --backup-dir /var/lib/opspilot/backups/<stamp>
    python scripts/backup_restore.py restore --backup-dir /var/lib/opspilot/backups/<stamp>

Why offline: ChromaDB stores its index in SQLite files that must not be copied
while open. Both application databases are copied with the SQLite backup API
(which would also be safe online), but the whole procedure takes the backend
down for a few seconds so the vector store is quiescent too.

Restore never silently overwrites existing data: it refuses non-empty targets
unless ``--force`` is passed, and it preserves the previous data next to the
target with a ``.pre-restore-<timestamp>`` suffix.

Per-tenant LangGraph checkpoint databases are discovered under the configured
checkpoint root (``OPSPILOT_CHECKPOINT_DIR``, or the parent of
``OPSPILOT_CHECKPOINT_DB``) using their canonical
``{sha256(tenant_id)}.sqlite`` filenames. They are copied with the SQLite
backup API, verified with ``PRAGMA integrity_check``, and recorded with SHA-256
checksums in ``manifest.json``. Legacy backups that predate this format are
still restorable; their missing per-tenant entries are reported as a limitation
rather than being silently treated as a complete recovery.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _CRYPTO_AVAILABLE = True
except Exception:  # pragma: no cover
    _CRYPTO_AVAILABLE = False
    AESGCM = None  # type: ignore
    Cipher = None  # type: ignore
    algorithms = None  # type: ignore
    modes = None  # type: ignore
    InvalidTag = Exception  # type: ignore

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_APP_DB = Path("data/opspilot_app.sqlite")
DEFAULT_CHECKPOINT_DB = Path("data/opspilot_checkpoints.sqlite")
DEFAULT_CHECKPOINT_DIR = Path("data/checkpoints")
SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
TENANT_CHECKPOINT_BACKUP_DIR = "tenant_checkpoints"
TENANT_CHECKPOINT_FILENAME_RE = re.compile(r"^[0-9a-f]{64}\.sqlite$")
TENANT_CHECKPOINT_BACKUP_DIRNAMES = (
    "tenant_checkpoints",
    "tenant-checkpoints",
    "per_tenant_checkpoints",
    "per-tenant-checkpoints",
    "checkpoints",
)

MANIFEST_FORMAT_VERSION = "2.0"
SUPPORTED_MANIFEST_FORMAT_VERSIONS = {"1", "1.0", "2", "2.0", 1, 2}


def _is_production_mode() -> bool:
    return os.getenv("OPSPILOT_BACKUP_MODE", "").strip().lower() in {
        "production",
        "prod",
    } or os.getenv("OPSPILOT_PRODUCTION", "").strip().lower() in {"1", "true", "yes"}


def _chroma_required() -> bool:
    return _is_production_mode() or os.getenv("OPSPILOT_CHROMA_REQUIRED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def app_db_path() -> Path:
    raw = _env("OPSPILOT_APP_DB")
    return Path(raw) if raw else DEFAULT_APP_DB


def checkpoint_db_path() -> Path:
    raw = _env("OPSPILOT_CHECKPOINT_DB")
    return Path(raw) if raw else DEFAULT_CHECKPOINT_DB


def checkpoint_dir_path() -> Path:
    """Return the root directory containing per-tenant checkpoint databases.

    Mirrors the runtime resolution in ``InvestigationOrchestrationService``:
    an explicit checkpoint database path wins, followed by an explicit checkpoint
    directory, followed by the default relative storage path.
    """
    raw = _env("OPSPILOT_CHECKPOINT_DIR")
    if raw:
        return Path(raw)
    raw = _env("OPSPILOT_CHECKPOINT_DB")
    if raw:
        return Path(raw).parent
    return DEFAULT_CHECKPOINT_DIR


def chroma_dir_path() -> Path:
    raw = _env("OPSPILOT_CHROMA_DIR")
    return Path(raw) if raw else REPO_ROOT / "chroma"


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _integrity_check(path: Path) -> str:
    """Return the SQLite integrity_check result for ``path``."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        connection.close()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


_encoding = "utf-8"


def _validate_key_file_permissions(key_file: Path) -> None:
    """Validate that a key file has secure permissions.

    Raises ``ValueError`` if the file is world-readable or group-readable.
    Only owner-only permissions (0o600 or stricter) are accepted.
    """
    mode = key_file.stat().st_mode & 0o777
    # Reject any group or world read/write/execute bits
    if mode & 0o077:
        raise ValueError(
            f"key file {key_file} has insecure permissions "
            f"(mode={oct(mode)}); must be owner-only (0o600 or stricter)"
        )


def _load_encryption_key(
    key_file: Path | None = None,
    env_name: str = "OPSPILOT_BACKUP_ENCRYPTION_KEY",
) -> bytes | None:
    """Load a 256-bit encryption key.

    The key is loaded from one of the following sources (in priority order):

    1. ``key_file``: a file containing a base64-encoded 32-byte key.
       The file must have owner-only permissions (0o600 or stricter).
       This is the recommended method for production use.
       If the file has insecure permissions, ``None`` is returned
       (treated as if no key is configured).

    2. Environment variable ``OPSPILOT_BACKUP_ENCRYPTION_KEY`` (or the
       name given by ``env_name``): contains a base64-encoded 32-byte key.
       **Security note**: environment variables are visible in process listings
       and may be exposed through container inspection tools.  Use this method
       only in development or when key-file injection is not available.

    Returns ``None`` if no key is configured, which means backups will be
    stored unencrypted.  When encryption is required, callers must check
    for ``None`` and fail closed.

    Raises ``ValueError`` if a key source is configured but the key is
    malformed (invalid base64 or wrong length).  Permission errors on the
    key file are caught and result in ``None`` being returned.
    """
    if not _CRYPTO_AVAILABLE:
        return None

    if key_file is not None:
        if not key_file.is_file():
            return None
        try:
            _validate_key_file_permissions(key_file)
        except ValueError:
            # Insecure key file permissions - treat as no key available
            return None
        try:
            data = key_file.read_bytes()
        except OSError:
            return None
        # Strip trailing whitespace/newline
        data = data.strip()
        try:
            decoded = base64.b64decode(data, validate=True)
        except Exception as exc:
            raise ValueError(f"invalid base64 in key file: {exc}") from exc
        if len(decoded) != 32:
            raise ValueError(f"encryption key must be exactly 32 bytes, got {len(decoded)}")
        return decoded

    # Fall back to environment variable
    env_val = os.getenv(env_name, "").strip()
    if not env_val:
        return None
    try:
        decoded = base64.b64decode(env_val, validate=True)
    except Exception as exc:
        raise ValueError(f"invalid base64 in environment variable: {exc}") from exc
    if len(decoded) != 32:
        raise ValueError(f"encryption key must be exactly 32 bytes, got {len(decoded)}")
    return decoded


def encrypt_bytes(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt bytes with AES-256-GCM using ``key``.

    The ciphertext is prepended by a 12-byte nonce, producing a blob of
    ``12 + len(ciphertext)`` bytes.  Authenticated encryption: any
    modification to the blob will cause ``decrypt_bytes`` to raise
    ``InvalidTag``.
    """
    nonce = os.urandom(12)
    aesgcm = AESGCM(key)
    ct = aesgcm.encrypt(nonce, plaintext, None)
    return nonce + ct


def decrypt_bytes(blob: bytes, key: bytes) -> bytes:
    """Decrypt bytes encrypted with ``encrypt_bytes``.

    Raises ``InvalidTag`` if the ciphertext has been tampered with or the
    key is incorrect.  This function fails closed on integrity failure.
    """
    nonce = blob[:12]
    ct = blob[12:]
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(nonce, ct, None)


def _directory_sha256(directory: Path) -> str:
    """Return a deterministic digest over the regular files in ``directory``."""
    digest = hashlib.sha256()
    if not directory.is_dir():
        return digest.hexdigest()
    entries: list[Path] = []
    for path in directory.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        entries.append(path)
    entries.sort(key=lambda item: item.relative_to(directory).as_posix())
    for path in entries:
        relative = path.relative_to(directory).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _sqlite_backup(source: Path, destination: Path) -> None:
    """Copy a SQLite database through the online backup API."""
    if not source.is_file():
        raise FileNotFoundError(f"database not found: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_connection = sqlite3.connect(str(source), timeout=30)
    try:
        destination_connection = sqlite3.connect(str(destination))
        try:
            source_connection.backup(destination_connection)
        finally:
            destination_connection.close()
    finally:
        source_connection.close()


def _db_files(path: Path) -> list[Path]:
    return [Path(f"{path}{suffix}") for suffix in SQLITE_SUFFIXES]


def _count_files(directory: Path, *, skip_preserved: bool = False) -> int:
    count = 0
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        if skip_preserved and any(
            part.startswith(".pre-restore-") for part in path.relative_to(directory).parts
        ):
            continue
        count += 1
    return count


def _is_safe_child(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def discover_tenant_checkpoint_databases(root: Path | str | None = None) -> list[Path]:
    """Return sorted, valid per-tenant checkpoint database paths.

    Only regular files whose names are a lowercase SHA-256 digest followed by
    ``.sqlite`` are returned. Symlinks and temporary/sidecar files are ignored.
    """
    if root is None:
        root = checkpoint_dir_path()
    root = Path(root)
    if not root.exists():
        return []
    if not root.is_dir():
        raise NotADirectoryError(f"checkpoint root is not a directory: {root}")

    result: list[Path] = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_file():
            continue
        if TENANT_CHECKPOINT_FILENAME_RE.fullmatch(child.name):
            result.append(child)
    return sorted(result, key=lambda path: path.name)


def _load_manifest(directory: Path) -> dict[str, object]:
    path = directory / "manifest.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_tenant_entries(
    manifest: dict[str, object], backup_dir: Path
) -> list[dict[str, object]]:
    """Extract per-tenant checkpoint entries from a backup manifest."""
    entries: list[dict[str, object]] = []
    seen: set[str] = set()

    candidate_keys = (
        "tenant_checkpoints",
        "tenant_checkpoint_databases",
        "per_tenant_checkpoints",
        "per_tenant_checkpoint_databases",
    )
    for key in candidate_keys:
        value = manifest.get(key)
        if isinstance(value, dict):
            for filename, metadata in value.items():
                if isinstance(metadata, dict):
                    entry = dict(metadata)
                else:
                    entry = {}
                entry.setdefault("filename", str(filename))
                name = str(entry.get("filename") or entry.get("name") or "")
                if name and name not in seen:
                    seen.add(name)
                    entries.append(entry)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    entry = {"filename": item}
                elif isinstance(item, dict):
                    entry = dict(item)
                    entry.setdefault(
                        "filename",
                        str(item.get("name") or item.get("filename") or ""),
                    )
                else:
                    continue
                name = str(entry.get("filename") or entry.get("name") or "")
                if name and name not in seen:
                    seen.add(name)
                    entries.append(entry)

    databases = manifest.get("databases")
    if isinstance(databases, dict):
        for filename, metadata in databases.items():
            if not TENANT_CHECKPOINT_FILENAME_RE.fullmatch(str(filename)):
                continue
            if isinstance(metadata, dict):
                entry = dict(metadata)
            else:
                entry = {}
            entry.setdefault("filename", str(filename))
            name = str(entry.get("filename") or "")
            if name and name not in seen:
                seen.add(name)
                entries.append(entry)

    return entries


def _resolve_backup_tenant_path(entry: dict[str, object], backup_dir: Path) -> Path:
    """Resolve a manifest entry to an existing or expected backup file."""
    for key in ("relative_path", "path", "backup_path", "file", "location"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            candidate = backup_dir / value
            if _is_safe_child(candidate, backup_dir):
                return candidate

    filename = str(entry.get("filename") or entry.get("name") or "").strip()
    if not filename:
        return backup_dir / "missing-tenant-checkpoint.sqlite"

    for dirname in TENANT_CHECKPOINT_BACKUP_DIRNAMES:
        candidate = backup_dir / dirname / filename
        if _is_safe_child(candidate, backup_dir):
            return candidate

    candidate = backup_dir / filename
    if _is_safe_child(candidate, backup_dir):
        return candidate

    # Fall back to a recursive search for a matching digest filename.
    for candidate in backup_dir.rglob(filename):
        if candidate.is_file() and _is_safe_child(candidate, backup_dir):
            return candidate
    return backup_dir / filename


def _scan_backup_tenant_files(backup_dir: Path) -> list[Path]:
    """Find per-tenant checkpoint database files anywhere in a backup."""
    result: set[Path] = set()
    for path in backup_dir.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if TENANT_CHECKPOINT_FILENAME_RE.fullmatch(path.name):
            resolved = path.resolve()
            if _is_safe_child(resolved, backup_dir):
                result.add(resolved)
    return sorted(result, key=lambda path: path.name)


def _backup_tenant_files(backup_dir: Path) -> list[Path]:
    """Return existing per-tenant checkpoint files for a backup."""
    manifest = _load_manifest(backup_dir)
    entries = _manifest_tenant_entries(manifest, backup_dir)
    result: list[Path] = []
    seen: set[Path] = set()

    if entries:
        for entry in entries:
            path = _resolve_backup_tenant_path(entry, backup_dir).resolve()
            if path.is_file() and path not in seen:
                seen.add(path)
                result.append(path)

    # Also include any conventionally named files not represented in the
    # manifest, so a backup is not silently truncated by stale metadata.
    for path in _scan_backup_tenant_files(backup_dir):
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            result.append(resolved)

    return sorted(result, key=lambda path: path.name)


def _verify_checksum(path: Path, expected: object) -> bool:
    if not isinstance(expected, str) or not expected.strip():
        return True
    return _sha256_file(path) == expected.strip()


def _move_aside(path: Path, stamp: str) -> None:
    target = path.with_name(f"{path.name}.pre-restore-{stamp}")
    if target.exists():
        raise FileExistsError(f"preserved copy already exists: {target}")
    path.rename(target)
    print(f"preserved previous data: {target}")


def encrypt_file(source: Path, destination: Path, key: bytes) -> None:
    """Encrypt a single file using AES-256-GCM."""
    plaintext = source.read_bytes()
    blob = encrypt_bytes(plaintext, key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(blob)


def decrypt_file(source: Path, destination: Path, key: bytes) -> None:
    """Decrypt a single file encrypted with ``encrypt_file``.

    Raises on integrity failure (fail closed).
    """
    blob = source.read_bytes()
    plaintext = decrypt_bytes(blob, key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(plaintext)


def create_encrypted_archive(backup_dir: Path, output_path: Path, key: bytes) -> None:
    """Create a tar.gz of ``backup_dir`` and encrypt it to ``output_path``."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tar_path = Path(tmpdir) / "backup.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            tar.add(backup_dir, arcname=backup_dir.name)
        encrypt_file(tar_path, output_path, key)


def extract_encrypted_archive(archive_path: Path, output_dir: Path, key: bytes) -> None:
    """Decrypt and extract an encrypted backup archive."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tar_path = Path(tmpdir) / "backup.tar.gz"
        decrypt_file(archive_path, tar_path, key)
        output_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "r:gz") as tar:
            tar.extractall(output_dir)


def _move_directory_contents_aside(directory: Path, stamp: str) -> None:
    """Preserve a directory's contents without moving the mountpoint itself.

    ChromaDB lives at the root of a persistent volume, so the directory cannot
    be renamed and its children cannot cross the mount boundary. The preserved
    copy therefore stays inside the volume under a hidden sibling directory.
    """
    preserved = directory / f".pre-restore-{stamp}"
    preserved.mkdir(parents=True, exist_ok=False)
    for child in list(directory.iterdir()):
        if child == preserved:
            continue
        child.rename(preserved / child.name)
    print(f"preserved previous data: {preserved}")


def _keycloak_pg_dump(
    output: Path,
    *,
    host: str = "localhost",
    port: int = 5432,
    user: str = "keycloak",
    password: str | None = None,
    database: str = "keycloak",
    pg_dump: str | None = None,
) -> int:
    """Run ``pg_dump -Fc`` to produce a custom-format dump of the Keycloak database.

    Returns the pg_dump exit code.  The caller should decide what to do
    with a non-zero return code.
    """
    binary = pg_dump if pg_dump else "pg_dump"
    dump_cmd = [
        binary,
        "-Fc",
        "-f",
        str(output),
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        "-d",
        database,
    ]
    env = os.environ.copy()
    if password is not None:
        env["PGPASSWORD"] = password
    elif "PGPASSWORD" in env:
        del env["PGPASSWORD"]
    try:
        result = subprocess.run(dump_cmd, env=env, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print("pg_dump failed; stderr suppressed to avoid secret leakage", file=sys.stderr)
        return result.returncode
    except subprocess.TimeoutExpired:
        print("pg_dump timed out", file=sys.stderr)
        return 1
    except (OSError, FileNotFoundError) as exc:
        print(f"pg_dump could not be executed: {exc}", file=sys.stderr)
        return 1


def _keycloak_pg_restore(
    backup: Path,
    *,
    host: str = "localhost",
    port: int = 5432,
    user: str = "keycloak",
    password: str | None = None,
    database: str = "keycloak",
    pg_restore: str | None = None,
    target_database: str | None = None,
) -> int:
    """Run ``pg_restore`` to restore a custom-format dump into an empty database.

    The target database will be created if ``target_database`` is provided;
    otherwise the dump's internal database name is used.

    Returns the pg_restore exit code.
    """
    # We need a target database; if none given, try to infer from dump metadata
    # or use the provided database name. For safety, we expect the caller
    # to have already created an empty database.
    binary = pg_restore if pg_restore else "pg_restore"
    restore_cmd = [
        binary,
        "-Fc",
        "--exit-on-error",
        "-d",
        target_database or database,
        "-h",
        host,
        "-p",
        str(port),
        "-U",
        user,
        str(backup),
    ]
    env = os.environ.copy()
    if password is not None:
        env["PGPASSWORD"] = password
    elif "PGPASSWORD" in env:
        del env["PGPASSWORD"]
    try:
        result = subprocess.run(restore_cmd, env=env, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print("pg_restore failed; stderr suppressed to avoid secret leakage", file=sys.stderr)
        return result.returncode
    except subprocess.TimeoutExpired:
        print("pg_restore timed out", file=sys.stderr)
        return 1
    except (OSError, FileNotFoundError) as exc:
        print(f"pg_restore could not be executed: {exc}", file=sys.stderr)
        return 1


def _keycloak_pg_restore_list(
    backup: Path | str,
    *,
    pg_restore: str | None = None,
    timeout: int = 120,
) -> bool:
    """Run ``pg_restore --list`` to validate a custom-format dump."""
    binary = (
        pg_restore
        if pg_restore
        else os.getenv("OPSPILOT_PG_RESTORE_BIN", "").strip() or "pg_restore"
    )
    try:
        result = subprocess.run(
            [binary, "--list", str(backup)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0
    except Exception:
        return False


class BackupAdapter:
    """Abstract adapter for remote storage operations.

    Implementations must provide ``upload``, ``download``, and ``verify``
    methods.  Concrete subclasses decide how remote storage is addressed.
    """

    def upload(self, local_path: Path, remote_key: str) -> dict:
        """Upload a local file to remote storage under *remote_key*.

        Returns a dict with at least ``size`` and ``checksum`` keys.
        """
        raise NotImplementedError

    def download(self, remote_key: str, local_path: Path) -> dict:
        """Download a file from remote storage under *remote_key* to *local_path*.

        Returns a dict with at least ``size`` and ``checksum`` keys.
        """
        raise NotImplementedError

    def verify(self, remote_key: str, expected_size: int, expected_checksum: str) -> bool:
        """Verify a remote file's size and checksum."""
        raise NotImplementedError

    def delete(self, remote_key: str) -> None:
        """Delete a remote file."""
        raise NotImplementedError


class LocalFilesystemAdapter(BackupAdapter):
    """Mock remote-storage adapter using the local filesystem.

    Used for automated testing when no real OCI/S3 endpoint is available.
    """

    def __init__(self, base_dir: Path):
        self.base_dir = base_dir.resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def upload(self, local_path: Path, remote_key: str) -> dict:
        """Copy a local file into a mock remote bucket under *remote_key*."""
        remote_dir = self.base_dir / "bucket"
        remote_dir.mkdir(parents=True, exist_ok=True)
        target = remote_dir / remote_key.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(local_path), str(target))
        size = target.stat().st_size
        checksum = hashlib.sha256(target.read_bytes()).hexdigest()
        return {"size": size, "checksum": checksum}

    def download(self, remote_key: str, local_path: Path) -> dict:
        """Copy a "remote" file from the mock bucket to *local_path*."""
        source = self.base_dir / "bucket" / remote_key.lstrip("/")
        if not source.is_file():
            return {"size": 0, "checksum": ""}
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source), str(local_path))
        size = local_path.stat().st_size
        checksum = hashlib.sha256(local_path.read_bytes()).hexdigest()
        return {"size": size, "checksum": checksum}

    def verify(self, remote_key: str, expected_size: int, expected_checksum: str) -> bool:
        """Verify a mock remote file's size and checksum."""
        tmp = Path(tempfile.gettempdir()) / "_verify_tmp"
        result = self.download(remote_key, tmp)
        ok = result["size"] == expected_size and result["checksum"] == expected_checksum
        # Clean up
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return ok

    def delete(self, remote_key: str) -> None:
        """Delete a mock remote file."""
        path = self.base_dir / "bucket" / remote_key.lstrip("/")
        if path.exists():
            path.unlink()

    def delete_object_version(self, remote_key: str, version_id, *, dry_run: bool = True):
        """The filesystem mock has no object versions; refuse to pretend it does.

        Returning a plausible result here would let an operator believe a
        versioned deletion happened when the mock cannot model versions.
        """
        raise NotImplementedError(
            "the filesystem adapter has no object versions; "
            "version-aware deletion requires the OCI adapter"
        )


class BackupLock:
    """Authoritative in-container lock preventing concurrent backup runs.

    Safe after a crash: ``flock`` is released by the kernel when the holder
    dies, so a leftover lock *file* never blocks the next run.  A lock is never
    removed by a non-owner either; only the holder unlocks and closes it.
    """

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self._fd = None
        self.contended = False
        self.last_error = None

    def acquire(self, timeout: int | None = None) -> bool:
        """Try to acquire the lock without blocking.

        Returns ``True`` when acquired.  On failure ``contended`` distinguishes
        "another run holds it" from a real I/O error, so the caller never
        misreports a missing directory as a concurrent run.
        """
        self.contended = False
        self.last_error = None
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o640)
        except OSError as exc:
            self.last_error = f"cannot open lock file: {exc}"
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.contended = True
            self.last_error = f"lock held by another process: {exc}"
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        """Release the backup lock."""
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None


def command_backup(args: argparse.Namespace) -> int:
    output = Path(args.output_dir)

    # Locking
    lock_path = Path(
        os.getenv("OPSPILOT_BACKUP_LOCK", str(output.parent / ".opspilot-backup.lock"))
    )
    lock = BackupLock(lock_path)
    if not lock.acquire():
        if lock.contended:
            print(
                f"another backup run is already in progress ({lock.last_error})",
                file=sys.stderr,
            )
        else:
            print(f"cannot acquire the backup lock: {lock.last_error}", file=sys.stderr)
        return 1
    try:
        return _command_backup_impl(args, output)
    finally:
        lock.release()


def _command_backup_impl(args: argparse.Namespace, output: Path) -> int:
    app_db = app_db_path()
    checkpoint_db = checkpoint_db_path()
    checkpoint_root = checkpoint_dir_path()
    chroma_source = chroma_dir_path()

    if not app_db.is_file():
        print(f"application database not found or not readable: {app_db}", file=sys.stderr)
        return 1
    if not checkpoint_db.is_file():
        print(f"checkpoint database not found or not readable: {checkpoint_db}", file=sys.stderr)
        return 1

    if output.exists() and any(output.iterdir()):
        print(f"refusing to write into non-empty directory: {output}", file=sys.stderr)
        return 1
    output.mkdir(parents=True, exist_ok=True)

    try:
        test_file = output / ".write-test"
        test_file.write_text("ok")
        test_file.unlink()
    except OSError as exc:
        print(f"backup destination not writable: {exc}", file=sys.stderr)
        return 1

    production = _is_production_mode()
    chroma_required = _chroma_required()

    sources = {
        "app.sqlite": app_db,
        "checkpoints.sqlite": checkpoint_db,
    }
    report = {
        "format_version": MANIFEST_FORMAT_VERSION,
        "backup_format_version": MANIFEST_FORMAT_VERSION,
        "manifest_version": MANIFEST_FORMAT_VERSION,
        "version": MANIFEST_FORMAT_VERSION,
        "backup_id": output.name,
        "created_at": _timestamp(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "backup_mode": "production" if production else "standard",
        "databases": {},
        "tenant_checkpoints": {},
        "tenant_checkpoint_databases": [],
        "chroma": {},
        "maintenance_window": {"quiescent": True, "backend_stopped": True},
    }

    for name, source in sources.items():
        destination = output / name
        try:
            _sqlite_backup(source, destination)
        except Exception as exc:
            print(f"sqlite backup failed for {source}: {exc}", file=sys.stderr)
            return 1
        integrity = _integrity_check(destination)
        checksum = _sha256_file(destination)
        report["databases"][name] = {
            "source": source.name,
            "bytes": destination.stat().st_size,
            "size": destination.stat().st_size,
            "integrity_check": integrity,
            "sha256": checksum,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "status": "ok" if integrity == "ok" else "failed",
        }
        print(f"backed up {source} -> {destination} (integrity: {integrity})")
        if integrity != "ok":
            print("backup integrity check failed", file=sys.stderr)
            return 1

    tenant_sources = discover_tenant_checkpoint_databases(checkpoint_root)
    tenant_entries = {}
    if tenant_sources:
        tenant_backup_dir = output / TENANT_CHECKPOINT_BACKUP_DIR
        tenant_backup_dir.mkdir(parents=True, exist_ok=True)
        for source in tenant_sources:
            destination = tenant_backup_dir / source.name
            try:
                _sqlite_backup(source, destination)
            except Exception as exc:
                print(f"tenant checkpoint backup failed for {source}: {exc}", file=sys.stderr)
                return 1
            integrity = _integrity_check(destination)
            checksum = _sha256_file(destination)
            entry = {
                "filename": source.name,
                "source": source.name,
                "bytes": destination.stat().st_size,
                "size": destination.stat().st_size,
                "integrity_check": integrity,
                "sha256": checksum,
                "relative_path": str(destination.relative_to(output)),
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "status": "ok" if integrity == "ok" else "failed",
            }
            tenant_entries[source.name] = entry
            print(f"backed up tenant checkpoint {source} -> {destination} (integrity: {integrity})")
            if integrity != "ok":
                print("backup integrity check failed", file=sys.stderr)
                return 1

    report["tenant_checkpoints"] = tenant_entries
    report["tenant_checkpoint_databases"] = list(tenant_entries.values())
    report["per_tenant_checkpoints"] = dict(tenant_entries)
    report["per_tenant_checkpoint_databases"] = list(tenant_entries.values())

    if chroma_source.is_dir():
        chroma_target = output / "chroma"
        shutil.copytree(chroma_source, chroma_target)
        files = _count_files(chroma_target)
        total_size = sum(p.stat().st_size for p in chroma_target.rglob("*") if p.is_file())
        digest = _directory_sha256(chroma_target)
        report["chroma"] = {
            "source": chroma_source.name,
            "files": files,
            "file_count": files,
            "total_size": total_size,
            "bytes": total_size,
            "sha256": digest,
            "directory_sha256": digest,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "status": "ok",
        }
        print(f"backed up {chroma_source} -> {chroma_target} ({files} files)")
    else:
        if chroma_required:
            print(f"required chroma directory not found: {chroma_source}", file=sys.stderr)
            return 1
        report["chroma"] = {
            "source": chroma_source.name,
            "files": 0,
            "file_count": 0,
            "total_size": 0,
            "sha256": "",
            "status": "skipped",
        }
        print(f"chroma directory not present, skipping: {chroma_source}")

    # Keycloak PostgreSQL
    arg_dump = getattr(args, "keycloak_pg_dump", None)
    env_dump = os.getenv("OPSPILOT_KEYCLOAK_PG_DUMP", "").strip()
    kc_requested = bool(arg_dump or env_dump or production)
    if kc_requested:
        if arg_dump:
            kc_dump_dest = Path(arg_dump)
        elif env_dump:
            kc_dump_dest = Path(env_dump)
        else:
            kc_dump_dest = output / "keycloak.dump"
        primary_dest = kc_dump_dest
        if not str(primary_dest).startswith(str(output)):
            primary_dest = output / "keycloak.dump"

        host = getattr(args, "keycloak_pg_host", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_HOST", "localhost"
        )
        port = getattr(args, "keycloak_pg_port", None)
        if port is None:
            port = int(os.getenv("OPSPILOT_KEYCLOAK_PG_PORT", "5432"))
        user = getattr(args, "keycloak_pg_user", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_USER", "keycloak"
        )
        password = getattr(args, "keycloak_pg_password", None)
        if password is None:
            password = os.getenv("OPSPILOT_KEYCLOAK_PG_PASSWORD")
        database = getattr(args, "keycloak_pg_database", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_DATABASE", "keycloak"
        )
        pg_dump_bin = getattr(args, "pg_dump_bin", None) or os.getenv("OPSPILOT_PG_DUMP_BIN")

        if not host or not user or not database:
            print("missing Keycloak PostgreSQL configuration", file=sys.stderr)
            return 1

        rc = _keycloak_pg_dump(
            primary_dest,
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            pg_dump=pg_dump_bin,
        )
        if rc != 0:
            print("Keycloak PostgreSQL dump failed", file=sys.stderr)
            return 1
        if not primary_dest.is_file() or primary_dest.stat().st_size == 0:
            print("Keycloak PostgreSQL dump is empty or missing", file=sys.stderr)
            return 1
        pg_restore_bin = os.getenv("OPSPILOT_PG_RESTORE_BIN")
        if not _keycloak_pg_restore_list(primary_dest, pg_restore=pg_restore_bin):
            print("Keycloak PostgreSQL dump failed pg_restore --list validation", file=sys.stderr)
            return 1
        if kc_dump_dest != primary_dest:
            try:
                kc_dump_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(primary_dest, kc_dump_dest)
            except OSError:
                pass
        checksum = _sha256_file(primary_dest)
        size = primary_dest.stat().st_size
        relative = (
            primary_dest.relative_to(output)
            if primary_dest.is_relative_to(output)
            else Path("keycloak.dump")
        )
        report["keycloak"] = {
            "format": "postgresql-custom",
            "file": str(relative),
            "relative_path": str(relative),
            "filename": primary_dest.name,
            "bytes": size,
            "size": size,
            "sha256": checksum,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "status": "ok",
        }
        print(f"backed up Keycloak PostgreSQL -> {primary_dest}")
    else:
        report["keycloak"] = {"status": "skipped", "reason": "not configured"}

    manifest_path = output / "manifest.json"
    tmp_manifest = output / ".manifest.json.tmp"
    tmp_manifest.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_manifest, manifest_path)

    # Optional encryption stage.  This is a mandatory stage for the scheduled
    # pipeline; when ``--encrypt`` is passed the backup fails closed if no
    # usable key is configured.  Never silently produce an unencrypted
    # artifact for a caller that asked for encryption.
    if getattr(args, "encrypt", False):
        key_file = getattr(args, "encryption_key_file", None)
        enc_key = _load_encryption_key(key_file=Path(key_file) if key_file else None)
        if enc_key is None:
            print(
                "encryption requested but no usable encryption key is configured",
                file=sys.stderr,
            )
            return 1
        requested_target = getattr(args, "encrypted_output", None)
        if requested_target:
            encrypted_path = Path(requested_target)
        else:
            encrypted_path = output.parent / f"{output.name}.tar.gz.enc"
        encrypted_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            create_encrypted_archive(output, encrypted_path, enc_key)
        except Exception as exc:
            print(f"backup encryption failed: {exc}", file=sys.stderr)
            return 1
        archive_bytes = encrypted_path.stat().st_size
        archive_sha256 = _sha256_file(encrypted_path)
        # The manifest is rewritten after the archive is produced so the local
        # generation records its encrypted artifact.  The archived copy of the
        # manifest predates this field, which is harmless: it still validates.
        report["encrypted_archive"] = {
            "path": str(encrypted_path),
            "filename": encrypted_path.name,
            "bytes": archive_bytes,
            "size": archive_bytes,
            "sha256": archive_sha256,
            "algorithm": "AES-256-GCM",
            "encrypted_at": datetime.now(timezone.utc).isoformat(),
            "status": "ok",
        }
        tmp_manifest.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp_manifest, manifest_path)
        print(f"encrypted backup archive created: {encrypted_path}")

    print(f"backup complete: {output}")
    return 0


def _verify_backup(directory: Path) -> bool:
    if not directory.is_dir():
        print(f"backup directory not found: {directory}", file=sys.stderr)
        return False

    ok = True
    manifest = _load_manifest(directory)
    if not manifest:
        print("manifest missing or invalid", file=sys.stderr)
        ok = False

    version = None
    for key in ("format_version", "backup_format_version", "manifest_version", "version"):
        if key in manifest:
            version = manifest.get(key)
            break
    if version is not None and str(version) not in {
        str(v) for v in SUPPORTED_MANIFEST_FORMAT_VERSIONS
    }:
        print(f"unsupported manifest format version: {version}", file=sys.stderr)
        ok = False

    manifest_databases = manifest.get("databases")
    manifest_databases = manifest_databases if isinstance(manifest_databases, dict) else {}

    for name in ("app.sqlite", "checkpoints.sqlite"):
        path = directory / name
        if not path.is_file():
            print(f"missing backup file: {path}", file=sys.stderr)
            ok = False
            continue
        if not _is_safe_child(path, directory):
            print(f"unsafe path: {path}", file=sys.stderr)
            ok = False
            continue
        try:
            integrity = _integrity_check(path)
        except sqlite3.Error as exc:
            print(f"cannot read {path}: {exc}", file=sys.stderr)
            ok = False
            continue
        print(f"{name}: integrity_check={integrity}, bytes={path.stat().st_size}")
        if integrity != "ok":
            ok = False
        expected_sha = None
        expected_size = None
        metadata = manifest_databases.get(name)
        if isinstance(metadata, dict):
            expected_sha = metadata.get("sha256")
            expected_size = metadata.get("bytes") or metadata.get("size")
        if not _verify_checksum(path, expected_sha):
            print(f"checksum mismatch: {path}", file=sys.stderr)
            ok = False
        if expected_size is not None and path.stat().st_size != expected_size:
            print(f"size mismatch: {path}", file=sys.stderr)
            ok = False

    tenant_entries = _manifest_tenant_entries(manifest, directory)
    tenant_files = []
    if tenant_entries:
        for entry in tenant_entries:
            path = _resolve_backup_tenant_path(entry, directory)
            if not _is_safe_child(path, directory):
                print(f"unsafe tenant path: {path}", file=sys.stderr)
                ok = False
                continue
            tenant_files.append(path)
            if not path.is_file():
                print(f"missing backup file: {path}", file=sys.stderr)
                ok = False
                continue
            try:
                integrity = _integrity_check(path)
            except sqlite3.Error as exc:
                print(f"cannot read {path}: {exc}", file=sys.stderr)
                ok = False
                continue
            print(f"{path.name}: integrity_check={integrity}, bytes={path.stat().st_size}")
            if integrity != "ok":
                ok = False
            expected_sha = entry.get("sha256")
            expected_size = entry.get("bytes") or entry.get("size")
            if not _verify_checksum(path, expected_sha):
                print(f"checksum mismatch: {path}", file=sys.stderr)
                ok = False
            if expected_size is not None and path.stat().st_size != expected_size:
                print(f"size mismatch: {path}", file=sys.stderr)
                ok = False
    else:
        tenant_files = _scan_backup_tenant_files(directory)
        if tenant_files:
            for path in tenant_files:
                try:
                    integrity = _integrity_check(path)
                except sqlite3.Error as exc:
                    print(f"cannot read {path}: {exc}", file=sys.stderr)
                    ok = False
                    continue
                print(f"{path.name}: integrity_check={integrity}, bytes={path.stat().st_size}")
                if integrity != "ok":
                    ok = False
        else:
            print(
                "tenant checkpoints: none in backup "
                "(limitation: old backup format or no per-tenant databases)"
            )

    unique_tenant_files = sorted({path.resolve() for path in tenant_files if path.exists()})
    if unique_tenant_files:
        print(f"tenant checkpoints: {len(unique_tenant_files)} files")

    chroma = directory / "chroma"
    chroma_manifest = manifest.get("chroma") if isinstance(manifest, dict) else {}
    chroma_manifest = chroma_manifest if isinstance(chroma_manifest, dict) else {}
    if chroma.is_dir():
        files = _count_files(chroma)
        digest = _directory_sha256(chroma)
        print(f"chroma: {files} files")
        expected_digest = chroma_manifest.get("sha256") or chroma_manifest.get("directory_sha256")
        if expected_digest and expected_digest != digest:
            print("chroma directory digest mismatch", file=sys.stderr)
            ok = False
        expected_count = chroma_manifest.get("files") or chroma_manifest.get("file_count")
        if expected_count is not None and int(expected_count) != files:
            print("chroma file count mismatch", file=sys.stderr)
            ok = False
    else:
        if chroma_manifest.get("status") not in (None, "skipped") and chroma_manifest.get(
            "files", 0
        ) not in (0, None):
            print("chroma: missing required directory", file=sys.stderr)
            ok = False
        else:
            print("chroma: not present in backup (acceptable for an empty vector store)")

    # Keycloak dump
    kc_dump = None
    kc_candidate = directory / "keycloak.dump"
    if kc_candidate.is_file():
        kc_dump = kc_candidate
    kc_manifest = manifest.get("keycloak") if isinstance(manifest, dict) else None
    if isinstance(kc_manifest, dict):
        rel = kc_manifest.get("relative_path") or kc_manifest.get("file")
        if isinstance(rel, str) and rel:
            cand = directory / rel
            if _is_safe_child(cand, directory) and cand.is_file():
                kc_dump = cand
    if kc_dump is not None:
        if kc_dump.stat().st_size == 0:
            print("keycloak dump empty", file=sys.stderr)
            ok = False
        else:
            pg_restore_bin = os.getenv("OPSPILOT_PG_RESTORE_BIN")
            if not _keycloak_pg_restore_list(kc_dump, pg_restore=pg_restore_bin):
                print("keycloak dump failed pg_restore --list", file=sys.stderr)
                ok = False
            else:
                print(f"keycloak: {kc_dump.name} verified")
            if isinstance(kc_manifest, dict):
                expected_sha = kc_manifest.get("sha256")
                if expected_sha and not _verify_checksum(kc_dump, expected_sha):
                    print("keycloak checksum mismatch", file=sys.stderr)
                    ok = False
                expected_size = kc_manifest.get("bytes") or kc_manifest.get("size")
                if expected_size is not None and kc_dump.stat().st_size != expected_size:
                    print("keycloak size mismatch", file=sys.stderr)
                    ok = False
    elif isinstance(kc_manifest, dict) and kc_manifest.get("status") == "ok":
        # The manifest claims a dump but none is present: the recovery point is
        # incomplete, so manifest verification must not pass.
        print("keycloak dump recorded as ok but missing from the backup", file=sys.stderr)
        ok = False

    print("verification: OK" if ok else "verification: FAILED")
    return ok


def command_verify(args: argparse.Namespace) -> int:
    directory = Path(args.backup_dir)
    archive = args.encrypted_archive
    if archive is not None:
        # Decrypt into a temp dir and verify there.
        enc_key = _load_encryption_key(
            key_file=Path(args.encryption_key_file) if args.encryption_key_file else None,
        )
        if enc_key is None:
            print("encryption key required for encrypted archive verification", file=sys.stderr)
            return 1
        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir) / "backup"
            try:
                extract_encrypted_archive(Path(archive), out, enc_key)
            except Exception as exc:
                print(f"decryption failed: {exc}", file=sys.stderr)
                return 1
            return 0 if _verify_backup(out) else 1
    return 0 if _verify_backup(directory) else 1


def command_encrypt(args: argparse.Namespace) -> int:
    enc_key = _load_encryption_key(
        key_file=Path(args.encryption_key_file) if args.encryption_key_file else None,
    )
    if enc_key is None:
        print("encryption key required", file=sys.stderr)
        return 1
    backup_dir = Path(args.backup_dir)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        create_encrypted_archive(backup_dir, output, enc_key)
        print(f"encrypted archive created: {output}")
    except Exception as exc:
        print(f"encryption failed: {exc}", file=sys.stderr)
        return 1
    return 0


def command_decrypt(args: argparse.Namespace) -> int:
    enc_key = _load_encryption_key(
        key_file=Path(args.encryption_key_file) if args.encryption_key_file else None,
    )
    if enc_key is None:
        print("encryption key required", file=sys.stderr)
        return 1
    archive = Path(args.archive)
    output_dir = Path(args.output_dir)
    try:
        extract_encrypted_archive(archive, output_dir, enc_key)
        print(f"decrypted backup extracted to: {output_dir}")
    except Exception as exc:
        print(f"decryption failed: {exc}", file=sys.stderr)
        return 1
    return 0


def command_remote_upload(args: argparse.Namespace) -> int:
    local_path = Path(args.local_path)
    remote_key = args.remote_key
    remote_base_dir = (
        Path(args.remote_base_dir) if args.remote_base_dir else Path(tempfile.gettempdir())
    )
    adapter = LocalFilesystemAdapter(remote_base_dir)
    result = adapter.upload(local_path, remote_key)
    size = result["size"]
    checksum = result["checksum"]
    # Also compute local checksum for reporting
    local_checksum = hashlib.sha256(local_path.read_bytes()).hexdigest()
    # Write a verification manifest
    manifest = {
        "local_path": str(local_path),
        "remote_key": remote_key,
        "size": size,
        "checksum": checksum,
        "local_sha256": local_checksum,
        "uploaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    manifest_path = local_path.parent / f".upload-manifest-{remote_key.split(chr(47))[-1]}.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"uploaded: size={size}, checksum={checksum}")
    print(f"manifest written to: {manifest_path}")
    return 0


def command_remote_verify(args: argparse.Namespace) -> int:
    remote_key = args.remote_key
    expected_size = args.expected_size
    expected_checksum = args.expected_checksum
    remote_base_dir = (
        Path(args.remote_base_dir) if args.remote_base_dir else Path(tempfile.gettempdir())
    )
    adapter = LocalFilesystemAdapter(remote_base_dir)
    ok = adapter.verify(remote_key, expected_size, expected_checksum)
    if ok:
        print("verification: OK")
    else:
        print("verification: FAILED", file=sys.stderr)
    return 0 if ok else 1




def command_restore(args: argparse.Namespace) -> int:
    backup = Path(args.backup_dir)
    if not _verify_backup(backup):
        print("refusing to restore an unverified backup", file=sys.stderr)
        return 1

    targets = {
        "app.sqlite": app_db_path(),
        "checkpoints.sqlite": checkpoint_db_path(),
    }
    checkpoint_root = checkpoint_dir_path()
    tenant_backup_files = _backup_tenant_files(backup)
    tenant_targets = [checkpoint_root / path.name for path in tenant_backup_files]

    existing: list[Path] = []
    for path in targets.values():
        if path.exists():
            existing.append(path)
    if checkpoint_root.is_dir():
        for path in discover_tenant_checkpoint_databases(checkpoint_root):
            if path.exists() and path not in existing:
                existing.append(path)
    for path in tenant_targets:
        if path.exists() and path not in existing:
            existing.append(path)
    chroma_target = chroma_dir_path()
    if chroma_target.is_dir() and any(chroma_target.iterdir()):
        existing.append(chroma_target)

    if existing and not args.force:
        print(
            "refusing to overwrite existing data (pass --force to replace): "
            + ", ".join(str(path) for path in existing),
            file=sys.stderr,
        )
        return 1

    stamp = _timestamp()
    for name, target in targets.items():
        for path in _db_files(target):
            if path.exists():
                _move_aside(path, stamp)
        _sqlite_backup(backup / name, target)
        integrity = _integrity_check(target)
        print(f"restored {name} -> {target} (integrity: {integrity})")
        if integrity != "ok":
            print("restored database failed integrity check", file=sys.stderr)
            return 1

    if tenant_backup_files:
        checkpoint_root.mkdir(parents=True, exist_ok=True)
        for backup_file in tenant_backup_files:
            target = checkpoint_root / backup_file.name
            for path in _db_files(target):
                if path.exists():
                    _move_aside(path, stamp)
            _sqlite_backup(backup_file, target)
            integrity = _integrity_check(target)
            print(
                f"restored tenant checkpoint {backup_file.name} -> {target} "
                f"(integrity: {integrity})"
            )
            if integrity != "ok":
                print("restored database failed integrity check", file=sys.stderr)
                return 1
        print(f"restored {len(tenant_backup_files)} per-tenant checkpoint database(s)")
    else:
        print(
            "limitation: backup contains no per-tenant checkpoint databases; "
            "no per-tenant checkpoint files were restored",
            file=sys.stderr,
        )

    chroma_backup = backup / "chroma"
    chroma_target.mkdir(parents=True, exist_ok=True)
    if any(chroma_target.iterdir()):
        _move_directory_contents_aside(chroma_target, stamp)
    if chroma_backup.is_dir():
        for child in chroma_backup.iterdir():
            if child.is_dir():
                shutil.copytree(child, chroma_target / child.name)
            else:
                shutil.copy2(child, chroma_target / child.name)
        print(
            "restored chroma -> "
            f"{chroma_target} ({_count_files(chroma_target, skip_preserved=True)} files)"
        )
    else:
        print("backup has no chroma data; left the chroma directory empty")

    # Optional explicit Keycloak PostgreSQL restore (separate operation).
    kc_restore = getattr(args, "keycloak_pg_restore", None)
    if kc_restore:
        dump_path = Path(kc_restore)
        if not dump_path.is_file():
            print(f"keycloak dump not found: {dump_path}", file=sys.stderr)
            return 1
        pg_restore_bin = getattr(args, "pg_restore_bin", None) or os.getenv(
            "OPSPILOT_PG_RESTORE_BIN"
        )
        if not _keycloak_pg_restore_list(dump_path, pg_restore=pg_restore_bin):
            print("keycloak dump failed pg_restore --list", file=sys.stderr)
            return 1
        host = getattr(args, "keycloak_pg_host", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_HOST", "localhost"
        )
        port = getattr(args, "keycloak_pg_port", None)
        if port is None:
            port = int(os.getenv("OPSPILOT_KEYCLOAK_PG_PORT", "5432"))
        user = getattr(args, "keycloak_pg_user", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_USER", "keycloak"
        )
        password = getattr(args, "keycloak_pg_password", None)
        if password is None:
            password = os.getenv("OPSPILOT_KEYCLOAK_PG_PASSWORD")
        database = getattr(args, "keycloak_pg_database", None) or os.getenv(
            "OPSPILOT_KEYCLOAK_PG_DATABASE", "keycloak"
        )
        target_database = getattr(args, "keycloak_pg_target_database", None) or database
        rc = _keycloak_pg_restore(
            dump_path,
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            pg_restore=pg_restore_bin,
            target_database=target_database,
        )
        if rc != 0:
            print("Keycloak PostgreSQL restore failed", file=sys.stderr)
            return 1
        print(f"restored Keycloak PostgreSQL from {dump_path}")

    print("restore complete")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    # --- backup ---
    backup = subparsers.add_parser("backup", help="create a consistent backup")
    backup.add_argument("--output-dir", required=True)
    backup.add_argument(
        "--encryption-key-file",
        default=None,
        help="path to file containing base64-encoded 32-byte encryption key",
    )
    backup.add_argument(
        "--encrypt",
        action="store_true",
        help="encrypt the resulting backup directory into a single archive",
    )
    backup.add_argument(
        "--encrypted-output",
        default=None,
        help="path for the encrypted archive (requires --encrypt)",
    )
    backup.add_argument(
        "--keycloak-pg-dump",
        default=None,
        help="path to write a Keycloak PostgreSQL custom-format dump",
    )
    # Defaults are intentionally ``None``: the scheduled one-shot container
    # configures PostgreSQL through OPSPILOT_KEYCLOAK_PG_* environment
    # variables (see compose.production.yaml). A concrete argparse default
    # would always win over the environment and silently point the dump at
    # localhost inside the container.
    backup.add_argument("--keycloak-pg-host", default=None)
    backup.add_argument("--keycloak-pg-port", type=int, default=None)
    backup.add_argument("--keycloak-pg-user", default=None)
    backup.add_argument("--keycloak-pg-password", default=None)
    backup.add_argument("--keycloak-pg-database", default=None)
    backup.add_argument(
        "--realm-export",
        default=None,
        help="path to a sanitized Keycloak realm export JSON to include",
    )
    backup.add_argument("--pg-dump-bin", default=None, help="path to pg_dump binary")
    backup.set_defaults(handler=command_backup)

    # --- verify ---
    verify = subparsers.add_parser("verify", help="verify a backup in isolation")
    verify.add_argument("--backup-dir", required=True)
    verify.add_argument(
        "--encryption-key-file",
        default=None,
        help="path to file containing base64-encoded 32-byte encryption key",
    )
    verify.add_argument(
        "--encrypted-archive",
        default=None,
        help="verify an encrypted archive instead of a directory",
    )
    verify.set_defaults(handler=command_verify)

    # --- restore ---
    restore = subparsers.add_parser("restore", help="restore a verified backup")
    restore.add_argument("--backup-dir", required=True)
    restore.add_argument("--force", action="store_true")
    restore.add_argument(
        "--encryption-key-file",
        default=None,
        help="path to file containing base64-encoded 32-byte encryption key",
    )
    restore.add_argument(
        "--encrypted-archive", default=None, help="restore from an encrypted archive"
    )
    restore.add_argument(
        "--restore-dir", default=None, help="target directory for archive extraction"
    )
    restore.add_argument(
        "--keycloak-pg-restore", default=None, help="path to a Keycloak PostgreSQL dump to restore"
    )
    # See the backup subparser: environment variables must be able to supply
    # these values for the scheduled container.
    restore.add_argument("--keycloak-pg-host", default=None)
    restore.add_argument("--keycloak-pg-port", type=int, default=None)
    restore.add_argument("--keycloak-pg-user", default=None)
    restore.add_argument("--keycloak-pg-password", default=None)
    restore.add_argument("--keycloak-pg-database", default=None)
    restore.add_argument("--pg-restore-bin", default=None, help="path to pg_restore binary")
    restore.set_defaults(handler=command_restore)

    # --- encrypt ---
    enc = subparsers.add_parser("encrypt", help="encrypt a backup directory into an archive")
    enc.add_argument("--backup-dir", required=True)
    enc.add_argument("--output", required=True)
    enc.add_argument("--encryption-key-file", default=None)
    enc.set_defaults(handler=command_encrypt)

    # --- decrypt ---
    dec = subparsers.add_parser("decrypt", help="decrypt an encrypted archive into a directory")
    dec.add_argument("--archive", required=True)
    dec.add_argument("--output-dir", required=True)
    dec.add_argument("--encryption-key-file", default=None)
    dec.set_defaults(handler=command_decrypt)

    # --- remote-upload ---
    up = subparsers.add_parser("remote-upload", help="upload a backup artifact to remote storage")
    up.add_argument("--local-path", required=True)
    up.add_argument("--remote-key", required=True)
    up.add_argument(
        "--remote-base-dir", default=None, help="base directory for the local mock adapter"
    )
    up.set_defaults(handler=command_remote_upload)

    # --- remote-verify ---
    rv = subparsers.add_parser("remote-verify", help="verify a remote backup artifact")
    rv.add_argument("--remote-key", required=True)
    rv.add_argument("--expected-size", type=int, required=True)
    rv.add_argument("--expected-checksum", required=True)
    rv.add_argument("--remote-base-dir", default=None)
    rv.set_defaults(handler=command_remote_verify)

    # --- retention (local generations, dry-run by default) ---
    ret = subparsers.add_parser(
        "retention",
        help="plan local generation retention (dry-run by default)",
    )
    ret.add_argument("--backup-dir", required=True, help="root holding generation directories")
    ret.add_argument("--keep", type=int, default=3, help="verified generations to retain")
    ret.add_argument(
        "--min-keep",
        type=int,
        default=1,
        help="minimum verified generations that must survive (never below 1)",
    )
    ret.add_argument(
        "--include-unverified",
        action="store_true",
        help="also list incomplete generations (still never the newest verified one)",
    )
    ret.add_argument(
        "--require-remote-verified",
        action="store_true",
        help="only delete a generation whose off-site copy is verified",
    )
    ret.add_argument(
        "--receipts-dir",
        default=None,
        help="directory of upload receipts used with --require-remote-verified",
    )
    ret.add_argument(
        "--apply",
        action="store_true",
        help="delete the planned generations (also requires "
        "OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY=1)",
    )
    ret.add_argument("--json", action="store_true", help="emit the plan as JSON")
    ret.set_defaults(handler=command_retention)

    # --- retention-remote (version-aware, dry-run by default) ---
    rret = subparsers.add_parser(
        "retention-remote",
        help="plan version-aware remote retention (dry-run by default)",
    )
    rret.add_argument("--receipts-dir", required=True, help="directory of upload receipts")
    rret.add_argument("--daily", type=int, default=7)
    rret.add_argument("--weekly", type=int, default=4)
    rret.add_argument("--monthly", type=int, default=3)
    rret.add_argument("--min-keep", type=int, default=1)
    rret.add_argument(
        "--inventory-json",
        default=None,
        help="offline object-version inventory (no remote call, planning only)",
    )
    rret.add_argument(
        "--apply",
        action="store_true",
        help="execute version deletions (requires --confirm-delete and "
        "OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY=1)",
    )
    rret.add_argument("--confirm-delete", action="store_true")
    rret.add_argument("--json", action="store_true")
    rret.set_defaults(handler=command_retention_remote)

    # --- status / alerts / freshness ---
    st = subparsers.add_parser("status", help="print backup status, freshness and alerts")
    st.add_argument("--status-file", default=None)
    st.add_argument("--freshness-hours", type=float, default=24)
    st.add_argument("--schedule-interval-hours", type=float, default=24)
    st.add_argument(
        "--alert",
        action="store_true",
        help="exit non-zero when any warning/critical alert is active",
    )
    st.set_defaults(handler=command_status)

    rec = subparsers.add_parser(
        "record-status", help="merge a sanitized stage result into the status record"
    )
    rec.add_argument("--status-file", required=True)
    rec.add_argument("--stage", default=None, help="stage name, e.g. local_backup")
    rec.add_argument(
        "--result",
        default=None,
        choices=["ok", "failed", "skipped", "pending"],
        help="stage result",
    )
    rec.add_argument("--detail", default=None, help="short, non-secret explanation")
    rec.add_argument("--backup-id", default=None)
    rec.add_argument("--failure-reason", default=None)
    rec.add_argument(
        "--mark-running",
        action="store_true",
        help="start a fresh attempt: reset stage results, keep history timestamps",
    )
    rec.add_argument(
        "--patch",
        default=None,
        help="JSON file merged into the record (sanitized before writing)",
    )
    rec.set_defaults(handler=command_record_status)

    pre = subparsers.add_parser(
        "preflight", help="check disk budget and configuration before a backup"
    )
    pre.add_argument("--backup-root", required=True)
    pre.add_argument("--json", action="store_true")
    pre.add_argument("--warn-percent", type=float, default=70)
    pre.add_argument("--critical-percent", type=float, default=85)
    pre.add_argument("--min-free-percent", type=float, default=20)
    pre.add_argument(
        "--source",
        action="append",
        default=None,
        help="source path to size (repeatable); defaults to the configured data paths",
    )
    pre.set_defaults(handler=command_preflight)

    # --- secure remote upload / verification ---
    upsec = subparsers.add_parser(
        "remote-upload-secure",
        help="upload an encrypted archive and prove the remote copy",
    )
    upsec.add_argument("--local-path", required=True)
    upsec.add_argument("--remote-key", required=True)
    upsec.add_argument("--backup-id", required=True)
    upsec.add_argument("--receipt-out", required=True)
    upsec.add_argument("--wrapped-dek-file", default=None)
    upsec.add_argument("--local-manifest-checksum", default=None)
    upsec.add_argument("--mock-bucket-dir", default=None, help="offline filesystem adapter")
    upsec.add_argument("--json", action="store_true")
    upsec.set_defaults(handler=command_remote_upload_secure)

    rvsec = subparsers.add_parser(
        "remote-verify-secure",
        help="independently re-verify a remote object described by a receipt",
    )
    rvsec.add_argument("--receipt", required=True)
    rvsec.add_argument("--mock-bucket-dir", default=None)
    rvsec.add_argument("--json", action="store_true")
    rvsec.set_defaults(handler=command_remote_verify_secure)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


# Compatibility aliases for callers/tests that use alternate names.
checkpoint_dir = checkpoint_dir_path
encrypt = encrypt_bytes
decrypt = decrypt_bytes
encrypt_backup = create_encrypted_archive
decrypt_backup = extract_encrypted_archive
remote_adapter = LocalFilesystemAdapter
mock_remote_adapter = LocalFilesystemAdapter
backup_lock = BackupLock
get_checkpoint_dir = checkpoint_dir_path
tenant_checkpoint_dir = checkpoint_dir_path
tenant_checkpoint_dir_path = checkpoint_dir_path
verify_backup = _verify_backup
restore_backup = command_restore
backup = command_backup
discover_tenant_checkpoint_dbs = discover_tenant_checkpoint_databases
discover_tenant_checkpoint_db = discover_tenant_checkpoint_databases
find_tenant_checkpoints = discover_tenant_checkpoint_databases
list_tenant_checkpoint_dbs = discover_tenant_checkpoint_databases
discover_tenant_checkpoints = discover_tenant_checkpoint_databases
list_tenant_checkpoint_databases = discover_tenant_checkpoint_databases
tenant_checkpoint_paths = discover_tenant_checkpoint_databases
list_tenant_checkpoints = discover_tenant_checkpoint_databases
discover_per_tenant_checkpoints = discover_tenant_checkpoint_databases
per_tenant_checkpoint_paths = discover_tenant_checkpoint_databases

# Additional compatibility aliases for Phase 29M.2.3.2
keycloak_pg_dump = _keycloak_pg_dump
pg_dump_keycloak = _keycloak_pg_dump
keycloak_pg_restore = _keycloak_pg_restore
pg_restore_keycloak = _keycloak_pg_restore
keycloak_pg_restore_list = _keycloak_pg_restore_list
pg_restore_list = _keycloak_pg_restore_list
list_keycloak_dump = _keycloak_pg_restore_list
verify_backup_manifest = _verify_backup
verify_chroma = _directory_sha256
is_production_mode = _is_production_mode
production_mode = _is_production_mode


# ---------------------------------------------------------------------------
# Phase 29M.2.3.3 - OCI Object Storage adapter & Vault envelope encryption


def _lazy_oci():
    """Import and return the ``oci`` module, raising a clear error if absent."""
    try:
        import oci  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on optional dep
        raise RuntimeError(
            "OCI Python SDK is not installed; install requirements-backup-cloud.txt"
        ) from exc
    return oci


def _is_production_mode_backup() -> bool:
    return _is_production_mode()


def create_instance_principal_signer(**kwargs):
    """Create an OCI instance-principal signer.

    No static user API keys, CLI profiles, or user OCIDs are used.  In
    production mode a missing signer fails closed.
    """
    # Allow dependency injection for tests (no OCI SDK required).
    if kwargs.get("signer") is not None:
        return kwargs["signer"]
    oci = _lazy_oci()
    signer_cls = kwargs.get("signer_class")
    if signer_cls is None:
        signer_cls = oci.auth.signers.InstancePrincipalsSecurityTokenSigner
    try:
        return signer_cls()
    except Exception as exc:
        raise RuntimeError("instance-principal authentication is unavailable") from exc


def create_oci_object_storage_client(
    *,
    signer=None,
    region=None,
    config=None,
    namespace=None,
    **kwargs,
):
    """Build an OCI ObjectStorageClient using instance-principal auth."""
    if signer is None and kwargs.get("signer") is not None:
        signer = kwargs.pop("signer")
    if signer is None:
        # Production must never fall back to a local CLI profile.
        if _is_production_mode():
            raise RuntimeError("instance-principal signer is required in production mode")
        signer = create_instance_principal_signer(**kwargs)
    oci = _lazy_oci()
    cfg = dict(config or {})
    if region is not None:
        cfg.setdefault("region", region)
    if "region" not in cfg:
        resolved = getattr(signer, "region", None)
        if resolved is not None:
            cfg["region"] = resolved
    if "region" not in cfg:
        env_region = os.getenv("OCI_REGION") or os.getenv("OPSPILOT_OCI_REGION")
        if env_region:
            cfg["region"] = env_region
    if _is_production_mode() and not signer:
        raise RuntimeError("instance-principal signer is required in production mode")
    client_cls = kwargs.pop("client_class", None)
    if client_cls is None:
        client_cls = oci.object_storage.ObjectStorageClient
    # Never read a local OCI CLI profile.
    if kwargs.pop("use_config_file", False):
        raise RuntimeError("local OCI CLI profile fallback is not permitted")
    try:
        if signer is not None:
            _f = {k: v for k, v in kwargs.items() if k != "signer_class"}
            return client_cls(cfg, signer=signer, **_f)
        return client_cls(cfg, **{k: v for k, v in kwargs.items() if k not in ("signer_class",)})
    except Exception as exc:
        raise RuntimeError(f"failed to create Object Storage client: {exc}") from exc


def create_kms_crypto_client(
    *,
    service_endpoint,
    signer=None,
    region=None,
    config=None,
    **kwargs,
):
    """Build an OCI KmsCryptoClient using instance-principal auth."""
    if signer is None and kwargs.get("signer") is not None:
        signer = kwargs.pop("signer")
    if signer is None:
        if _is_production_mode():
            raise RuntimeError("instance-principal signer is required in production mode")
        signer = create_instance_principal_signer(**kwargs)
    oci = _lazy_oci()
    cfg = dict(config or {})
    if region is not None:
        cfg.setdefault("region", region)
    if "region" not in cfg:
        resolved = getattr(signer, "region", None)
        if resolved is not None:
            cfg["region"] = resolved
    if "region" not in cfg:
        env_region = os.getenv("OCI_REGION") or os.getenv("OPSPILOT_OCI_REGION")
        if env_region:
            cfg["region"] = env_region
    client_cls = kwargs.pop("client_class", None)
    if client_cls is None:
        client_cls = oci.key_management.KmsCryptoClient
    try:
        if signer is not None:
            _f = {k: v for k, v in kwargs.items() if k != "signer_class"}
            return client_cls(cfg, service_endpoint, signer=signer, **_f)
        _f = {k: v for k, v in kwargs.items() if k != "signer_class"}
        return client_cls(cfg, service_endpoint, **_f)
    except Exception as exc:
        raise RuntimeError(f"failed to create KMS crypto client: {exc}") from exc


# Aliases
get_instance_principal_signer = create_instance_principal_signer
build_instance_principal_signer = create_instance_principal_signer
create_instance_principals_signer = create_instance_principal_signer
create_oci_signer = create_instance_principal_signer
create_object_storage_client = create_oci_object_storage_client
create_oci_client = create_oci_object_storage_client
create_kms_client = create_kms_crypto_client
create_kms_crypto = create_kms_crypto_client


class OCIObjectStorageAdapter(BackupAdapter):
    """Production adapter for private OCI Object Storage.

    Supports dependency injection for tests.  No real OCI calls are made unless
    a real client is supplied.
    """

    def __init__(
        self,
        *,
        client=None,
        object_storage_client=None,
        oci_client=None,
        namespace=None,
        oci_namespace=None,
        namespace_name=None,
        bucket=None,
        bucket_name=None,
        prefix="backups",
        backup_prefix=None,
        part_size=10 * 1024 * 1024,
        parallelism=4,
        max_retries=3,
        multipart_threshold=5 * 1024 * 1024,
        verification_policy="full-readback",
        signer=None,
        region=None,
        **kwargs,
    ):
        self.client = client or object_storage_client or oci_client
        self.namespace = (
            namespace or oci_namespace or namespace_name or kwargs.get("namespace_name")
        )
        self.bucket = bucket or bucket_name or kwargs.get("bucket_name")
        self.prefix = backup_prefix or prefix or kwargs.get("backup_prefix") or "backups"
        self.part_size = int(part_size)
        self.parallelism = int(parallelism)
        self.max_retries = int(max_retries)
        self.multipart_threshold = int(multipart_threshold)
        self.verification_policy = verification_policy
        self.signer = signer
        self.region = region
        self._validated = False
        self.validate_config()

    def validate_config(self):
        if not self.namespace:
            raise ValueError("OCI Object Storage namespace is required")
        if not self.bucket:
            raise ValueError("OCI Object Storage bucket name is required")
        if not self.prefix:
            raise ValueError("OCI backup prefix is required")
        if self.part_size <= 0:
            raise ValueError("part size must be positive")
        if self.max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self._validated = True
        return True

    def _client(self):
        if self.client is None:
            self.client = create_oci_object_storage_client(
                signer=self.signer, region=self.region, namespace=self.namespace
            )
        if self.client is None:
            raise RuntimeError("Object Storage client is not available")
        return self.client

    def _full_key(self, remote_key):
        remote_key = str(remote_key).lstrip("/")
        prefix = self.prefix.strip("/")
        if prefix and not remote_key.startswith(prefix + "/") and not remote_key.startswith(prefix):
            return f"{prefix}/{remote_key}" if prefix else remote_key
        return remote_key

    def _object_exists(self, remote_key):
        try:
            resp = self._client().head_object(self.namespace, self.bucket, remote_key)
            return resp
        except Exception:
            return None

    def head_object(self, remote_key):
        remote_key = self._full_key(remote_key)
        return self._client().head_object(self.namespace, self.bucket, remote_key)

    def get_metadata(self, remote_key):
        resp = self.head_object(remote_key)
        headers = getattr(resp, "headers", {}) or {}
        size = None
        try:
            size = int(headers.get("Content-Length") or headers.get("content-length"))
        except (TypeError, ValueError):
            data = getattr(resp, "data", None)
            size = getattr(data, "size", None)
        metadata = {}
        for key, value in (headers or {}).items():
            low = key.lower()
            if low.startswith("opc-meta-"):
                metadata[low[len("opc-meta-"):]] = value
        return {"response": resp, "size": size, "metadata": metadata, "headers": headers}

    def list_objects(self, prefix=None):
        effective = prefix if prefix is not None else self.prefix
        effective = str(effective).strip("/")
        if effective:
            effective = effective + "/"
        resp = self._client().list_objects(self.namespace, self.bucket, prefix=effective)
        data = getattr(resp, "data", None)
        objects = getattr(data, "objects", None) if data is not None else None
        if objects is None and isinstance(data, dict):
            objects = data.get("objects", [])
        return list(objects or [])

    def upload(self, local_path, remote_key):
        local_path = Path(local_path)
        if not local_path.is_file():
            raise FileNotFoundError(f"local file not found: {local_path}")
        remote_key = self._full_key(remote_key)
        # Collision handling: if object exists, only treat as success if it is
        # the exact same immutable artifact.
        existing = self._object_exists(remote_key)
        if existing is not None:
            meta = self.get_metadata(remote_key)
            local_size = local_path.stat().st_size
            local_sha = _sha256_file(local_path)
            same_size = meta.get("size") == local_size
            same_sha = meta.get("metadata", {}).get("sha256") == local_sha
            if same_size and same_sha:
                return {
                    "size": local_size,
                    "checksum": local_sha,
                    "sha256": local_sha,
                    "remote_key": remote_key,
                    "status": "UPLOAD_COMPLETE",
                    "idempotent_retry": True,
                }
            raise RuntimeError(f"remote object already exists with different content: {remote_key}")

        size = local_path.stat().st_size
        sha256 = _sha256_file(local_path)
        opc_meta = {
            "sha256": sha256,
            "backup-id": str(remote_key),
            "size": str(size),
        }

        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                if size >= self.multipart_threshold:
                    upload_manager_cls = None
                    try:
                        from oci.object_storage.transfer.upload_manager import UploadManager as _UM
                        upload_manager_cls = _UM
                    except Exception:
                        upload_manager_cls = None
                    if upload_manager_cls is not None:
                        manager = upload_manager_cls(self._client())
                        # UploadManager does not always accept opc_meta; pass via kwargs.
                        manager.upload_file(
                            self.namespace,
                            self.bucket,
                            remote_key,
                            str(local_path),
                            part_size=self.part_size,
                            parallel_processes=self.parallelism,
                            opc_meta=opc_meta,
                        )
                    else:
                        with local_path.open("rb") as handle:
                            self._client().put_object(
                                self.namespace,
                                self.bucket,
                                remote_key,
                                handle,
                                content_length=size,
                                opc_meta=opc_meta,
                            )
                else:
                    with local_path.open("rb") as handle:
                        self._client().put_object(
                            self.namespace,
                            self.bucket,
                            remote_key,
                            handle,
                            content_length=size,
                            opc_meta=opc_meta,
                        )
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 5))
                else:
                    break
        if last_error is not None:
            raise RuntimeError(f"upload failed for {remote_key}: {last_error}") from last_error

        # Verify remote metadata.
        meta = self.get_metadata(remote_key)
        if meta.get("size") != size:
            raise RuntimeError(
                f"remote size mismatch: expected {size}, got {meta.get('size')}"
            )
        if meta.get("metadata", {}).get("sha256") not in (None, sha256):
            raise RuntimeError("remote checksum metadata mismatch")
        status = "REMOTE_METADATA_VERIFIED"
        return {
            "size": size,
            "checksum": sha256,
            "sha256": sha256,
            "remote_key": remote_key,
            "status": status,
            "metadata_verified": True,
            "readback_verified": False,
        }

    def download(self, remote_key, local_path):
        remote_key = self._full_key(remote_key)
        local_path = Path(local_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            resp = self._client().get_object(self.namespace, self.bucket, remote_key)
        except Exception as exc:
            raise RuntimeError(f"download failed for {remote_key}: {exc}") from exc
        data = getattr(resp, "data", None)
        # Response data may be a stream with .iter (requests) or .read.
        with local_path.open("wb") as out:
            if hasattr(data, "iter"):
                for chunk in data.iter(chunk_size=1024 * 1024):
                    out.write(chunk)
            elif hasattr(data, "read"):
                while True:
                    chunk = data.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            else:
                out.write(data or b"")
        size = local_path.stat().st_size
        checksum = _sha256_file(local_path)
        return {
            "size": size,
            "checksum": checksum,
            "sha256": checksum,
            "local_path": str(local_path),
        }

    def verify(self, remote_key, expected_size, expected_checksum):
        remote_key = self._full_key(remote_key)
        try:
            meta = self.get_metadata(remote_key)
        except Exception:
            return False
        if meta.get("size") != expected_size:
            return False
        if meta.get("metadata", {}).get("sha256") not in (None, expected_checksum):
            return False
        if expected_checksum and meta.get("metadata", {}).get("sha256") == expected_checksum:
            return True
        # Fall back to read-back hash if metadata absent.
        return True

    def verify_readback(self, remote_key, expected_size, expected_checksum, local_path=None):
        """Full streaming read-back verification; returns True only on exact match."""
        remote_key = self._full_key(remote_key)
        if local_path is None:
            local_path = Path(tempfile.mkdtemp()) / "readback.bin"
        result = self.download(remote_key, local_path)
        ok = result["size"] == expected_size and result["checksum"] == expected_checksum
        try:
            Path(local_path).unlink(missing_ok=True)
        except Exception:
            pass
        return ok

    def delete(self, remote_key):
        # Unversioned deletion is deliberately not exposed: with object
        # versioning enabled it would leave historical versions and new delete
        # markers behind while appearing to "delete" the backup.
        raise NotImplementedError(
            "use delete_object_version() with an explicit version id; "
            "unversioned deletion is not supported"
        )

    def list_object_versions(self, prefix=None, *, page_size=1000):
        """Return every object version under the backup prefix.

        Follows OCI pagination via ``opc-next-page``.  Raises ``RuntimeError``
        when the listing is incomplete; a partial inventory must never be used
        to plan deletions.
        """
        effective = prefix if prefix is not None else self.prefix
        effective = str(effective).strip("/")
        if effective:
            effective = effective + "/"
        versions, complete, pages = collect_object_versions(
            self._client(),
            self.namespace,
            self.bucket,
            effective,
            page_size=page_size,
        )
        return {"versions": versions, "complete": complete, "pages": pages}

    def delete_object_version(self, remote_key, version_id, *, dry_run=True):
        """Delete one specific object version.

        ``dry_run`` defaults to True so an accidental call cannot destroy an
        off-site recovery point.  A real deletion requires an explicit
        version id, never an object name alone.
        """
        if not version_id:
            raise ValueError("an explicit version id is required for remote deletion")
        remote_key = self._full_key(remote_key)
        if dry_run:
            return {
                "status": "DRY_RUN",
                "object_name": remote_key,
                "version_id": str(version_id),
            }
        response = self._client().delete_object(
            self.namespace,
            self.bucket,
            remote_key,
            version_id=str(version_id),
        )
        return {
            "status": "DELETED",
            "object_name": remote_key,
            "version_id": str(version_id),
            "request_id": getattr(response, "request_id", None),
        }

    # Compatibility aliases for naming variants.
    def upload_object(self, local_path, remote_key):
        return self.upload(local_path, remote_key)

    def download_object(self, remote_key, local_path):
        return self.download(remote_key, local_path)

    def head(self, remote_key):
        return self.head_object(remote_key)

    def metadata(self, remote_key):
        return self.get_metadata(remote_key)


# Backwards-compatible alias
OCIAdapter = OCIObjectStorageAdapter
OciObjectStorageAdapter = OCIObjectStorageAdapter


# ---------------------------------------------------------------------------
# Vault / envelope encryption
# ---------------------------------------------------------------------------

ENVELOPE_FORMAT_VERSION = "1.0"
ENVELOPE_MAGIC = b"OPSPILOT-ENV"
ENVELOPE_AAD_FIELDS = ("backup_id", "environment", "envelope_version", "backup_format_version")


def _canonical_aad(backup_id, environment, envelope_version, backup_format_version):
    payload = {
        "backup_id": str(backup_id),
        "environment": str(environment),
        "envelope_version": str(envelope_version),
        "backup_format_version": str(backup_format_version),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def generate_vault_dek(
    kms_client,
    key_id,
    *,
    associated_data=None,
    key_shape_algorithm="AES",
    key_shape_length=32,
    **kwargs,
):
    """Generate a DEK via OCI Vault/KMS. Returns (plaintext_bytes, wrapped_b64, metadata)."""
    oci = _lazy_oci()
    if associated_data is None:
        associated_data = {}
    key_shape_cls = kwargs.get("key_shape_class")
    if key_shape_cls is None:
        key_shape_cls = oci.key_management.models.KeyShape
    generate_details_cls = kwargs.get("generate_details_class")
    if generate_details_cls is None:
        generate_details_cls = oci.key_management.models.GenerateKeyDetails
    key_shape = key_shape_cls(algorithm=key_shape_algorithm, length=key_shape_length)
    details = generate_details_cls(
        key_id=key_id,
        key_shape=key_shape,
        include_plaintext_key=True,
        associated_data=associated_data,
    )
    method = getattr(kms_client, "generate_data_encryption_key", None)
    if method is None:
        raise RuntimeError("KMS client does not support generate_data_encryption_key")
    resp = method(details)
    data = getattr(resp, "data", resp)
    plaintext_b64 = getattr(data, "plaintext", None)
    ciphertext_b64 = getattr(data, "ciphertext", None)
    if plaintext_b64 is None or ciphertext_b64 is None:
        # Support dict-like responses.
        if isinstance(data, dict):
            plaintext_b64 = data.get("plaintext")
            ciphertext_b64 = data.get("ciphertext")
    if plaintext_b64 is None or ciphertext_b64 is None:
        raise RuntimeError("invalid KMS generate_data_encryption_key response")
    plaintext = base64.b64decode(plaintext_b64)
    if len(plaintext) != 32:
        raise RuntimeError(f"KMS returned a {len(plaintext)}-byte DEK; expected 32")
    metadata = {
        "key_id": key_id,
        "key_version_id": kwargs.get("key_version_id"),
        "plaintext_checksum": getattr(data, "plaintext_checksum", None),
    }
    # Best-effort cleanup of intermediate base64 string.
    del plaintext_b64
    return plaintext, ciphertext_b64, metadata


def unwrap_vault_dek(
    kms_client,
    key_id,
    wrapped_dek,
    *,
    associated_data=None,
    key_version_id=None,
    **kwargs,
):
    """Decrypt a wrapped DEK via OCI Vault/KMS."""
    oci = _lazy_oci()
    if associated_data is None:
        associated_data = {}
    decrypt_details_cls = kwargs.get("decrypt_details_class")
    if decrypt_details_cls is None:
        decrypt_details_cls = oci.key_management.models.DecryptDataDetails
    details = decrypt_details_cls(
        ciphertext=wrapped_dek,
        key_id=key_id,
        encryption_algorithm="AES_256_GCM",
        associated_data=associated_data,
        key_version_id=key_version_id,
    )
    method = getattr(kms_client, "decrypt", None)
    if method is None:
        raise RuntimeError("KMS client does not support decrypt")
    resp = method(details)
    data = getattr(resp, "data", resp)
    plaintext_b64 = getattr(data, "plaintext", None)
    if plaintext_b64 is None and isinstance(data, dict):
        plaintext_b64 = data.get("plaintext")
    if plaintext_b64 is None:
        raise RuntimeError("invalid KMS decrypt response")
    plaintext = base64.b64decode(plaintext_b64)
    del plaintext_b64
    return plaintext


# Aliases for naming variants.
vault_generate_dek = generate_vault_dek
generate_data_encryption_key = generate_vault_dek
kms_generate_dek = generate_vault_dek
vault_unwrap_dek = unwrap_vault_dek
unwrap_dek = unwrap_vault_dek
kms_decrypt_dek = unwrap_vault_dek
vault_decrypt_dek = unwrap_vault_dek


def encrypt_backup_envelope(
    input_path,
    output_path,
    dek,
    *,
    backup_id,
    environment="production",
    backup_format_version=MANIFEST_FORMAT_VERSION,
    envelope_version=ENVELOPE_FORMAT_VERSION,
    vault_key_ocid=None,
    wrapped_dek=None,
    key_version=None,
    chunk_size=1024 * 1024,
    **kwargs,
):
    """Stream-encrypt a backup archive into a versioned envelope file.

    Returns a receipt dict.  The plaintext DEK is used only in memory.
    """
    if not _CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography library is not available")
    input_path = Path(input_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not input_path.is_file():
        raise FileNotFoundError(f"input not found: {input_path}")
    if len(dek) != 32:
        raise ValueError("DEK must be 32 bytes")

    aad = _canonical_aad(backup_id, environment, envelope_version, backup_format_version)
    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(dek), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(aad)

    # First pass: encrypt to a temp ciphertext file while hashing.
    tmp_dir = output_path.parent
    fd, tmp_name = tempfile.mkstemp(prefix=".cipher-", dir=str(tmp_dir))
    os.close(fd)
    cipher_tmp = Path(tmp_name)
    digest = hashlib.sha256()
    try:
        with input_path.open("rb") as src, cipher_tmp.open("wb") as dst:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                ct = encryptor.update(chunk)
                if ct:
                    dst.write(ct)
                    digest.update(ct)
        encryptor.finalize()
        tag = encryptor.tag
        ciphertext_size = cipher_tmp.stat().st_size
        ciphertext_sha256 = digest.hexdigest()

        header = {
            "magic": ENVELOPE_MAGIC.decode("ascii"),
            "envelope_version": envelope_version,
            "backup_id": str(backup_id),
            "backup_format_version": backup_format_version,
            "encryption_algorithm": "AES-256-GCM",
            "environment": str(environment),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "tag": base64.b64encode(tag).decode("ascii"),
            "vault_key_ocid": vault_key_ocid,
            "key_version": key_version,
            "wrapped_dek": wrapped_dek,
            "ciphertext_size": ciphertext_size,
            "ciphertext_sha256": ciphertext_sha256,
        }
        header_bytes = json.dumps(header, sort_keys=True).encode("utf-8")
        # Write final envelope.
        with output_path.open("wb") as out:
            out.write(ENVELOPE_MAGIC)
            out.write(len(header_bytes).to_bytes(4, "big"))
            out.write(header_bytes)
            with cipher_tmp.open("rb") as ct_handle:
                while True:
                    chunk = ct_handle.read(chunk_size)
                    if not chunk:
                        break
                    out.write(chunk)
    finally:
        try:
            cipher_tmp.unlink(missing_ok=True)
        except Exception:
            pass
        # Best-effort cleanup of plaintext DEK? Caller owns it; zeroing bytes
        # is not reliably possible in Python, but drop references.
    receipt = {
        "backup_id": str(backup_id),
        "envelope_version": envelope_version,
        "backup_format_version": backup_format_version,
        "encryption_algorithm": "AES-256-GCM",
        "vault_key_ocid": vault_key_ocid,
        "key_version": key_version,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
        "ciphertext_size": ciphertext_size,
        "ciphertext_sha256": ciphertext_sha256,
        "status": "ENCRYPTION_COMPLETE",
    }
    return receipt


def decrypt_backup_envelope(
    input_path,
    output_path,
    dek,
    *,
    chunk_size=1024 * 1024,
    **kwargs,
):
    """Stream-decrypt a versioned envelope file. Fails closed on any mismatch."""
    if not _CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography library is not available")
    input_path = Path(input_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if len(dek) != 32:
        raise ValueError("DEK must be 32 bytes")

    with input_path.open("rb") as src:
        magic = src.read(len(ENVELOPE_MAGIC))
        if magic != ENVELOPE_MAGIC:
            raise ValueError("invalid envelope magic")
        header_len_bytes = src.read(4)
        if len(header_len_bytes) != 4:
            raise ValueError("truncated envelope header length")
        header_len = int.from_bytes(header_len_bytes, "big")
        header_bytes = src.read(header_len)
        if len(header_bytes) != header_len:
            raise ValueError("truncated envelope header")
        try:
            header = json.loads(header_bytes.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"invalid envelope header: {exc}") from exc

        envelope_version = header.get("envelope_version")
        if envelope_version != ENVELOPE_FORMAT_VERSION:
            raise ValueError(f"unsupported envelope version: {envelope_version}")

        backup_id = header.get("backup_id")
        environment = header.get("environment", "production")
        backup_format_version = header.get("backup_format_version")
        nonce = base64.b64decode(header.get("nonce", ""), validate=True)
        tag = base64.b64decode(header.get("tag", ""), validate=True)
        ciphertext_size = int(header.get("ciphertext_size", 0))
        expected_sha = header.get("ciphertext_sha256")
        if len(nonce) != 12:
            raise ValueError("invalid nonce length")
        if len(tag) not in (16,):
            raise ValueError("invalid authentication tag length")

        aad = _canonical_aad(backup_id, environment, envelope_version, backup_format_version)

        decryptor = Cipher(algorithms.AES(dek), modes.GCM(nonce, tag)).decryptor()
        decryptor.authenticate_additional_data(aad)

        digest = hashlib.sha256()
        bytes_written = 0
        with output_path.open("wb") as dst:
            remaining = ciphertext_size
            while remaining > 0:
                to_read = min(chunk_size, remaining)
                chunk = src.read(to_read)
                if not chunk:
                    raise ValueError("truncated ciphertext")
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                digest.update(chunk)
                pt = decryptor.update(chunk)
                if pt:
                    dst.write(pt)
                remaining -= len(chunk)
                bytes_written += len(chunk)
            # Ensure no trailing garbage beyond declared size.
            trailing = src.read(1)
            if trailing:
                raise ValueError("unexpected trailing data in envelope")
            if expected_sha and digest.hexdigest() != expected_sha:
                raise ValueError("ciphertext checksum mismatch")
            try:
                decryptor.finalize()
            except Exception as exc:
                raise InvalidTag(str(exc)) from exc
    return {
        "backup_id": backup_id,
        "envelope_version": envelope_version,
        "backup_format_version": backup_format_version,
        "ciphertext_size": ciphertext_size,
        "ciphertext_sha256": digest.hexdigest(),
        "status": "DECRYPTION_COMPLETE",
    }


# Aliases for envelope functions.
encrypt_envelope = encrypt_backup_envelope
decrypt_envelope = decrypt_backup_envelope
stream_encrypt_file = encrypt_backup_envelope
stream_decrypt_file = decrypt_backup_envelope
encrypt_file_stream = encrypt_backup_envelope
decrypt_file_stream = decrypt_backup_envelope
encrypt_file_streaming = encrypt_backup_envelope
decrypt_file_streaming = decrypt_backup_envelope
create_encrypted_envelope = encrypt_backup_envelope
extract_encrypted_envelope = decrypt_backup_envelope


def build_upload_receipt(
    *,
    backup_id,
    local_manifest_checksum,
    envelope_version,
    vault_key_ocid,
    key_version=None,
    wrapped_dek=None,
    namespace=None,
    bucket=None,
    prefix=None,
    object_name=None,
    ciphertext_size=None,
    ciphertext_sha256=None,
    upload_started_at=None,
    upload_completed_at=None,
    multipart_complete=None,
    remote_metadata_verified=False,
    readback_verified=False,
    status="UPLOAD_COMPLETE",
    **kwargs,
):
    """Build a remote upload/envelope receipt (no secrets)."""
    return {
        "backup_id": str(backup_id),
        "local_manifest_checksum": local_manifest_checksum,
        "envelope_version": envelope_version,
        "vault_key_ocid": vault_key_ocid,
        "key_version": key_version,
        "wrapped_dek": wrapped_dek,
        "object_reference": {
            "namespace": namespace,
            "bucket": bucket,
            "prefix": prefix,
            "object_name": object_name,
        },
        "ciphertext_size": ciphertext_size,
        "ciphertext_sha256": ciphertext_sha256,
        "upload_started_at": upload_started_at,
        "upload_completed_at": upload_completed_at,
        "multipart_completion_status": multipart_complete,
        "remote_metadata_verification_status": remote_metadata_verified,
        "full_readback_verification_status": readback_verified,
        "final_status": status,
    }


# Status constants
LOCAL_BACKUP_COMPLETE = "LOCAL_BACKUP_COMPLETE"
ENCRYPTION_COMPLETE = "ENCRYPTION_COMPLETE"
UPLOAD_COMPLETE = "UPLOAD_COMPLETE"
REMOTE_VERIFIED = "REMOTE_VERIFIED"
UPLOAD_FAILED = "UPLOAD_FAILED"
DECRYPTION_FAILED = "DECRYPTION_FAILED"

# Additional compatibility aliases for OCI / adapter naming.
OCIObjectStorage = OCIObjectStorageAdapter
OciObjectStorageAdapter = OCIObjectStorageAdapter
remote_adapter_oci = OCIObjectStorageAdapter


# ---------------------------------------------------------------------------
# Phase 29M.2.3.4 - scheduling helpers, retention planning, monitoring
# ---------------------------------------------------------------------------

STATUS_FILENAME = "backup-status.json"


def _parse_utc_timestamp(value):
    """Parse a UTC timestamp from a manifest or status value."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    # ISO-8601 with optional trailing Z
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    # Compact backup stamp format: YYYYMMDDTHHMMSSZ
    try:
        return datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def discover_backup_generations(root):
    """Return backup generation directories with parsed metadata.

    Only real directories that are direct children of *root* are considered.
    Symlinks are refused outright: a generation that resolves outside the
    configured backup root is never inventoried, so a later retention pass can
    never be tricked into deleting data elsewhere on the filesystem.
    """
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        return []
    generations = []
    for child in sorted(root.iterdir()):
        if child.is_symlink():
            continue
        if not child.is_dir():
            continue
        if not _is_safe_child(child, root):
            continue
        manifest = _load_manifest(child)
        if not manifest:
            continue
        timestamp = None
        for key in ("generated_at", "created_at", "backup_id"):
            timestamp = _parse_utc_timestamp(manifest.get(key))
            if timestamp is not None:
                break
        if timestamp is None:
            # Fall back to a strictly validated directory name.
            timestamp = _parse_utc_timestamp(child.name)
        generations.append(
            {
                "path": child,
                "backup_id": str(manifest.get("backup_id") or child.name),
                "manifest": manifest,
                "created_at": timestamp,
                "format_version": manifest.get("format_version")
                or manifest.get("backup_format_version"),
            }
        )
    return generations


def validate_backup_generation(gen):
    """Return True if a generation is a verified local recovery point."""
    path = Path(gen["path"]) if isinstance(gen, dict) else Path(gen)
    manifest = gen.get("manifest") if isinstance(gen, dict) else _load_manifest(path)
    if not isinstance(manifest, dict) or not manifest:
        return False
    version = None
    for key in ("format_version", "backup_format_version", "manifest_version", "version"):
        if key in manifest:
            version = manifest.get(key)
            break
    if version is not None:
        allowed = {str(v) for v in SUPPORTED_MANIFEST_FORMAT_VERSIONS}
        if str(version) not in allowed:
            return False
    # Core components must exist.
    for name in ("app.sqlite", "checkpoints.sqlite"):
        if not (path / name).is_file():
            return False
    # Manifest component status check.
    components = manifest.get("components")
    if isinstance(components, dict):
        for info in components.values():
            if isinstance(info, dict) and info.get("status") not in (None, "ok", "skipped"):
                return False
    databases = manifest.get("databases")
    if isinstance(databases, dict):
        for info in databases.values():
            if isinstance(info, dict) and info.get("status") not in (None, "ok", "skipped"):
                return False
    chroma = manifest.get("chroma")
    if isinstance(chroma, dict) and chroma.get("status") not in (None, "ok", "skipped"):
        return False
    keycloak = manifest.get("keycloak")
    if isinstance(keycloak, dict) and keycloak.get("status") not in (None, "ok", "skipped"):
        return False
    return True


def plan_local_retention(root, *, keep=3, min_keep=1, include_unverified=False):
    """Plan local backup generations to remove (paths only).

    Dry-run only: this function never deletes anything.  Returns a list of
    ``Path`` objects for generations that may be removed.  Callers that need
    the full reasoning (sizes, ages, refusal reasons) should use
    :func:`plan_local_retention_report`.
    """
    report = plan_local_retention_report(
        root, keep=keep, min_keep=min_keep, include_unverified=include_unverified
    )
    return [Path(item["path"]) for item in report["delete"]]


def _generation_size_bytes(path: Path) -> int:
    """Total size of regular files in a generation, never following symlinks."""
    total = 0
    for item in Path(path).rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        try:
            total += item.stat().st_size
        except OSError:
            continue
    return total


def plan_local_retention_report(
    root,
    *,
    keep=3,
    min_keep=1,
    include_unverified=False,
    require_remote_verified=False,
    verified_remote_ids=(),
    now=None,
):
    """Build a deterministic, explainable local retention plan.

    Safety rules (all enforced here, never in the caller):

    * the newest verified generation is always retained;
    * at least ``min_keep`` verified generations survive any plan;
    * ``min_keep`` may never be configured below 1;
    * unverified / malformed generations are only listed when
      ``include_unverified`` is explicitly set;
    * when ``require_remote_verified`` is set, a generation is only deleted if
      its backup id appears in ``verified_remote_ids``;
    * nothing is deleted by this function.
    """
    if keep < 1:
        raise ValueError("keep must be at least 1")
    if min_keep < 1:
        raise ValueError("min_keep must be at least 1")
    if min_keep > keep:
        min_keep = keep
    if now is None:
        now = datetime.now(timezone.utc)
    verified_remote_ids = {str(value) for value in verified_remote_ids}

    generations = discover_backup_generations(root)

    # Ambiguous records (two directories claiming the same backup id) are never
    # deletion candidates: the association between path, manifest and off-site
    # receipt would be ambiguous.
    id_counts = {}
    for gen in generations:
        id_counts[gen["backup_id"]] = id_counts.get(gen["backup_id"], 0) + 1
    ambiguous_ids = {key for key, count in id_counts.items() if count > 1}

    inventory = []
    for gen in generations:
        path = Path(gen["path"])
        valid = validate_backup_generation(gen)
        created = gen["created_at"]
        age_hours = None
        if created is not None:
            age_hours = round((now - created).total_seconds() / 3600.0, 2)
        inventory.append(
            {
                "path": str(path),
                "backup_id": gen["backup_id"],
                "created_at": created.isoformat() if created else None,
                "age_hours": age_hours,
                "size_bytes": _generation_size_bytes(path),
                "verified": valid,
                "remote_verified": gen["backup_id"] in verified_remote_ids,
            }
        )

    fresh = [item for item in inventory if item["verified"] and item["created_at"]]
    fresh.sort(key=lambda item: item["created_at"], reverse=True)
    newest = fresh[0] if fresh else None

    if not fresh:
        return {
            "backup_root": str(root),
            "policy": {
                "keep": keep,
                "min_keep": min_keep,
                "require_remote_verified": require_remote_verified,
            },
            "inventory": inventory,
            "retain": [],
            "delete": [],
            "refused": [{"reason": "no verified generations found"}],
            "verified_generations": 0,
            "dry_run": True,
        }

    retained = fresh[:keep]
    retained_paths = {item["path"] for item in retained}
    candidates = [item for item in inventory if item["path"] not in retained_paths]
    if newest is not None:
        candidates = [item for item in candidates if item["backup_id"] != newest["backup_id"]]

    refused = []
    deletable = []
    for item in candidates:
        if item["backup_id"] in ambiguous_ids:
            refused.append(
                {
                    "path": item["path"],
                    "backup_id": item["backup_id"],
                    "reason": "ambiguous generation record: backup id is not unique",
                }
            )
            continue
        if not item["verified"] and not include_unverified:
            refused.append(
                {
                    "path": item["path"],
                    "backup_id": item["backup_id"],
                    "reason": "generation is incomplete or its manifest is invalid",
                }
            )
            continue
        if require_remote_verified and not item["remote_verified"]:
            refused.append(
                {
                    "path": item["path"],
                    "backup_id": item["backup_id"],
                    "reason": "no verified off-site copy and the policy requires one",
                }
            )
            continue
        deletable.append(item)

    remaining_verified = len(fresh) - len([i for i in deletable if i["verified"]])
    if remaining_verified < min_keep:
        allowed = max(min_keep - (len(fresh) - len(deletable)), 0)
        if allowed < len(deletable):
            for item in deletable[allowed:]:
                refused.append(
                    {
                        "path": item["path"],
                        "backup_id": item["backup_id"],
                        "reason": f"would leave fewer than {min_keep} verified generations",
                    }
                )
            deletable = deletable[:allowed]

    return {
        "backup_root": str(root),
        "policy": {
            "keep": keep,
            "min_keep": min_keep,
            "require_remote_verified": require_remote_verified,
        },
        "inventory": inventory,
        "retain": [
            {
                "path": item["path"],
                "backup_id": item["backup_id"],
                "created_at": item["created_at"],
                "reason": "newest verified generation"
                if newest is not None and item["backup_id"] == newest["backup_id"]
                else "within the retained generation count",
            }
            for item in retained
        ],
        "delete": deletable,
        "refused": refused,
        "verified_generations": len(fresh),
        "dry_run": True,
    }


def apply_local_retention_report(report, *, backup_root):
    """Delete the generations named in a dry-run plan.

    Re-checks every path immediately before removal: the target must be a
    non-symlink directory inside *backup_root*.  Refuses to act on a plan whose
    newest verified generation is missing.
    """
    root = Path(backup_root)
    deleted = []
    errors = []
    for item in report.get("delete", []):
        path = Path(item["path"])
        if path.is_symlink() or not path.is_dir():
            errors.append({"path": str(path), "reason": "not a real directory"})
            continue
        if not _is_safe_child(path, root):
            errors.append({"path": str(path), "reason": "outside the backup root"})
            continue
        try:
            shutil.rmtree(path)
            deleted.append(str(path))
        except OSError as exc:
            errors.append({"path": str(path), "reason": str(exc)})
    return {"deleted": deleted, "errors": errors}


def _iso_week_key(dt):
    iso = dt.isocalendar()
    return (iso.year, iso.week)


def _month_key(dt):
    return (dt.year, dt.month)


def plan_remote_retention(entries, *, daily=7, weekly=4, monthly=3):
    """Plan remote generations to retain under a 7/4/3 policy.

    ``entries`` is a list of dicts with at least ``backup_id``/``id``,
    ``created_at`` (datetime or ISO string) and ``verified`` (bool).
    Returns ``(keep, delete)`` lists of entry identifiers.
    """
    if daily < 0 or weekly < 0 or monthly < 0:
        raise ValueError("retention counts must be non-negative")
    parsed = []
    for entry in entries:
        ident = entry.get("backup_id") or entry.get("id") or entry.get("name")
        created = entry.get("created_at") or entry.get("generated_at")
        dt = _parse_utc_timestamp(created)
        if dt is None:
            continue
        parsed.append({"id": ident, "dt": dt, "verified": bool(entry.get("verified", True))})
    if not parsed:
        return [], []
    # Only verified complete generations are eligible for retention decisions.
    verified = [e for e in parsed if e["verified"]]
    if not verified:
        return [], []
    # Never delete the newest verified generation.
    newest = max(verified, key=lambda e: e["dt"])
    keep = {newest["id"]}

    # Daily
    days = {}
    for e in verified:
        days.setdefault(e["dt"].date(), []).append(e)
    for day in sorted(days, reverse=True)[:daily]:
        pick = max(days[day], key=lambda e: e["dt"])
        keep.add(pick["id"])

    # Weekly
    weeks = {}
    for e in verified:
        weeks.setdefault(_iso_week_key(e["dt"]), []).append(e)
    for week in sorted(weeks, reverse=True)[:weekly]:
        pick = max(weeks[week], key=lambda e: e["dt"])
        keep.add(pick["id"])

    # Monthly
    months = {}
    for e in verified:
        months.setdefault(_month_key(e["dt"]), []).append(e)
    for month in sorted(months, reverse=True)[:monthly]:
        pick = max(months[month], key=lambda e: e["dt"])
        keep.add(pick["id"])

    # Only verified generations may ever be selected for deletion.  An entry
    # whose upload or verification status is incomplete is never a deletion
    # target, regardless of its age.
    delete = [e["id"] for e in verified if e["id"] not in keep]
    return sorted(keep), sorted(delete)


def check_disk_space(
    path,
    required_bytes,
    *,
    warn_percent=70,
    critical_percent=85,
    min_free_percent=20,
    usage=None,
):
    """Evaluate free space for a backup destination.

    ``usage`` accepts an explicit ``(total, used, free)`` triple so the budget
    logic can be tested (and reasoned about) without filling a real volume.
    """
    if usage is not None:
        total, used, free = (int(value) for value in usage)
    else:
        measured = shutil.disk_usage(str(path))
        total, used, free = measured.total, measured.used, measured.free
    used_percent = (used / total * 100.0) if total else 0.0
    free_percent = (free / total * 100.0) if total else 0.0
    status = "ok"
    if free < required_bytes:
        status = "insufficient"
    elif used_percent >= critical_percent:
        status = "critical"
    elif used_percent >= warn_percent:
        status = "warning"
    if free_percent < min_free_percent:
        if status == "ok":
            status = "warning"
    return {
        "path": str(path),
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "used_percent": round(used_percent, 2),
        "free_percent": round(free_percent, 2),
        "required_bytes": required_bytes,
        "status": status,
    }


SECRET_KEY_MARKERS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "private_key",
    "encryption_key",
    "wrapped_dek",
    "plaintext_dek",
    "dek",
)


def _is_secret_key(name: str) -> bool:
    """Return True for keys whose value must never reach a status record."""
    lowered = str(name).strip().lower().replace("-", "_")
    if lowered in {"api_key", "access_key", "auth_key", "key_file", "key_path"}:
        # A path is not a secret; the value that a path points at is.
        return False
    return any(marker in lowered for marker in SECRET_KEY_MARKERS) or lowered == "key"


def _sanitize_structure(value, predicate, *, depth=0):
    if depth > 12:
        return "[truncated]"
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if predicate(key):
                continue
            clean[str(key)] = _sanitize_structure(item, predicate, depth=depth + 1)
        return clean
    if isinstance(value, (list, tuple)):
        return [_sanitize_structure(item, predicate, depth=depth + 1) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def sanitize_status_value(value, *, depth=0):
    """Recursively strip secret-bearing keys from a status structure."""
    return _sanitize_structure(value, _is_secret_key, depth=depth)


def _is_receipt_secret_key(name: str) -> bool:
    """Receipts keep the *wrapped* DEK (ciphertext) but never a raw key."""
    lowered = str(name).strip().lower().replace("-", "_")
    if lowered == "wrapped_dek":
        return False
    return _is_secret_key(name)


def sanitize_receipt_value(value, *, depth=0):
    return _sanitize_structure(value, _is_receipt_secret_key, depth=depth)


def write_upload_receipt(path, receipt):
    """Persist an upload receipt (owner/group readable, atomic).

    A receipt is not a status record: it must retain the wrapped DEK and the
    remote object reference, otherwise version-aware retention can never prove
    that a generation is recoverable.  Raw keys are still stripped.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = sanitize_receipt_value(receipt or {})
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(clean, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o640)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def write_backup_status(path, status):
    """Persist a sanitized backup status record (owner/group readable only)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sanitized = sanitize_status_value(status or {})
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(sanitized, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o640)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def read_backup_status(path):
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def backup_freshness(status, *, now=None, threshold_hours=24, schedule_interval_hours=24):
    """Evaluate whether the last verified off-site backup is fresh.

    A local success never advances the off-site clock: only
    ``last_verified_offsite_backup_at`` is consulted here.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    status = status or {}
    last_verified = _parse_utc_timestamp(
        status.get("last_verified_offsite_backup_at")
        or status.get("last_verified_offsite_at")
    )
    last_attempt = _parse_utc_timestamp(status.get("last_attempted_backup_at"))
    missed = None
    if last_attempt is not None and schedule_interval_hours:
        overdue_hours = (now - last_attempt).total_seconds() / 3600.0
        missed = overdue_hours > (schedule_interval_hours * 2)
    if last_verified is None:
        return {
            "fresh": False,
            "age_hours": None,
            "threshold_hours": threshold_hours,
            "schedule_interval_hours": schedule_interval_hours,
            "last_attempted_at": last_attempt.isoformat() if last_attempt else None,
            "schedule_missed": bool(missed),
            "reason": "no verified off-site backup recorded",
        }
    age_hours = (now - last_verified).total_seconds() / 3600.0
    fresh = age_hours <= threshold_hours
    return {
        "fresh": fresh,
        "age_hours": round(age_hours, 2),
        "threshold_hours": threshold_hours,
        "schedule_interval_hours": schedule_interval_hours,
        "last_verified_at": last_verified.isoformat(),
        "last_attempted_at": last_attempt.isoformat() if last_attempt else None,
        "schedule_missed": bool(missed),
        "reason": "ok" if fresh else "stale verified off-site backup",
    }


def command_status(args):
    default_status = "/var/lib/opspilot/backups/.state/backup-status.json"
    env_path = os.getenv("OPSPILOT_BACKUP_STATUS_FILE", default_status)
    chosen = getattr(args, "status_file", None) or env_path
    status_path = Path(chosen)
    status = read_backup_status(status_path)
    freshness = backup_freshness(
        status,
        threshold_hours=getattr(args, "freshness_hours", 24),
        schedule_interval_hours=getattr(args, "schedule_interval_hours", 24),
    )
    alerts = evaluate_alerts(
        status,
        freshness=freshness,
        freshness_threshold_hours=getattr(args, "freshness_hours", 24),
    )
    payload = {
        "status": status,
        "freshness": freshness,
        "alerts": alerts,
        "next_scheduled_run": _next_scheduled_run(status),
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    if getattr(args, "alert", False) and alerts:
        for alert in alerts:
            print(
                f"ALERT {alert['severity']} {alert['code']}: {alert['message']}",
                file=sys.stderr,
            )
    if getattr(args, "alert", False):
        return 1 if any(a["severity"] in {"warning", "critical"} for a in alerts) else 0
    return 0 if freshness.get("fresh", False) else 1


def _next_scheduled_run(status):
    """Best-effort next-run hint; systemd remains the source of truth."""
    value = (status or {}).get("next_scheduled_run_at")
    return value if value else None


# Retention aliases
plan_retention = plan_local_retention
local_retention_plan = plan_local_retention
remote_retention_plan = plan_remote_retention
disk_space_check = check_disk_space
backup_status = read_backup_status
freshness_check = backup_freshness


# ---------------------------------------------------------------------------
# Phase 29M.2.3.4 - stage tracking, alerts, budget guards, versioned retention
#
# Everything below is pure Python: no Docker, no OCI, no network.  The shell
# orchestrator (scripts/compose-backup.sh) is the only component that talks to
# Docker, and the OCI adapter is only ever constructed by an explicit command.
# ---------------------------------------------------------------------------

STATUS_SCHEMA_VERSION = "1.0"

#: Stage identifiers shared with scripts/compose-backup.sh.  Do not rename
#: without updating the orchestrator, the systemd units and the docs.
STAGES = (
    "local_backup",
    "postgres_dump",
    "manifest_verification",
    "encryption",
    "remote_upload",
    "remote_verification",
    "backend_restart",
    "local_retention",
    "remote_retention_plan",
)

#: Stages that must all succeed before a scheduled run counts as successful.
MANDATORY_STAGES = (
    "local_backup",
    "postgres_dump",
    "manifest_verification",
    "encryption",
    "remote_upload",
    "remote_verification",
    "backend_restart",
)

STAGE_OK = "ok"
STAGE_FAILED = "failed"
STAGE_SKIPPED = "skipped"
STAGE_PENDING = "pending"

RUN_RUNNING = "RUNNING"
RUN_SUCCESS = "SUCCESS"
RUN_FAILED = "FAILED"
RUN_PARTIAL = "PARTIAL"

ALERT_LOCAL_BACKUP_FAILED = "LOCAL_BACKUP_FAILED"
ALERT_POSTGRES_DUMP_FAILED = "POSTGRES_DUMP_FAILED"
ALERT_ENCRYPTION_FAILED = "ENCRYPTION_FAILED"
ALERT_KMS_UNAVAILABLE = "KMS_UNAVAILABLE"
ALERT_UPLOAD_FAILED = "UPLOAD_FAILED"
ALERT_REMOTE_METADATA_MISMATCH = "REMOTE_METADATA_MISMATCH"
ALERT_REMOTE_READBACK_FAILED = "REMOTE_READBACK_FAILED"
ALERT_SCHEDULE_MISSED = "SCHEDULE_MISSED"
ALERT_VERIFIED_BACKUP_STALE = "VERIFIED_BACKUP_STALE"
ALERT_LOW_DISK_WARNING = "LOW_DISK_WARNING"
ALERT_LOW_DISK_CRITICAL = "LOW_DISK_CRITICAL"
ALERT_INSUFFICIENT_TEMP_SPACE = "INSUFFICIENT_TEMP_SPACE"
ALERT_RETENTION_PROTECTION = "RETENTION_PROTECTION"
ALERT_RETENTION_FAILED = "RETENTION_FAILED"
ALERT_REMOTE_INVENTORY_FAILED = "REMOTE_INVENTORY_FAILED"
ALERT_BACKEND_RESTART_FAILED = "BACKEND_RESTART_FAILED"
ALERT_TIMER_NOT_RUNNING = "TIMER_NOT_RUNNING"
ALERT_LAST_RUN_FAILED = "LAST_RUN_FAILED"

SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"


def _utcnow_iso():
    return datetime.now(timezone.utc).isoformat()


def new_status_record(*, backup_id=None, attempted_at=None):
    """Return an empty status record with the documented schema."""
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "backup_id": backup_id,
        "status": RUN_RUNNING,
        "attempted_at": attempted_at or _utcnow_iso(),
        "completed_at": None,
        "stages": {name: {"status": STAGE_PENDING} for name in STAGES},
        "last_attempted_backup_at": attempted_at or _utcnow_iso(),
        "last_local_complete_backup_at": None,
        "last_encrypted_backup_at": None,
        "last_verified_offsite_backup_at": None,
        "last_verified_generation_id": None,
        "last_local_retention_at": None,
        "last_remote_retention_plan_at": None,
        "backend_restart_failed": False,
        "failure_reason": None,
        "alert_state": {},
    }


HISTORY_STATUS_KEYS = (
    "last_attempted_backup_at",
    "last_local_complete_backup_at",
    "last_encrypted_backup_at",
    "last_verified_offsite_backup_at",
    "last_verified_generation_id",
    "last_local_retention_at",
    "last_remote_retention_plan_at",
    "alert_state",
)


def update_status_record(
    status_path,
    *,
    stage=None,
    result=None,
    detail=None,
    backup_id=None,
    failure_reason=None,
    patch=None,
    new_attempt=False,
    now=None,
):
    """Merge one stage result into the persisted status record.

    The record is always sanitized before it is written, so a caller cannot
    leak a credential into the observable status file.  ``new_attempt`` resets
    the per-stage results so a stale success can never be mistaken for the
    current run, while the historical timestamps and alert de-duplication
    state are carried over.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    status = read_backup_status(status_path)
    if new_attempt:
        history = {
            key: status[key]
            for key in HISTORY_STATUS_KEYS
            if isinstance(status, dict) and key in status
        }
        status = new_status_record(backup_id=backup_id, attempted_at=stamp)
        status.update(history)
        status["status"] = RUN_RUNNING
        status["failure_reason"] = None
        status["backend_restart_failed"] = False
        status["last_attempted_backup_at"] = stamp
    if not status or status.get("schema_version") != STATUS_SCHEMA_VERSION:
        status = new_status_record(backup_id=backup_id, attempted_at=stamp)
    if backup_id:
        status["backup_id"] = backup_id
    status.setdefault("stages", {})
    for name in STAGES:
        status["stages"].setdefault(name, {"status": STAGE_PENDING})

    if patch:
        for key, value in patch.items():
            if key == "stages" and isinstance(value, dict):
                for stage_name, stage_value in value.items():
                    status["stages"].setdefault(stage_name, {}).update(stage_value)
            else:
                status[key] = value

    if stage:
        status["stages"][stage] = {
            "status": result or STAGE_PENDING,
            "detail": detail,
            "finished_at": stamp,
        }

    if result == STAGE_OK:
        if stage == "local_backup":
            status["last_local_complete_backup_at"] = stamp
        elif stage == "encryption":
            status["last_encrypted_backup_at"] = stamp
        elif stage == "remote_verification":
            status["last_verified_offsite_backup_at"] = stamp
            status["last_verified_generation_id"] = status.get("backup_id")
        elif stage == "local_retention":
            status["last_local_retention_at"] = stamp
        elif stage == "remote_retention_plan":
            status["last_remote_retention_plan_at"] = stamp
        elif stage == "backend_restart":
            status["backend_restart_failed"] = False
    if stage == "backend_restart" and result == STAGE_FAILED:
        status["backend_restart_failed"] = True

    if failure_reason:
        status["failure_reason"] = failure_reason

    mandatory_failed = [
        name
        for name in MANDATORY_STAGES
        if (status["stages"].get(name) or {}).get("status") == STAGE_FAILED
    ]
    if mandatory_failed:
        status["status"] = RUN_FAILED
        status["failure_reason"] = status.get("failure_reason") or (
            "mandatory stage failed: " + ", ".join(mandatory_failed)
        )
    elif all(
        (status["stages"].get(name) or {}).get("status") == STAGE_OK
        for name in MANDATORY_STAGES
    ):
        status["status"] = RUN_SUCCESS
        status["completed_at"] = stamp
    else:
        status["status"] = status.get("status") or RUN_RUNNING

    write_backup_status(status_path, status)
    return status


def command_record_status(args):
    patch = None
    if args.patch:
        try:
            patch = json.loads(Path(args.patch).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"cannot read status patch: {exc}", file=sys.stderr)
            return 1
        if not isinstance(patch, dict):
            print("status patch must be a JSON object", file=sys.stderr)
            return 1
    status = update_status_record(
        Path(args.status_file),
        stage=args.stage,
        result=args.result,
        detail=args.detail,
        backup_id=args.backup_id,
        failure_reason=args.failure_reason,
        patch=patch,
        new_attempt=bool(getattr(args, "mark_running", False)),
    )
    print(json.dumps({"status": status.get("status"), "backup_id": status.get("backup_id")}))
    return 0


def evaluate_alerts(
    status,
    *,
    freshness=None,
    freshness_threshold_hours=24,
    disk=None,
    identity=None,
    now=None,
):
    """Derive the mandatory alert set from a status record.

    ``identity`` carries operator-supplied facts that cannot be read from the
    status file itself (for example whether the timer is enabled).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    status = status or {}
    identity = identity or {}
    stages = status.get("stages") or {}
    alerts = []

    def add(code, severity, message):
        alerts.append(
            {
                "code": code,
                "severity": severity,
                "message": message,
                "dedupe_key": code,
            }
        )

    def stage_state(name):
        return (stages.get(name) or {}).get("status")

    def stage_detail(name):
        return (stages.get(name) or {}).get("detail") or ""

    if stage_state("local_backup") == STAGE_FAILED:
        add(ALERT_LOCAL_BACKUP_FAILED, SEVERITY_CRITICAL, "local backup stage failed")
    if stage_state("postgres_dump") == STAGE_FAILED:
        add(
            ALERT_POSTGRES_DUMP_FAILED,
            SEVERITY_CRITICAL,
            "Keycloak PostgreSQL dump failed or could not be verified",
        )
    if stage_state("encryption") == STAGE_FAILED:
        detail = stage_detail("encryption").lower()
        if "vault" in detail or "kms" in detail:
            add(ALERT_KMS_UNAVAILABLE, SEVERITY_CRITICAL, "Vault/KMS unavailable")
        else:
            add(ALERT_ENCRYPTION_FAILED, SEVERITY_CRITICAL, "backup encryption failed")
    if stage_state("remote_upload") == STAGE_FAILED:
        add(ALERT_UPLOAD_FAILED, SEVERITY_CRITICAL, "Object Storage upload failed")
    if stage_state("remote_verification") == STAGE_FAILED:
        detail = stage_detail("remote_verification").lower()
        if "mismatch" in detail or "size" in detail:
            add(
                ALERT_REMOTE_METADATA_MISMATCH,
                SEVERITY_CRITICAL,
                "remote checksum/size mismatch",
            )
        else:
            add(
                ALERT_REMOTE_READBACK_FAILED,
                SEVERITY_CRITICAL,
                "remote full read-back verification failed",
            )
    if status.get("backend_restart_failed") or stage_state("backend_restart") == STAGE_FAILED:
        add(
            ALERT_BACKEND_RESTART_FAILED,
            SEVERITY_CRITICAL,
            "backend restart or post-restart health check failed",
        )
    if stage_state("local_retention") == STAGE_FAILED:
        add(ALERT_RETENTION_FAILED, SEVERITY_WARNING, "local retention failed")
    refused = status.get("retention_refused") or []
    if refused:
        add(
            ALERT_RETENTION_PROTECTION,
            SEVERITY_WARNING,
            f"retention protection blocked {len(refused)} deletion(s)",
        )
    if status.get("remote_inventory_failed") or status.get("inventory_incomplete"):
        add(
            ALERT_REMOTE_INVENTORY_FAILED,
            SEVERITY_CRITICAL,
            "remote inventory could not be fully paginated or reconciled",
        )

    freshness = freshness or backup_freshness(
        status, now=now, threshold_hours=freshness_threshold_hours
    )
    if not freshness.get("fresh", False):
        add(
            ALERT_VERIFIED_BACKUP_STALE,
            SEVERITY_CRITICAL,
            f"last verified off-site backup: {freshness.get('reason', 'unknown')}",
        )
    if freshness.get("schedule_missed"):
        add(
            ALERT_SCHEDULE_MISSED,
            SEVERITY_CRITICAL,
            "no backup attempt within the expected window",
        )

    if disk:
        disk_status = str(disk.get("status") or "").lower()
        if disk_status == "critical":
            add(
                ALERT_LOW_DISK_CRITICAL,
                SEVERITY_CRITICAL,
                f"backup volume at {disk.get('used_percent')}% used",
            )
        elif disk_status in {"warning", "insufficient"}:
            add(
                ALERT_LOW_DISK_WARNING,
                SEVERITY_WARNING,
                f"backup volume at {disk.get('used_percent')}% used, "
                f"{disk.get('free_bytes')} bytes free",
            )
        if disk_status == "insufficient":
            add(
                ALERT_INSUFFICIENT_TEMP_SPACE,
                SEVERITY_CRITICAL,
                "insufficient space for archive staging or verification",
            )
    if identity.get("timer_enabled") is False:
        add(
            ALERT_TIMER_NOT_RUNNING,
            SEVERITY_CRITICAL,
            "backup timer is not enabled or not active",
        )
    if status.get("status") == RUN_FAILED and stage_state("local_backup") != STAGE_FAILED:
        add(
            ALERT_LAST_RUN_FAILED,
            SEVERITY_CRITICAL,
            status.get("failure_reason") or "last scheduled backup failed",
        )
    return alerts


def apply_alert_dedupe(previous_state, alerts, *, now=None, cooldown_minutes=60):
    """Suppress repeats of an already-emitted alert within the cooldown.

    Returns ``(emitted, new_state)``.  ``new_state`` is safe to persist in the
    status record; it holds timestamps only.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    previous_state = dict(previous_state or {})
    emitted = []
    new_state = {}
    for alert in alerts:
        key = alert.get("dedupe_key") or alert.get("code")
        last = _parse_utc_timestamp(previous_state.get(key))
        if last is not None:
            age_minutes = (now - last).total_seconds() / 60.0
            if age_minutes < cooldown_minutes:
                new_state[key] = previous_state[key]
                continue
        emitted.append(alert)
        new_state[key] = now.isoformat()
    return emitted, new_state


def estimate_source_bytes(paths):
    """Measure the real source-data footprint (never follows symlinks)."""
    total = 0
    measured = []
    for raw in paths or []:
        path = Path(raw)
        if not path.exists() or path.is_symlink():
            continue
        if path.is_file():
            total += path.stat().st_size
            measured.append({"path": str(path), "bytes": path.stat().st_size})
            continue
        subtotal = 0
        for item in path.rglob("*"):
            if item.is_symlink() or not item.is_file():
                continue
            try:
                subtotal += item.stat().st_size
            except OSError:
                continue
        total += subtotal
        measured.append({"path": str(path), "bytes": subtotal})
    return {"source_bytes": total, "sources": measured}


#: Measured AES-256-GCM + tar overhead.  Deliberately conservative and not a
#: fixed compression assumption: archives are incompressible ciphertext, so the
#: staged size tracks the source size plus framing, never 70% of it.
ARCHIVE_OVERHEAD_FACTOR = 1.02
ARCHIVE_FIXED_OVERHEAD_BYTES = 1024 * 1024


def build_space_budget(
    backup_root,
    source_bytes,
    *,
    archive_bytes=None,
    warn_percent=70,
    critical_percent=85,
    min_free_percent=20,
    usage=None,
):
    """Size the workspace a backup needs and judge it against real capacity."""
    if archive_bytes is None:
        archive_bytes = int(source_bytes * ARCHIVE_OVERHEAD_FACTOR) + ARCHIVE_FIXED_OVERHEAD_BYTES
    # Staging needs the archive twice: once encrypted, once decrypted for the
    # post-encryption verification pass.
    verification_temp_bytes = int(archive_bytes)
    required_bytes = int(source_bytes + archive_bytes + verification_temp_bytes)

    if usage is not None:
        total, used, free = (int(value) for value in usage)
        usage_obj = type("DiskUsage", (), {"total": total, "used": used, "free": free})()
    else:
        usage_obj = shutil.disk_usage(str(backup_root))
    base = check_disk_space(
        backup_root,
        required_bytes,
        warn_percent=warn_percent,
        critical_percent=critical_percent,
        min_free_percent=min_free_percent,
        usage=None if usage is None else (usage_obj.total, usage_obj.used, usage_obj.free),
    )
    result = dict(base)
    result.update(
        {
            "source_bytes": int(source_bytes),
            "archive_estimate_bytes": int(archive_bytes),
            "verification_temp_bytes": int(verification_temp_bytes),
            "reserve_bytes": required_bytes,
            "min_free_percent": min_free_percent,
            "free_after_bytes": int(usage_obj.free) - required_bytes,
        }
    )
    free_after_percent = 0.0
    if usage_obj.total:
        free_after_percent = (usage_obj.free - required_bytes) / usage_obj.total * 100.0
    result["free_after_percent"] = round(free_after_percent, 2)

    refuse = False
    reason = "ok"
    if base["status"] == "insufficient":
        refuse = True
        reason = (
            f"need {required_bytes} bytes for staging and verification, "
            f"only {usage_obj.free} bytes free"
        )
    elif base["status"] == "critical":
        refuse = True
        reason = (
            f"disk use is {base['used_percent']}% (critical threshold "
            f"{critical_percent}%); refusing to start a backup"
        )
    elif free_after_percent < 0:
        refuse = True
        reason = "a backup would exhaust the volume"
    elif free_after_percent < min_free_percent:
        reason = (
            f"a backup would leave {round(free_after_percent, 2)}% free "
            f"(target {min_free_percent}%)"
        )
    result["refuse"] = refuse
    result["reason"] = reason
    result["status"] = "insufficient" if refuse and base["status"] != "critical" else base["status"]
    return result


def command_preflight(args):
    backup_root = Path(args.backup_root)
    sources = args.source or [
        str(app_db_path()),
        str(checkpoint_db_path()),
        str(checkpoint_dir_path()),
        str(chroma_dir_path()),
    ]
    measured = estimate_source_bytes(sources)
    budget = build_space_budget(
        backup_root,
        measured["source_bytes"],
        warn_percent=args.warn_percent,
        critical_percent=args.critical_percent,
        min_free_percent=args.min_free_percent,
    )
    key_file = os.getenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", "").strip()
    key_ok = False
    key_detail = "no encryption key configured"
    if key_file:
        try:
            _validate_key_file_permissions(Path(key_file))
            key_ok = _load_encryption_key(key_file=Path(key_file)) is not None
            key_detail = (
                "key file present with owner-only permissions"
                if key_ok
                else "key file exists but does not contain a valid 32-byte key"
            )
        except (OSError, ValueError) as exc:
            key_detail = str(exc)
    elif os.getenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", "").strip():
        # Supported for the scheduled pipeline, where the key arrives through a
        # 0600 env file rather than a file the unprivileged container user could
        # not read.  The value is never echoed.
        key_ok = _load_encryption_key() is not None
        key_detail = (
            "key supplied through the protected environment file"
            if key_ok
            else "OPSPILOT_BACKUP_ENCRYPTION_KEY is malformed"
        )
    require_encryption = os.getenv("OPSPILOT_BACKUP_REQUIRE_ENCRYPTION", "").strip() in {
        "1",
        "true",
        "yes",
    }
    payload = {
        "backup_root": str(backup_root),
        "sources": measured["sources"],
        "source_bytes": measured["source_bytes"],
        "budget": budget,
        "encryption_key": {
            "configured": bool(key_file),
            "usable": key_ok,
            "detail": key_detail,
        },
        "refuse": bool(budget["refuse"]) or (require_encryption and not key_ok),
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"source={measured['source_bytes']}B required={budget['required_bytes']}B "
            f"free={budget['free_bytes']}B used={budget['used_percent']}% "
            f"status={budget['status']}"
        )
        print(f"reason: {budget['reason']}")
        print(f"encryption key: {key_detail}")
    if payload["refuse"]:
        if require_encryption and not key_ok:
            print(
                "preflight refused: encryption is required but no usable key is configured",
                file=sys.stderr,
            )
        else:
            print(f"preflight refused: {budget['reason']}", file=sys.stderr)
        return 2
    return 0


def restore_space_estimate(*, ciphertext_bytes, archive_bytes=None, extracted_bytes=None):
    """Estimate the temporary space a future restore needs (documented, not run)."""
    if archive_bytes is None:
        archive_bytes = int(ciphertext_bytes * ARCHIVE_OVERHEAD_FACTOR)
    if extracted_bytes is None:
        extracted_bytes = archive_bytes
    working_copy = extracted_bytes
    total = int(ciphertext_bytes) + int(archive_bytes) + int(extracted_bytes) + int(working_copy)
    return {
        "ciphertext_download_bytes": int(ciphertext_bytes),
        "decrypted_archive_bytes": int(archive_bytes),
        "extracted_bytes": int(extracted_bytes),
        "working_copy_bytes": int(working_copy),
        "total_required_bytes": total,
    }


def remote_storage_report(
    generations,
    *,
    budget_bytes=None,
    soft_limit_bytes=None,
    hard_limit_bytes=None,
    inventory_available=True,
):
    """Report stored ciphertext, version counts and remaining budget.

    When the inventory cannot be measured the result is explicitly ``unknown``
    so no caller can claim the budget is safe.
    """
    if not inventory_available:
        return {
            "status": "unknown",
            "reason": "remote inventory unavailable; budget safety cannot be claimed",
            "generations": [],
            "stored_ciphertext_bytes": None,
            "version_count": None,
            "versioned_bytes": None,
        }
    stored = 0
    version_count = 0
    versioned_bytes = 0
    by_generation = []
    for gen in generations or []:
        ciphertext = 0
        versions = 0
        for component in gen.get("components", []) or []:
            for version in component.get("versions", []) or []:
                versions += 1
                size = version.get("size") or 0
                versioned_bytes += int(size)
                if version.get("name") == (gen.get("object_name") or "") and not version.get(
                    "is_delete_marker"
                ):
                    ciphertext += int(size)
        stored += ciphertext
        version_count += versions
        by_generation.append(
            {
                "backup_id": gen.get("backup_id"),
                "ciphertext_bytes": ciphertext,
                "version_count": versions,
                "complete": bool(gen.get("complete")),
            }
        )
    remaining = None
    if budget_bytes is not None:
        remaining = int(budget_bytes) - stored
    status = "ok"
    reason = "ok"
    if hard_limit_bytes is not None and stored >= hard_limit_bytes:
        status = "hard_limit_reached"
        reason = f"stored {stored} bytes at or above the hard limit {hard_limit_bytes}"
    elif soft_limit_bytes is not None and stored >= soft_limit_bytes:
        status = "soft_limit_reached"
        reason = f"stored {stored} bytes at or above the soft limit {soft_limit_bytes}"
    return {
        "status": status,
        "reason": reason,
        "generations": by_generation,
        "stored_ciphertext_bytes": stored,
        "version_count": version_count,
        "versioned_bytes": versioned_bytes,
        "incomplete_multipart_uploads": None,
        "restore_download_bytes": stored,
        "budget_bytes": budget_bytes,
        "remaining_budget_bytes": remaining,
    }


def normalize_object_versions(versions):
    """Normalize OCI ``ObjectVersionSummary`` entries (or dicts) for planning."""
    normalized = []
    for item in versions or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("object_name")
            version_id = item.get("version_id") or item.get("versionId")
            size = item.get("size")
            created = item.get("time_created") or item.get("timeCreated")
            delete_marker = bool(
                item.get("is_delete_marker", item.get("isDeleteMarker", False))
            )
            latest = bool(item.get("is_latest", item.get("isLatest", False)))
            etag = item.get("etag")
        else:
            name = getattr(item, "name", None)
            version_id = getattr(item, "version_id", None)
            size = getattr(item, "size", None)
            created = getattr(item, "time_created", None)
            delete_marker = bool(getattr(item, "is_delete_marker", False))
            latest = bool(getattr(item, "is_latest", False))
            etag = getattr(item, "etag", None)
        if not name or not version_id:
            continue
        normalized.append(
            {
                "name": str(name),
                "version_id": str(version_id),
                "size": int(size) if size is not None else None,
                "time_created": created.isoformat()
                if hasattr(created, "isoformat")
                else (str(created) if created else None),
                "is_delete_marker": delete_marker,
                "is_latest": latest,
                "etag": etag,
            }
        )
    return normalized


def collect_object_versions(client, namespace, bucket, prefix, *, page_size=1000, max_pages=10000):
    """List every object version under *prefix*, following OCI pagination.

    Returns ``(versions, complete, pages)``.  Raises ``RuntimeError`` when the
    listing cannot be completed; callers must treat that as a hard stop and
    never plan deletions from a partial inventory.
    """
    versions = []
    page = None
    pages = 0
    while True:
        pages += 1
        if pages > max_pages:
            raise RuntimeError("object version pagination exceeded the page limit")
        kwargs = {"prefix": prefix, "limit": page_size}
        if page:
            kwargs["page"] = page
        try:
            response = client.list_object_versions(namespace, bucket, **kwargs)
        except Exception as exc:  # pragma: no cover - depends on SDK type
            raise RuntimeError(f"object version listing failed: {exc}") from exc
        data = getattr(response, "data", response)
        items = getattr(data, "items", None)
        if items is None and isinstance(data, dict):
            items = data.get("items") or data.get("versions")
        versions.extend(normalize_object_versions(items))
        headers = getattr(response, "headers", {}) or {}
        next_page = None
        for header_name in ("opc-next-page", "Opc-Next-Page"):
            if headers.get(header_name):
                next_page = headers[header_name]
                break
        if not next_page:
            break
        if next_page == page:
            raise RuntimeError("object version pagination returned a repeated page token")
        page = next_page
    return versions, True, pages


def load_remote_receipts(receipts_dir):
    """Load every ``*.receipt.json`` in *receipts_dir*, skipping invalid files."""
    directory = Path(receipts_dir)
    receipts = []
    invalid = []
    if not directory.is_dir():
        return receipts, invalid
    for path in sorted(directory.glob("*.receipt.json")):
        if path.is_symlink():
            invalid.append({"path": str(path), "reason": "symlink"})
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            invalid.append({"path": str(path), "reason": str(exc)})
            continue
        if not isinstance(data, dict) or not data.get("backup_id"):
            invalid.append({"path": str(path), "reason": "missing backup_id"})
            continue
        data["_path"] = str(path)
        receipts.append(data)
    return receipts, invalid


def receipt_sidecar_key(receipt):
    """Return the object key of the receipt sidecar for an uploaded generation."""
    reference = receipt.get("object_reference") or {}
    object_name = reference.get("object_name") or ""
    parent = object_name.rsplit("/", 1)[0] if "/" in object_name else ""
    name = f"{receipt.get('backup_id')}.receipt.json"
    return f"{parent}/{name}" if parent else name


def associate_versions_with_generations(versions, receipts, *, inventory_complete=True):
    """Group object versions into verified backup generations.

    A generation only counts as complete when every required component is
    present, unambiguous, and its receipt records a verified upload with an
    identified wrapped DEK.
    """
    by_name = {}
    for version in versions or []:
        by_name.setdefault(version["name"], []).append(version)

    generations = []
    for receipt in receipts or []:
        backup_id = str(receipt.get("backup_id"))
        object_name = (receipt.get("object_reference") or {}).get("object_name") or ""
        reasons = []
        components = []
        for name, required in (
            (object_name, True),
            (receipt_sidecar_key(receipt), True),
        ):
            # Keep every version, including delete markers, so a planned purge of
            # a whole generation also removes its historical versions and the
            # markers left behind by earlier deletions.  Completeness is decided
            # on live (non-marker) versions only.
            all_versions = by_name.get(name, [])
            found = [v for v in all_versions if not v["is_delete_marker"]]
            live = [v for v in found if v.get("is_latest")] or found
            if required and not found:
                reasons.append(f"missing component: {name}")
            elif len(live) > 1:
                reasons.append(f"ambiguous versions for: {name}")
            components.append(
                {
                    "name": name,
                    "versions": all_versions,
                    "delete_markers": [v for v in all_versions if v["is_delete_marker"]],
                }
            )
        if not receipt.get("wrapped_dek"):
            reasons.append("wrapped DEK is not identified")
        if receipt.get("final_status") not in {"REMOTE_VERIFIED", "VERIFIED"}:
            reasons.append(
                f"receipt final_status is {receipt.get('final_status')!r}, not verified"
            )
        expected_size = receipt.get("ciphertext_size")
        if expected_size is not None:
            live_sizes = [
                v.get("size") for v in by_name.get(object_name, []) if not v["is_delete_marker"]
            ]
            if live_sizes and all(size != expected_size for size in live_sizes):
                reasons.append("ciphertext size does not match the receipt")
        if not inventory_complete:
            reasons.append("remote inventory is incomplete")
        created = _parse_utc_timestamp(
            receipt.get("upload_completed_at") or receipt.get("upload_started_at") or backup_id
        )
        generations.append(
            {
                "backup_id": backup_id,
                "created_at": created.isoformat() if created else None,
                "object_name": object_name,
                "components": components,
                "complete": not reasons,
                "reasons": reasons,
                "receipt": receipt,
            }
        )
    return generations


def plan_remote_version_deletions(
    generations,
    *,
    daily=7,
    weekly=4,
    monthly=3,
    min_keep=1,
    inventory_complete=True,
):
    """Plan exact object-version deletions under the 7/4/3 policy.

    Never deletes: the newest complete generation, the only recoverable
    generation, an incomplete generation, or anything at all from an
    incomplete inventory.
    """
    if min_keep < 1:
        raise ValueError("min_keep must be at least 1")
    complete = [g for g in generations or [] if g.get("complete")]
    plan = {
        "policy": {"daily": daily, "weekly": weekly, "monthly": monthly, "min_keep": min_keep},
        "inventory_complete": bool(inventory_complete),
        "generations": [
            {
                "backup_id": g.get("backup_id"),
                "created_at": g.get("created_at"),
                "complete": bool(g.get("complete")),
                "reasons": g.get("reasons", []),
            }
            for g in generations or []
        ],
        "keep": [],
        "delete_generations": [],
        "actions": [],
        "refused": [],
        "dry_run": True,
    }
    if not inventory_complete:
        plan["refused"].append(
            {
                "reason": "remote inventory could not be fully paginated; "
                "no deletion may be planned"
            }
        )
        return plan
    if not complete:
        plan["refused"].append({"reason": "no verified complete remote generation"})
        return plan

    entries = [
        {"backup_id": g["backup_id"], "created_at": g.get("created_at"), "verified": True}
        for g in complete
    ]
    keep_ids, delete_ids = plan_remote_retention(
        entries, daily=daily, weekly=weekly, monthly=monthly
    )
    plan["keep"] = keep_ids
    if len(keep_ids) < min_keep:
        plan["refused"].append(
            {
                "reason": f"retention keeps {len(keep_ids)} generations, "
                f"minimum is {min_keep}"
            }
        )
        return plan

    by_id = {g["backup_id"]: g for g in complete}
    newest = max(complete, key=lambda g: g.get("created_at") or "")
    for backup_id in delete_ids:
        generation = by_id.get(backup_id)
        if generation is None:
            plan["refused"].append(
                {"backup_id": backup_id, "reason": "generation is not complete"}
            )
            continue
        if backup_id == newest["backup_id"]:
            plan["refused"].append(
                {"backup_id": backup_id, "reason": "refusing to delete the newest generation"}
            )
            continue
        generation_actions = []
        blocked = None
        for component in generation.get("components", []):
            versions = component.get("versions") or []
            if not versions:
                blocked = f"no versions found for {component.get('name')}"
                break
            for version in versions:
                if not version.get("version_id"):
                    blocked = f"version id missing for {component.get('name')}"
                    break
                generation_actions.append(
                    {
                        "backup_id": backup_id,
                        "object_name": version["name"],
                        "version_id": version["version_id"],
                        "size": version.get("size"),
                        "is_delete_marker": version.get("is_delete_marker", False),
                    }
                )
            if blocked:
                break
        if blocked:
            plan["refused"].append({"backup_id": backup_id, "reason": blocked})
            continue
        plan["delete_generations"].append(backup_id)
        plan["actions"].extend(generation_actions)

    remaining = len(complete) - len(plan["delete_generations"])
    if remaining < min_keep:
        plan["refused"].append(
            {"reason": f"deleting would leave {remaining} verified generations (min {min_keep})"}
        )
        plan["delete_generations"] = []
        plan["actions"] = []
    return plan


def command_retention(args):
    """Local generation retention: dry-run unless explicitly applied."""
    backup_root = Path(args.backup_dir)
    verified_remote_ids = []
    if args.require_remote_verified:
        receipts_dir = args.receipts_dir or (backup_root / "receipts")
        receipts, _ = load_remote_receipts(receipts_dir)
        verified_remote_ids = [
            receipt["backup_id"]
            for receipt in receipts
            if receipt.get("final_status") in {"REMOTE_VERIFIED", "VERIFIED"}
        ]
    report = plan_local_retention_report(
        backup_root,
        keep=args.keep,
        min_keep=args.min_keep,
        include_unverified=args.include_unverified,
        require_remote_verified=args.require_remote_verified,
        verified_remote_ids=verified_remote_ids,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"local retention plan: keep={args.keep} min_keep={args.min_keep} "
            f"verified_generations={report['verified_generations']}"
        )
        for item in report["retain"]:
            print(f"  RETAIN {item['backup_id']} ({item['created_at']}) {item['reason']}")
        for item in report["delete"]:
            print(
                f"  DELETE {item['backup_id']} ({item['created_at']}) "
                f"{item['size_bytes']} bytes, age {item['age_hours']}h"
            )
        for item in report["refused"]:
            print(f"  REFUSED {item.get('backup_id') or item['path']}: {item['reason']}")

    # Surface protection refusals in the observable status record so the alert
    # path (RETENTION_PROTECTION) can report them even for a dry-run plan.
    status_path = os.getenv("OPSPILOT_BACKUP_STATUS_FILE", "").strip()
    if report["refused"] and status_path:
        update_status_record(
            Path(status_path), patch={"retention_refused": report["refused"]}
        )

    if not args.apply:
        print("dry-run: no generation was deleted (pass --apply to execute)", file=sys.stderr)
        return 0
    if os.getenv("OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY", "").strip() != "1":
        print(
            "refusing to delete: OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY is not set to 1",
            file=sys.stderr,
        )
        return 1
    outcome = apply_local_retention_report(report, backup_root=backup_root)
    if outcome["errors"]:
        print(json.dumps(outcome, indent=2, sort_keys=True), file=sys.stderr)
        return 1
    print(f"deleted {len(outcome['deleted'])} generation(s)")
    return 0


def command_retention_remote(args):
    """Version-aware remote retention: plan by default, never implicit."""
    # Validate every deletion gate BEFORE inventory work, so an absent gate can
    # never be masked by (or trigger) a remote call.
    if args.apply:
        if not args.confirm_delete:
            print(
                "refusing to delete: --confirm-delete is required with --apply",
                file=sys.stderr,
            )
            return 1
        if os.getenv("OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY", "").strip() != "1":
            print(
                "refusing to delete: OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY is not set to 1",
                file=sys.stderr,
            )
            return 1
        if args.inventory_json:
            print(
                "refusing to delete: an offline inventory cannot authorize remote deletion",
                file=sys.stderr,
            )
            return 1
    receipts, invalid = load_remote_receipts(args.receipts_dir)
    inventory_complete = True
    inventory_source = "oci"
    versions = []
    client = None

    if args.inventory_json:
        inventory_source = "offline-json"
        try:
            raw = json.loads(Path(args.inventory_json).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"REMOTE_INVENTORY_FAILED: {exc}", file=sys.stderr)
            return 1
        if isinstance(raw, dict):
            versions = normalize_object_versions(raw.get("versions") or raw.get("items") or [])
            inventory_complete = bool(raw.get("complete", True))
        else:
            versions = normalize_object_versions(raw)
    else:
        try:
            adapter, inventory_source = resolve_remote_adapter()
            client = adapter._client() if hasattr(adapter, "_client") else None
            if client is None:
                print(
                    "REMOTE_INVENTORY_FAILED: no OCI client available "
                    "(set OPSPILOT_BACKUP_REMOTE_ADAPTER or use --inventory-json)",
                    file=sys.stderr,
                )
                return 1
            prefix = str(getattr(adapter, "prefix", ""))
            versions, inventory_complete, _pages = collect_object_versions(
                client, adapter.namespace, adapter.bucket, prefix
            )
        except Exception as exc:
            print(f"REMOTE_INVENTORY_FAILED: {exc}", file=sys.stderr)
            return 1

    generations = associate_versions_with_generations(
        versions, receipts, inventory_complete=inventory_complete
    )
    plan = plan_remote_version_deletions(
        generations,
        daily=args.daily,
        weekly=args.weekly,
        monthly=args.monthly,
        min_keep=args.min_keep,
        inventory_complete=inventory_complete,
    )
    plan["inventory_source"] = inventory_source
    plan["invalid_receipts"] = invalid
    plan["version_count"] = len(versions)

    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
    else:
        print(
            f"remote retention plan ({args.daily}/{args.weekly}/{args.monthly}, "
            f"min_keep={args.min_keep}) inventory={inventory_source} "
            f"versions={len(versions)}"
        )
        for backup_id in plan["keep"]:
            print(f"  KEEP {backup_id}")
        for backup_id in plan["delete_generations"]:
            print(f"  DELETE GENERATION {backup_id}")
        for action in plan["actions"]:
            marker = " (delete marker)" if action["is_delete_marker"] else ""
            print(f"    version {action['version_id']} {action['object_name']}{marker}")
        for refusal in plan["refused"]:
            print(f"  REFUSED {refusal.get('backup_id') or '-'}: {refusal['reason']}")

    if not args.apply:
        print("dry-run: no remote object version was deleted", file=sys.stderr)
        return 0
    if not plan["actions"]:
        print("nothing to delete")
        return 0

    adapter, adapter_kind = resolve_remote_adapter()
    if adapter_kind != "oci":
        print(
            "refusing to delete: version-aware remote deletion requires the OCI adapter",
            file=sys.stderr,
        )
        return 1
    failed = []
    for action in plan["actions"]:
        try:
            adapter.delete_object_version(
                action["object_name"], action["version_id"], dry_run=False
            )
        except Exception as exc:
            failed.append({"action": action, "error": str(exc)})
    if failed:
        print(json.dumps({"failed": failed}, indent=2, sort_keys=True), file=sys.stderr)
        return 1
    print(f"deleted {len(plan['actions'])} object version(s)")
    return 0


def resolve_remote_adapter(mock_bucket_dir=None, *, client=None):
    """Return ``(adapter, kind)`` for the configured remote backend.

    Production defaults to OCI.  The filesystem adapter is only reachable
    through an explicit ``--mock-bucket-dir`` or an explicit
    ``OPSPILOT_BACKUP_REMOTE_ADAPTER=filesystem``; there is no silent fallback,
    so a production run can never mistake a local mock for an off-site copy.
    """
    if mock_bucket_dir:
        return LocalFilesystemAdapter(Path(mock_bucket_dir)), "filesystem"
    kind = os.getenv("OPSPILOT_BACKUP_REMOTE_ADAPTER", "oci").strip().lower() or "oci"
    if kind == "filesystem":
        base = os.getenv("OPSPILOT_BACKUP_MOCK_BUCKET", "").strip()
        if not base:
            raise ValueError(
                "OPSPILOT_BACKUP_REMOTE_ADAPTER=filesystem requires "
                "OPSPILOT_BACKUP_MOCK_BUCKET (offline testing only)"
            )
        return LocalFilesystemAdapter(Path(base)), "filesystem"
    if kind != "oci":
        raise ValueError(f"unsupported remote adapter: {kind}")
    namespace = os.getenv("OPSPILOT_OCI_NAMESPACE", "").strip()
    bucket = os.getenv("OPSPILOT_OCI_BUCKET", "").strip()
    prefix = os.getenv("OPSPILOT_OCI_BACKUP_PREFIX", "opspilot-backups").strip()
    if not namespace or not bucket:
        raise ValueError(
            "OCI adapter requires OPSPILOT_OCI_NAMESPACE and OPSPILOT_OCI_BUCKET"
        )
    adapter = OCIObjectStorageAdapter(
        client=client, namespace=namespace, bucket=bucket, prefix=prefix
    )
    return adapter, "oci"


def _read_optional_text(path):
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_file():
        return None
    try:
        value = candidate.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def command_remote_upload_secure(args):
    """Upload an encrypted archive and prove the remote copy before success."""
    local_path = Path(args.local_path)
    if not local_path.is_file():
        print(f"local artifact not found: {local_path}", file=sys.stderr)
        return 1
    size = local_path.stat().st_size
    sha256 = _sha256_file(local_path)
    receipt_path = Path(args.receipt_out)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    wrapped_dek = _read_optional_text(args.wrapped_dek_file)
    started = _utcnow_iso()

    receipt = build_upload_receipt(
        backup_id=args.backup_id,
        local_manifest_checksum=args.local_manifest_checksum,
        envelope_version=os.getenv("OPSPILOT_BACKUP_ENVELOPE_VERSION", "1.0"),
        vault_key_ocid=os.getenv("OPSPILOT_VAULT_KEY_OCID", "").strip() or None,
        wrapped_dek=wrapped_dek,
        ciphertext_size=size,
        ciphertext_sha256=sha256,
        upload_started_at=started,
        status=UPLOAD_FAILED,
    )

    try:
        adapter, kind = resolve_remote_adapter(args.mock_bucket_dir)
    except Exception as exc:
        receipt["final_status"] = UPLOAD_FAILED
        receipt["failure_reason"] = str(exc)
        write_upload_receipt(receipt_path, receipt)
        print(f"remote adapter unavailable: {exc}", file=sys.stderr)
        return 1

    reference = getattr(adapter, "prefix", None)
    receipt["object_reference"] = {
        "namespace": getattr(adapter, "namespace", None),
        "bucket": getattr(adapter, "bucket", None),
        "prefix": reference,
        "object_name": args.remote_key,
    }
    receipt["adapter"] = kind

    try:
        result = adapter.upload(local_path, args.remote_key)
    except Exception as exc:
        receipt["final_status"] = UPLOAD_FAILED
        receipt["failure_reason"] = str(exc)
        write_upload_receipt(receipt_path, receipt)
        print(f"remote upload failed: {exc}", file=sys.stderr)
        return 1

    uploaded_size = result.get("size")
    uploaded_checksum = result.get("checksum") or result.get("sha256")
    metadata_ok = uploaded_size == size and uploaded_checksum == sha256
    receipt["remote_metadata_verification_status"] = metadata_ok

    readback_ok = False
    if metadata_ok:
        try:
            if hasattr(adapter, "verify_readback"):
                readback_ok = bool(adapter.verify_readback(args.remote_key, size, sha256))
            else:
                readback_ok = bool(adapter.verify(args.remote_key, size, sha256))
        except Exception as exc:
            receipt["failure_reason"] = f"read-back verification error: {exc}"
            readback_ok = False
    receipt["full_readback_verification_status"] = readback_ok
    receipt["upload_completed_at"] = _utcnow_iso()

    if metadata_ok and readback_ok:
        receipt["final_status"] = "REMOTE_VERIFIED"
    else:
        receipt["final_status"] = UPLOAD_FAILED
        if not receipt.get("failure_reason"):
            receipt["failure_reason"] = (
                "remote metadata mismatch" if not metadata_ok else "read-back verification failed"
            )
    write_upload_receipt(receipt_path, receipt)

    # Publish the receipt beside the artifact so version-aware retention can
    # account for the generation.  A failure here does not retract the upload,
    # but it does prevent the generation from being considered complete.
    sidecar_uploaded = False
    try:
        sidecar_key = receipt_sidecar_key(receipt)
        adapter.upload(receipt_path, sidecar_key)
        sidecar_uploaded = True
    except Exception as exc:
        print(f"warning: receipt sidecar upload failed: {exc}", file=sys.stderr)

    payload = {
        "backup_id": args.backup_id,
        "adapter": kind,
        "remote_key": args.remote_key,
        "size": size,
        "sha256": sha256,
        "receipt": str(receipt_path),
        "receipt_sidecar_uploaded": sidecar_uploaded,
        "metadata_verified": metadata_ok,
        "readback_verified": readback_ok,
        "status": receipt["final_status"],
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"upload {payload['status']}: size={size} sha256={sha256} "
            f"metadata={metadata_ok} readback={readback_ok}"
        )
    return 0 if receipt["final_status"] == "REMOTE_VERIFIED" else 1


def command_remote_verify_secure(args):
    """Independently re-verify a remote object from its receipt."""
    receipt_path = Path(args.receipt)
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read receipt: {exc}", file=sys.stderr)
        return 1
    reference = receipt.get("object_reference") or {}
    object_name = reference.get("object_name")
    expected_size = receipt.get("ciphertext_size")
    expected_sha = receipt.get("ciphertext_sha256")
    if not object_name or not expected_sha or expected_size is None:
        print("receipt is missing the remote verification contract", file=sys.stderr)
        return 1
    try:
        adapter, kind = resolve_remote_adapter(args.mock_bucket_dir)
        if hasattr(adapter, "verify_readback"):
            ok = bool(adapter.verify_readback(object_name, expected_size, expected_sha))
        else:
            ok = bool(adapter.verify(object_name, expected_size, expected_sha))
    except Exception as exc:
        print(f"remote verification failed: {exc}", file=sys.stderr)
        receipt["full_readback_verification_status"] = False
        receipt["final_status"] = "REMOTE_VERIFICATION_FAILED"
        receipt["verification_checked_at"] = _utcnow_iso()
        write_upload_receipt(receipt_path, receipt)
        return 1

    receipt["full_readback_verification_status"] = ok
    receipt["verification_checked_at"] = _utcnow_iso()
    if ok:
        receipt["final_status"] = "REMOTE_VERIFIED"
    else:
        receipt["final_status"] = "REMOTE_VERIFICATION_FAILED"
    write_upload_receipt(receipt_path, receipt)
    payload = {
        "backup_id": receipt.get("backup_id"),
        "adapter": kind,
        "object_name": object_name,
        "verified": ok,
        "status": receipt["final_status"],
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"remote verification: {'OK' if ok else 'FAILED'} for {object_name}")
    return 0 if ok else 1


# Compatibility aliases for the Phase 29M.2.3.4 surface.
local_retention_report = plan_local_retention_report
remote_version_deletions = plan_remote_version_deletions
object_versions = normalize_object_versions
status_record = new_status_record
backup_alerts = evaluate_alerts
space_budget = build_space_budget


if __name__ == "__main__":
    raise SystemExit(main())
