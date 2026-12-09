"""End-to-end (offline) backup pipeline integration tests.

These exercise the wiring *between* components rather than re-asserting unit
behaviour: SQLite capture -> verified manifest -> encrypted archive ->
envelope/KMS -> mocked Object Storage -> receipt -> version-aware retention.
No real PostgreSQL, OCI endpoint or KMS is contacted.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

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


def _executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    app = tmp_path / "app.sqlite"
    checkpoint = tmp_path / "checkpoints.sqlite"
    checkpoint_root = tmp_path / "checkpoints"
    chroma = tmp_path / "chroma"
    _make_sqlite(app, "CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT);"
                      "INSERT INTO users(name) VALUES ('alice'), ('bob');")
    _make_sqlite(checkpoint, "CREATE TABLE cp(id INTEGER PRIMARY KEY, state TEXT);"
                             "INSERT INTO cp(state) VALUES ('active');")
    checkpoint_root.mkdir()
    chroma.mkdir()
    (chroma / "chroma.sqlite3").write_bytes(b"synthetic-vector-store")
    monkeypatch.setenv("OPSPILOT_APP_DB", str(app))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(checkpoint_root))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(chroma))
    monkeypatch.delenv("OPSPILOT_BACKUP_MODE", raising=False)
    monkeypatch.delenv("OPSPILOT_PRODUCTION", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_DUMP", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_HOST", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_PORT", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_USER", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_PASSWORD", raising=False)
    monkeypatch.delenv("OPSPILOT_KEYCLOAK_PG_DATABASE", raising=False)
    monkeypatch.delenv("OPSPILOT_PG_DUMP_BIN", raising=False)
    monkeypatch.delenv("OPSPILOT_PG_RESTORE_BIN", raising=False)
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", raising=False)
    return {"app": app, "checkpoint": checkpoint, "chroma": chroma, "tmp": tmp_path}


class _FakeStorage:
    """Object Storage + version listing double for the pipeline."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.versions: list[dict] = []
        self.put_attempts = 0

    # Upload path ---------------------------------------------------------
    def head_object(self, namespace, bucket, key):
        if key not in self.objects:
            raise RuntimeError("NotFound")
        payload = self.objects[key]
        return SimpleNamespace(
            headers={
                "Content-Length": str(len(payload)),
                "opc-meta-sha256": hashlib.sha256(payload).hexdigest(),
            },
            data=None,
        )

    def put_object(self, namespace, bucket, key, body, content_length=None, opc_meta=None):
        self.put_attempts += 1
        payload = body.read()
        self.objects[key] = payload
        return SimpleNamespace(status=200, request_id="req-put")

    def get_object(self, namespace, bucket, key):
        return SimpleNamespace(data=io.BytesIO(self.objects[key]))

    def list_object_versions(self, namespace, bucket, prefix="backups/", limit=1000, page=None):
        items = [item for item in self.versions if item["name"].startswith(prefix)]
        return SimpleNamespace(data=SimpleNamespace(items=items), headers={})


def _install_production_postgres(monkeypatch, tmp_path, *, list_ok: bool = True):
    chroma = tmp_path / "chroma"
    chroma.mkdir(exist_ok=True)
    (chroma / "chroma.sqlite3").write_bytes(b"synthetic-vector-store")
    dump = _executable(
        tmp_path / "pg_dump",
        """
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -f) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
printf 'PGDMP-synthetic-dump' > "$out"
""",
    )
    restore = _executable(
        tmp_path / "pg_restore",
        'case "$1" in --list) %s;; esac\nexit 0\n'
        % ("echo 'TOC Entries: 3'; exit 0" if list_ok else "exit 1"),
    )
    monkeypatch.setenv("OPSPILOT_BACKUP_MODE", "production")
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(chroma))
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_HOST", "postgres")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_USER", "keycloak")
    monkeypatch.setenv("OPSPILOT_KEYCLOAK_PG_DATABASE", "keycloak")
    monkeypatch.setenv("OPSPILOT_PG_DUMP_BIN", str(dump))
    monkeypatch.setenv("OPSPILOT_PG_RESTORE_BIN", str(restore))
    return {"dump": dump, "restore": restore}


def _receipt(backup_id: str, *, object_name: str, payload: bytes, completed_at: str,
             wrapped_dek: str = "d3JhcHBlZC1kZWs=", status: str = "REMOTE_VERIFIED") -> dict:
    return backup_restore.build_upload_receipt(
        backup_id=backup_id,
        local_manifest_checksum="manifest-sha",
        envelope_version=backup_restore.ENVELOPE_FORMAT_VERSION,
        vault_key_ocid="ocid1.key.oc1..test",
        key_version="v1",
        wrapped_dek=wrapped_dek,
        namespace="test-namespace",
        bucket="test-bucket",
        prefix="backups",
        object_name=object_name,
        ciphertext_size=len(payload),
        ciphertext_sha256=hashlib.sha256(payload).hexdigest(),
        upload_started_at=completed_at,
        upload_completed_at=completed_at,
        multipart_complete=False,
        remote_metadata_verified=True,
        readback_verified=True,
        status=status,
    )


def test_backup_archive_round_trip_preserves_a_verified_generation(pipeline_env, tmp_path):
    generation = tmp_path / "generations" / "gen-1"
    assert backup_restore.main(["backup", "--output-dir", str(generation)]) == 0

    key = os.urandom(32)
    archive = tmp_path / "gen-1.tar.gz.enc"
    backup_restore.create_encrypted_archive(generation, archive, key)

    # The local generation is gone; recovery must work from the archive alone.
    import shutil

    shutil.rmtree(generation)
    restored_root = tmp_path / "recovered"
    backup_restore.extract_encrypted_archive(archive, restored_root, key)

    restored = restored_root / generation.name
    assert (restored / "app.sqlite").is_file()
    assert backup_restore._verify_backup(restored) is True


def test_production_backup_with_keycloak_dump_verifies(pipeline_env, tmp_path, monkeypatch):
    _install_production_postgres(monkeypatch, tmp_path)
    generation = tmp_path / "gen-prod"

    assert backup_restore.main(["backup", "--output-dir", str(generation)]) == 0
    manifest = json.loads((generation / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["keycloak"]["status"] == "ok"
    assert (generation / manifest["keycloak"]["relative_path"]).stat().st_size > 0
    assert backup_restore.main(["verify", "--backup-dir", str(generation)]) == 0


def test_failing_pg_restore_list_invalidates_the_generation(pipeline_env, tmp_path, monkeypatch):
    _install_production_postgres(monkeypatch, tmp_path, list_ok=False)
    generation = tmp_path / "gen-broken"

    assert backup_restore.main(["backup", "--output-dir", str(generation)]) == 1
    assert not (generation / "manifest.json").exists()
    assert backup_restore._verify_backup(generation) is False


def test_encrypted_archive_verification_fails_closed_on_wrong_key(pipeline_env, tmp_path):
    generation = tmp_path / "gen-enc"
    key_file = tmp_path / "backup.key"
    key = os.urandom(32)
    key_file.write_bytes(base64.b64encode(key))
    os.chmod(key_file, 0o600)
    archive = tmp_path / "gen-enc.tar.gz.enc"

    assert (
        backup_restore.main(
            [
                "backup",
                "--output-dir",
                str(generation),
                "--encrypt",
                "--encryption-key-file",
                str(key_file),
                "--encrypted-output",
                str(archive),
            ]
        )
        == 0
    )
    assert archive.is_file()

    wrong_key = base64.b64encode(os.urandom(32)).decode()
    os.environ["OPSPILOT_BACKUP_ENCRYPTION_KEY"] = wrong_key
    try:
        assert (
            backup_restore.main(
                [
                    "verify",
                    "--backup-dir",
                    str(generation),
                    "--encrypted-archive",
                    str(archive),
                ]
            )
            == 1
        )
    finally:
        del os.environ["OPSPILOT_BACKUP_ENCRYPTION_KEY"]


def test_envelope_upload_receipt_and_version_retention_chain(pipeline_env, tmp_path, monkeypatch):
    """Wire KMS -> envelope -> mocked OCI -> receipts -> exact-version plan."""
    storage = _FakeStorage()

    class _FakeModels:
        @staticmethod
        def KeyShape(**kwargs):
            return SimpleNamespace(**kwargs)

        @staticmethod
        def GenerateKeyDetails(**kwargs):
            return SimpleNamespace(**kwargs)

    fake_oci = SimpleNamespace(key_management=SimpleNamespace(models=_FakeModels))
    monkeypatch.setattr(backup_restore, "_lazy_oci", lambda: fake_oci)

    dek = os.urandom(32)

    class _FakeKms:
        def generate_data_encryption_key(self, details):
            return SimpleNamespace(
                data=SimpleNamespace(
                    plaintext=base64.b64encode(dek).decode(),
                    ciphertext="d3JhcHBlZC1kZWs=",
                    plaintext_checksum=None,
                )
            )

    plaintext_dek, wrapped_dek, _meta = backup_restore.generate_vault_dek(
        _FakeKms(), "ocid1.key.oc1..test"
    )
    assert plaintext_dek == dek

    adapter = backup_restore.OCIObjectStorageAdapter(
        client=storage, namespace="test-namespace", bucket="test-bucket", prefix="backups"
    )

    receipts_dir = tmp_path / "receipts"
    receipts_dir.mkdir()
    payloads = {}
    for index, (backup_id, completed_at) in enumerate(
        (
            ("gen-1", "2026-12-01T02:10:00+00:00"),
            ("gen-2", "2026-12-02T02:10:00+00:00"),
        )
    ):
        source = tmp_path / f"{backup_id}.tar.gz"
        source.write_bytes(os.urandom(2048 + index))
        envelope = tmp_path / f"{backup_id}.tar.gz.enc"
        receipt_data = backup_restore.encrypt_backup_envelope(
            source,
            envelope,
            dek,
            backup_id=backup_id,
            vault_key_ocid="ocid1.key.oc1..test",
            wrapped_dek=wrapped_dek,
            chunk_size=512,
        )
        object_name = f"backups/{backup_id}.tar.gz.enc"
        upload = adapter.upload(envelope, object_name)
        assert adapter.verify_readback(
            object_name, upload["size"], upload["checksum"]
        ) is True

        receipt = _receipt(
            backup_id,
            object_name=object_name,
            payload=envelope.read_bytes(),
            completed_at=completed_at,
            wrapped_dek=wrapped_dek,
        )
        receipt["ciphertext_sha256"] = receipt_data["ciphertext_sha256"]
        backup_restore.write_upload_receipt(
            receipts_dir / f"{backup_id}.receipt.json", receipt
        )
        payloads[backup_id] = envelope.read_bytes()

        size = len(payloads[backup_id])
        storage.versions.extend(
            [
                {
                    "name": object_name,
                    "version_id": f"{backup_id}-ct-v1",
                    "size": size,
                    "time_created": completed_at,
                    "is_latest": True,
                    "is_delete_marker": False,
                },
                {
                    "name": f"backups/{backup_id}.receipt.json",
                    "version_id": f"{backup_id}-rc-v1",
                    "size": 128,
                    "time_created": completed_at,
                    "is_latest": True,
                    "is_delete_marker": False,
                },
            ]
        )

    # A receipt is only an upload record: the wrapped DEK must survive.
    written = json.loads((receipts_dir / "gen-1.receipt.json").read_text(encoding="utf-8"))
    assert written["wrapped_dek"] == wrapped_dek

    versions, complete, pages = backup_restore.collect_object_versions(
        storage, "test-namespace", "test-bucket", "backups/"
    )
    assert complete is True and pages == 1

    receipts, invalid = backup_restore.load_remote_receipts(receipts_dir)
    assert invalid == [] and len(receipts) == 2

    generations = backup_restore.associate_versions_with_generations(versions, receipts)
    assert all(gen["complete"] for gen in generations), [
        gen["reasons"] for gen in generations
    ]

    plan = backup_restore.plan_remote_version_deletions(
        generations, daily=1, weekly=1, monthly=1
    )
    assert plan["dry_run"] is True
    assert plan["keep"] == ["gen-2"]
    assert plan["delete_generations"] == ["gen-1"]

    deleted_versions = {
        (action["object_name"], action["version_id"]) for action in plan["actions"]
    }
    assert deleted_versions == {
        ("backups/gen-1.tar.gz.enc", "gen-1-ct-v1"),
        ("backups/gen-1.receipt.json", "gen-1-rc-v1"),
    }
    assert all(
        action["object_name"] != "backups/gen-2.tar.gz.enc"
        for action in plan["actions"]
    )


def test_unverified_upload_receipt_is_never_retention_eligible(pipeline_env, tmp_path):
    versions = [
        {
            "name": "backups/gen-old.tar.gz.enc",
            "version_id": "old-ct",
            "size": 8,
            "time_created": "2026-11-01T02:00:00+00:00",
            "is_latest": True,
            "is_delete_marker": False,
        },
        {
            "name": "backups/gen-old.receipt.json",
            "version_id": "old-rc",
            "size": 8,
            "time_created": "2026-11-01T02:00:00+00:00",
            "is_latest": True,
            "is_delete_marker": False,
        },
    ]
    receipt = _receipt(
        "gen-old",
        object_name="backups/gen-old.tar.gz.enc",
        payload=b"12345678",
        completed_at="2026-11-01T02:00:00+00:00",
        status="UPLOAD_COMPLETE",
    )
    generations = backup_restore.associate_versions_with_generations(versions, [receipt])
    assert generations[0]["complete"] is False
    assert "not verified" in " ".join(generations[0]["reasons"])

    plan = backup_restore.plan_remote_version_deletions(generations)
    assert plan["delete_generations"] == []
    assert plan["actions"] == []
