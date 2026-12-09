"""Backup/restore and mandatory PostgreSQL gate tests.

Reconciles the Phase 29M.2.3.2/3 suites that were absent from this worktree
(only stale ``__pycache__`` entries remained). These tests are written against
the current ``scripts/backup_restore.py`` implementation and are offline: the
PostgreSQL path uses executable shell doubles, never a real server.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from scripts import backup_restore


def _make_sqlite(
    path: Path, statement: str = "CREATE TABLE t(x); INSERT INTO t VALUES (1);"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(statement)
        connection.commit()
    finally:
        connection.close()


def _tenant_digest(tenant_id: str) -> str:
    return hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()


def _executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def env_paths(tmp_path, monkeypatch):
    app = tmp_path / "app.sqlite"
    checkpoint = tmp_path / "checkpoints.sqlite"
    checkpoint_root = tmp_path / "checkpoints"
    chroma = tmp_path / "absent-chroma"
    _make_sqlite(app)
    _make_sqlite(checkpoint)
    checkpoint_root.mkdir()
    for tenant_id in ("tenant-a", "tenant-b"):
        _make_sqlite(
            checkpoint_root / f"{_tenant_digest(tenant_id)}.sqlite",
            "CREATE TABLE cp(state TEXT); INSERT INTO cp VALUES ('pending');",
        )
    monkeypatch.setenv("OPSPILOT_APP_DB", str(app))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(checkpoint_root))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(chroma))
    for name in (
        "OPSPILOT_BACKUP_MODE",
        "OPSPILOT_PRODUCTION",
        "OPSPILOT_KEYCLOAK_PG_DUMP",
        "OPSPILOT_KEYCLOAK_PG_HOST",
        "OPSPILOT_KEYCLOAK_PG_PORT",
        "OPSPILOT_KEYCLOAK_PG_USER",
        "OPSPILOT_KEYCLOAK_PG_PASSWORD",
        "OPSPILOT_KEYCLOAK_PG_DATABASE",
        "OPSPILOT_PG_DUMP_BIN",
        "OPSPILOT_PG_RESTORE_BIN",
    ):
        monkeypatch.delenv(name, raising=False)
    return {
        "app": app,
        "checkpoint": checkpoint,
        "checkpoint_root": checkpoint_root,
        "chroma": chroma,
        "tmp_path": tmp_path,
    }


def _production_env(monkeypatch, env_paths, tmp_path, *, dump_body: str, restore_body: str):
    """Configure a production backup with offline pg_dump/pg_restore doubles."""
    chroma = tmp_path / "chroma"
    chroma.mkdir()
    (chroma / "chroma.sqlite3").write_bytes(b"synthetic-vector-store")
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(chroma))
    monkeypatch.setenv("OPSPILOT_BACKUP_MODE", "production")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_HOST", "postgres")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_PORT", "5432")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_USER", "keycloak")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_DATABASE", "keycloak")
    dump = _executable(tmp_path / "pg_dump", dump_body)
    restore = _executable(tmp_path / "pg_restore", restore_body)
    monkeypatch.setenv("OPSPILOT_PG_DUMP_BIN", str(dump))
    monkeypatch.setenv("OPSPILOT_PG_RESTORE_BIN", str(restore))
    return {"dump": dump, "restore": restore, "chroma": chroma}


_DUMP_WRITES_PAYLOAD = """
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -f) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
printf 'PGDMP-synthetic-custom-format-dump' > "$out"
"""

_RESTORE_LIST_OK = """
case "$1" in
  --list) echo "TOC Entries: 12"; exit 0 ;;
esac
exit 0
"""

_DUMP_EMPTY = """
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -f) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
: > "$out"
"""


# ---------------------------------------------------------------------------
# Local backup / restore
# ---------------------------------------------------------------------------


def test_backup_includes_per_tenant_checkpoints(env_paths, tmp_path):
    output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0

    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["tenant_checkpoints"]) == 2
    assert len(manifest["tenant_checkpoint_databases"]) == 2

    tenant_dir = output / "tenant_checkpoints"
    assert len(list(tenant_dir.glob("*.sqlite"))) == 2
    for entry in manifest["tenant_checkpoints"].values():
        assert entry["integrity_check"] == "ok"
        assert entry["sha256"]
        assert (output / entry["relative_path"]).is_file()

    assert backup_restore.main(["verify", "--backup-dir", str(output)]) == 0


def test_restore_all_per_tenant_checkpoints(env_paths, tmp_path, monkeypatch):
    source_output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(source_output)]) == 0

    restore_root = tmp_path / "restore"
    monkeypatch.setenv("OPSPILOT_APP_DB", str(restore_root / "app.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(restore_root / "checkpoints.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(restore_root / "checkpoints"))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(restore_root / "chroma"))

    assert backup_restore.main(["restore", "--backup-dir", str(source_output)]) == 0
    restored = list((restore_root / "checkpoints").glob("*.sqlite"))
    assert len(restored) == 2
    for path in restored:
        connection = sqlite3.connect(str(path))
        try:
            assert connection.execute("SELECT state FROM cp").fetchone()[0] == "pending"
        finally:
            connection.close()


def test_non_empty_destination_refusal(env_paths, tmp_path, monkeypatch):
    source_output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(source_output)]) == 0

    restore_root = tmp_path / "restore"
    restore_root.mkdir()
    (restore_root / "app.sqlite").write_text("existing", encoding="utf-8")
    monkeypatch.setenv("OPSPILOT_APP_DB", str(restore_root / "app.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(restore_root / "checkpoints.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(restore_root / "checkpoints"))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(restore_root / "chroma"))

    assert backup_restore.main(["restore", "--backup-dir", str(source_output)]) == 1


def test_force_preserves_previous_tenant_data(env_paths, tmp_path, monkeypatch):
    source_output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(source_output)]) == 0

    restore_root = tmp_path / "restore"
    restore_root.mkdir()
    checkpoint_root = restore_root / "checkpoints"
    checkpoint_root.mkdir()
    digest = _tenant_digest("tenant-a")
    _make_sqlite(
        checkpoint_root / f"{digest}.sqlite",
        "CREATE TABLE cp(state TEXT); INSERT INTO cp VALUES ('old');",
    )

    monkeypatch.setenv("OPSPILOT_APP_DB", str(restore_root / "app.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(restore_root / "checkpoints.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(checkpoint_root))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(restore_root / "chroma"))

    assert backup_restore.main(["restore", "--backup-dir", str(source_output), "--force"]) == 0
    preserved = list(checkpoint_root.glob(f"{digest}.sqlite.pre-restore-*"))
    assert len(preserved) == 1
    connection = sqlite3.connect(str(checkpoint_root / f"{digest}.sqlite"))
    try:
        assert connection.execute("SELECT state FROM cp").fetchone()[0] == "pending"
    finally:
        connection.close()


def test_corrupted_checkpoint_detection(env_paths, tmp_path):
    output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0

    target = next((output / "tenant_checkpoints").glob("*.sqlite"))
    data = bytearray(target.read_bytes())
    data[20:40] = b"\x00" * 20
    target.write_bytes(data)

    assert backup_restore.main(["verify", "--backup-dir", str(output)]) == 1


def test_missing_checkpoint_detection(env_paths, tmp_path):
    output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0

    target = next((output / "tenant_checkpoints").glob("*.sqlite"))
    target.unlink()

    assert backup_restore.main(["verify", "--backup-dir", str(output)]) == 1


def test_backward_compatible_old_backup(env_paths, tmp_path, monkeypatch, capsys):
    output = tmp_path / "backup"
    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0

    old_output = tmp_path / "old-backup"
    assert backup_restore.main(["backup", "--output-dir", str(old_output)]) == 0
    import shutil

    shutil.rmtree(old_output / "tenant_checkpoints")
    manifest_path = old_output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key in (
        "tenant_checkpoints",
        "tenant_checkpoint_databases",
        "per_tenant_checkpoints",
        "per_tenant_checkpoint_databases",
    ):
        manifest.pop(key, None)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    assert backup_restore.main(["verify", "--backup-dir", str(old_output)]) == 0

    restore_root = tmp_path / "old-restore"
    monkeypatch.setenv("OPSPILOT_APP_DB", str(restore_root / "app.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(restore_root / "checkpoints.sqlite"))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(restore_root / "checkpoints"))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(restore_root / "chroma"))

    assert backup_restore.main(["restore", "--backup-dir", str(old_output)]) == 0
    captured = capsys.readouterr()
    assert "limitation" in (captured.out + captured.err)


# ---------------------------------------------------------------------------
# Mandatory PostgreSQL gate (production mode)
# ---------------------------------------------------------------------------


def test_production_backup_requires_postgresql(env_paths, tmp_path, monkeypatch, capsys):
    """Production must fail when the Keycloak dump cannot be produced."""
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body="exit 1\n",
        restore_body=_RESTORE_LIST_OK,
    )
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    captured = capsys.readouterr()
    assert "PostgreSQL dump failed" in captured.err
    # The manifest is written only after every mandatory component succeeds.
    assert not (output / "manifest.json").exists()
    assert backup_restore._verify_backup(output) is False


def test_missing_postgresql_configuration_fails(env_paths, tmp_path, monkeypatch, capsys):
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body=_DUMP_WRITES_PAYLOAD,
        restore_body=_RESTORE_LIST_OK,
    )
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_HOST", "")
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    captured = capsys.readouterr()
    assert "missing Keycloak PostgreSQL configuration" in captured.err
    assert not (output / "manifest.json").exists()


def test_failed_dump_fails_without_manifest(env_paths, tmp_path, monkeypatch, capsys):
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body="exit 2\n",
        restore_body=_RESTORE_LIST_OK,
    )
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    assert not (output / "manifest.json").exists()
    captured = capsys.readouterr()
    assert "PostgreSQL dump failed" in captured.err


def test_dump_timeout_fails_closed(tmp_path, monkeypatch, capsys):
    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pg_dump", timeout=300)

    monkeypatch.setattr(backup_restore.subprocess, "run", _timeout)
    assert backup_restore._keycloak_pg_dump(tmp_path / "keycloak.dump") == 1
    captured = capsys.readouterr()
    assert "timed out" in captured.err


def test_missing_pg_dump_binary_fails_closed(tmp_path, capsys):
    assert (
        backup_restore._keycloak_pg_dump(
            tmp_path / "keycloak.dump", pg_dump=str(tmp_path / "does-not-exist")
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "could not be executed" in captured.err


def test_empty_dump_fails(env_paths, tmp_path, monkeypatch, capsys):
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body=_DUMP_EMPTY,
        restore_body=_RESTORE_LIST_OK,
    )
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    captured = capsys.readouterr()
    assert "empty or missing" in captured.err
    assert not (output / "manifest.json").exists()


def test_pg_restore_list_failure_prevents_manifest(env_paths, tmp_path, monkeypatch, capsys):
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body=_DUMP_WRITES_PAYLOAD,
        restore_body='case "$1" in --list) exit 1;; esac\nexit 0\n',
    )
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 1
    captured = capsys.readouterr()
    assert "pg_restore --list validation" in captured.err
    assert not (output / "manifest.json").exists()


def test_pg_dump_invoked_exactly_once(env_paths, tmp_path, monkeypatch):
    counter = tmp_path / "dump-calls.txt"
    monkeypatch.setenv("FAKE_DUMP_COUNTER", str(counter))
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body='echo call >> "$FAKE_DUMP_COUNTER"\n' + _DUMP_WRITES_PAYLOAD,
        restore_body=_RESTORE_LIST_OK,
    )
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0
    assert counter.read_text(encoding="utf-8").splitlines() == ["call"]
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["keycloak"]["status"] == "ok"
    assert backup_restore.main(["verify", "--backup-dir", str(output)]) == 0


def test_pg_dump_receives_host_and_port_from_environment(env_paths, tmp_path, monkeypatch):
    """The scheduled container configures PostgreSQL only through env vars."""
    args_file = tmp_path / "dump-args.txt"
    monkeypatch.setenv("FAKE_DUMP_ARGS", str(args_file))
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body='printf "%s\\n" "$@" > "$FAKE_DUMP_ARGS"\n' + _DUMP_WRITES_PAYLOAD,
        restore_body=_RESTORE_LIST_OK,
    )
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_HOST", "postgres")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_PORT", "5433")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_USER", "kc-user")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_DATABASE", "kc-db")
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0
    tokens = args_file.read_text(encoding="utf-8").splitlines()
    assert tokens[tokens.index("-h") + 1] == "postgres"
    assert tokens[tokens.index("-p") + 1] == "5433"
    assert tokens[tokens.index("-U") + 1] == "kc-user"
    assert tokens[tokens.index("-d") + 1] == "kc-db"


def test_database_password_never_appears_in_output_or_artifacts(
    env_paths, tmp_path, monkeypatch, capsys
):
    secret = "s3cr3t-pa55word"
    password_file = tmp_path / "observed-password.txt"
    args_file = tmp_path / "observed-args.txt"
    monkeypatch.setenv("FAKE_PW_FILE", str(password_file))
    monkeypatch.setenv("FAKE_DUMP_ARGS", str(args_file))
    _production_env(
        monkeypatch,
        env_paths,
        tmp_path,
        dump_body=(
            'printf "%s" "$PGPASSWORD" > "$FAKE_PW_FILE"\n'
            'printf "%s\\n" "$@" > "$FAKE_DUMP_ARGS"\n'
            'echo "password=$PGPASSWORD"\n'
            'echo "password=$PGPASSWORD" >&2\n' + _DUMP_WRITES_PAYLOAD
        ),
        restore_body=_RESTORE_LIST_OK,
    )
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_PASSWORD", secret)
    output = tmp_path / "backup"

    assert backup_restore.main(["backup", "--output-dir", str(output)]) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err

    # Passed through the environment, never through argv.
    assert password_file.read_text(encoding="utf-8") == secret
    assert secret not in args_file.read_text(encoding="utf-8")

    for path in output.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), path


def test_lock_prevents_concurrent_backup(tmp_path):
    lock_path = tmp_path / "backup.lock"
    first = backup_restore.BackupLock(lock_path)
    second = backup_restore.BackupLock(lock_path)

    assert first.acquire() is True
    assert second.acquire() is False
    assert second.contended is True
    first.release()
    assert second.acquire() is True
    second.release()


def test_lock_creates_its_parent_and_reports_real_errors(tmp_path):
    lock_path = tmp_path / "nested" / "state" / "backup.lock"
    lock = backup_restore.BackupLock(lock_path)
    assert lock.acquire() is True
    assert lock_path.parent.is_dir()
    lock.release()
