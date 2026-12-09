"""OCI Object Storage adapter tests with a fake SDK client.

Reconciles the Phase 29M.2.3.3 remote-adapter suite and adds the mandated
instance-principal, retry, multipart, collision and read-back checks. The
``oci`` package is not installed in the test environment, so any accidental
real-client path would fail loudly; every operation here uses an injected fake.
"""

from __future__ import annotations

import hashlib
import io
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import backup_restore
from scripts.backup_restore import OCIObjectStorageAdapter


class FakeObjectStorageClient:
    """Minimal Object Storage double. No network, no SDK types."""

    def __init__(self, *, fail_puts: int = 0):
        self.objects: dict[str, bytes] = {}
        self.put_attempts = 0
        self.fail_puts = fail_puts
        self.puts: list[dict] = []
        self.list_prefixes: list[str] = []
        self.deleted: list[tuple[str, str]] = []

    def _headers(self, key: str) -> dict[str, str]:
        payload = self.objects[key]
        return {
            "Content-Length": str(len(payload)),
            "opc-meta-sha256": hashlib.sha256(payload).hexdigest(),
        }

    def head_object(self, namespace, bucket, key):
        if key not in self.objects:
            raise RuntimeError("NotFound")
        return SimpleNamespace(headers=self._headers(key), data=None)

    def put_object(self, namespace, bucket, key, body, content_length=None, opc_meta=None):
        self.put_attempts += 1
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise RuntimeError("transient upload failure")
        payload = body.read()
        self.objects[key] = payload
        self.puts.append({"key": key, "content_length": content_length, "opc_meta": opc_meta})
        return SimpleNamespace(status=200, request_id="req-1")

    def get_object(self, namespace, bucket, key):
        if key not in self.objects:
            raise RuntimeError("NotFound")
        return SimpleNamespace(data=io.BytesIO(self.objects[key]))

    def list_objects(self, namespace, bucket, prefix=""):
        self.list_prefixes.append(prefix)
        names = [name for name in sorted(self.objects) if name.startswith(prefix)]
        objects = [SimpleNamespace(name=name) for name in names]
        return SimpleNamespace(data=SimpleNamespace(objects=objects))

    def delete_object(self, namespace, bucket, key, version_id=None):
        self.deleted.append((key, version_id))
        return SimpleNamespace(request_id="req-del")


@pytest.fixture
def fake_client():
    return FakeObjectStorageClient()


@pytest.fixture
def adapter(fake_client):
    return OCIObjectStorageAdapter(
        client=fake_client, namespace="test-namespace", bucket="test-bucket", prefix="backups"
    )


def _install_fake_upload_manager(monkeypatch, manager_cls):
    oci_module = types.ModuleType("oci")
    storage = types.ModuleType("oci.object_storage")
    transfer = types.ModuleType("oci.object_storage.transfer")
    upload_manager = types.ModuleType("oci.object_storage.transfer.upload_manager")
    upload_manager.UploadManager = manager_cls
    oci_module.object_storage = storage
    storage.transfer = transfer
    transfer.upload_manager = upload_manager
    for name, module in {
        "oci": oci_module,
        "oci.object_storage": storage,
        "oci.object_storage.transfer": transfer,
        "oci.object_storage.transfer.upload_manager": upload_manager,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


# ---------------------------------------------------------------------------
# Configuration and authentication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"namespace": None, "bucket": "b"},
        {"namespace": "n", "bucket": None},
        # An empty prefix is not an error: it deliberately falls back to the
        # documented default (``backups``).
        {"namespace": "n", "bucket": "b", "part_size": 0},
        {"namespace": "n", "bucket": "b", "max_retries": -1},
    ],
)
def test_invalid_configuration_is_rejected(fake_client, kwargs):
    with pytest.raises(ValueError):
        OCIObjectStorageAdapter(client=fake_client, **kwargs)


def test_instance_principal_failure_is_explicit(monkeypatch):
    class _UnavailableSigner:
        def __init__(self):
            raise RuntimeError("no instance metadata")

    fake_oci = SimpleNamespace(
        auth=SimpleNamespace(
            signers=SimpleNamespace(InstancePrincipalsSecurityTokenSigner=_UnavailableSigner)
        )
    )
    monkeypatch.setattr(backup_restore, "_lazy_oci", lambda: fake_oci)

    with pytest.raises(RuntimeError, match="instance-principal authentication is unavailable"):
        backup_restore.create_instance_principal_signer()


def test_production_requires_an_instance_principal_signer(monkeypatch):
    monkeypatch.setenv("OPSPILOT_PRODUCTION", "1")
    monkeypatch.setattr(
        backup_restore,
        "_lazy_oci",
        lambda: pytest.fail("no SDK import is allowed before the production check"),
    )
    with pytest.raises(RuntimeError, match="instance-principal signer is required in production"):
        backup_restore.create_oci_object_storage_client()


def test_production_adapter_without_client_fails_before_any_network(monkeypatch, tmp_path):
    monkeypatch.setenv("OPSPILOT_PRODUCTION", "1")
    adapter = OCIObjectStorageAdapter(namespace="n", bucket="b")
    local = tmp_path / "archive.enc"
    local.write_bytes(b"ciphertext")

    with pytest.raises(RuntimeError, match="instance-principal signer is required in production"):
        adapter.upload(local, "backups/archive.enc")


def test_client_is_built_with_the_injected_signer(monkeypatch):
    class FakeClient:
        def __init__(self, cfg, signer=None, **kwargs):
            self.cfg = cfg
            self.signer = signer

    fake_oci = SimpleNamespace(
        object_storage=SimpleNamespace(ObjectStorageClient=FakeClient)
    )
    monkeypatch.setattr(backup_restore, "_lazy_oci", lambda: fake_oci)
    signer = SimpleNamespace(region="eu-frankfurt-1")

    client = backup_restore.create_oci_object_storage_client(signer=signer)
    assert client.signer is signer
    assert client.cfg["region"] == "eu-frankfurt-1"


def test_local_oci_cli_profile_is_refused(monkeypatch):
    fake_oci = SimpleNamespace(object_storage=SimpleNamespace(ObjectStorageClient=object))
    monkeypatch.setattr(backup_restore, "_lazy_oci", lambda: fake_oci)
    with pytest.raises(RuntimeError, match="local OCI CLI profile fallback is not permitted"):
        backup_restore.create_oci_object_storage_client(
            signer=SimpleNamespace(region="r"), use_config_file=True
        )


# ---------------------------------------------------------------------------
# Upload / download / verify
# ---------------------------------------------------------------------------


def test_upload_verifies_remote_metadata(adapter, fake_client, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"hello remote")

    result = adapter.upload(local, "gen-1.tar.gz.enc")

    assert result["status"] == "REMOTE_METADATA_VERIFIED"
    assert result["size"] == local.stat().st_size
    assert result["checksum"] == hashlib.sha256(local.read_bytes()).hexdigest()
    assert fake_client.puts[0]["key"] == "backups/gen-1.tar.gz.enc"
    assert fake_client.puts[0]["opc_meta"]["sha256"] == result["checksum"]


def test_full_readback_matches_and_detects_corruption(adapter, fake_client, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"read me back")
    result = adapter.upload(local, "gen-1.tar.gz.enc")

    assert adapter.verify_readback("gen-1.tar.gz.enc", result["size"], result["checksum"]) is True

    fake_client.objects["backups/gen-1.tar.gz.enc"] = b"tampered"
    assert adapter.verify_readback("gen-1.tar.gz.enc", result["size"], result["checksum"]) is False


def test_verify_rejects_wrong_size_and_checksum(adapter, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"verify me")
    result = adapter.upload(local, "gen-1.tar.gz.enc")

    assert adapter.verify("gen-1.tar.gz.enc", 999999, result["checksum"]) is False
    assert adapter.verify("gen-1.tar.gz.enc", result["size"], "0" * 64) is False
    assert adapter.verify("gen-1.tar.gz.enc", result["size"], result["checksum"]) is True


def test_collision_with_different_content_is_refused(adapter, tmp_path):
    first = tmp_path / "first.enc"
    first.write_bytes(b"original bytes")
    adapter.upload(first, "gen-1.tar.gz.enc")

    second = tmp_path / "second.enc"
    second.write_bytes(b"different bytes!")
    with pytest.raises(RuntimeError, match="already exists with different content"):
        adapter.upload(second, "gen-1.tar.gz.enc")


def test_identical_retry_is_idempotent(adapter, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"same bytes")
    first = adapter.upload(local, "gen-1.tar.gz.enc")
    second = adapter.upload(local, "gen-1.tar.gz.enc")

    assert second["idempotent_retry"] is True
    assert second["checksum"] == first["checksum"]


def test_download_round_trips_and_missing_object_raises(adapter, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"download me")
    adapter.upload(local, "gen-1.tar.gz.enc")

    destination = tmp_path / "downloaded.enc"
    result = adapter.download("gen-1.tar.gz.enc", destination)
    assert result["size"] == local.stat().st_size
    assert result["checksum"] == hashlib.sha256(local.read_bytes()).hexdigest()
    assert destination.read_bytes() == local.read_bytes()

    with pytest.raises(RuntimeError, match="download failed"):
        adapter.download("missing.enc", tmp_path / "missing.enc")


def test_list_objects_uses_the_backup_prefix(adapter, fake_client, tmp_path):
    local = tmp_path / "archive.enc"
    local.write_bytes(b"listed")
    adapter.upload(local, "gen-1.tar.gz.enc")

    names = [item.name for item in adapter.list_objects()]
    assert names == ["backups/gen-1.tar.gz.enc"]
    assert fake_client.list_prefixes == ["backups/"]


def test_upload_retries_transient_failures(monkeypatch, tmp_path):
    client = FakeObjectStorageClient(fail_puts=2)
    adapter = OCIObjectStorageAdapter(
        client=client,
        namespace="n",
        bucket="b",
        prefix="backups",
        max_retries=3,
    )
    monkeypatch.setattr(backup_restore.time, "sleep", lambda _seconds: None)
    local = tmp_path / "archive.enc"
    local.write_bytes(b"retry me")

    result = adapter.upload(local, "gen-1.tar.gz.enc")
    assert result["status"] == "REMOTE_METADATA_VERIFIED"
    assert client.put_attempts == 3


def test_upload_failure_after_retries_is_an_error(monkeypatch, tmp_path):
    client = FakeObjectStorageClient(fail_puts=10)
    adapter = OCIObjectStorageAdapter(
        client=client,
        namespace="n",
        bucket="b",
        prefix="backups",
        max_retries=2,
    )
    monkeypatch.setattr(backup_restore.time, "sleep", lambda _seconds: None)
    local = tmp_path / "archive.enc"
    local.write_bytes(b"never uploaded")

    with pytest.raises(RuntimeError, match="upload failed"):
        adapter.upload(local, "gen-1.tar.gz.enc")
    assert client.put_attempts == 3


def test_multipart_path_uses_the_upload_manager(monkeypatch, tmp_path, fake_client):
    calls = {}

    class FakeUploadManager:
        def __init__(self, client):
            self.client = client

        def upload_file(
            self,
            namespace,
            bucket,
            key,
            path,
            part_size=None,
            parallel_processes=None,
            opc_meta=None,
        ):
            calls.update(
                {
                    "namespace": namespace,
                    "bucket": bucket,
                    "key": key,
                    "path": path,
                    "part_size": part_size,
                    "parallel_processes": parallel_processes,
                    "opc_meta": opc_meta,
                }
            )
            self.client.objects[key] = Path(path).read_bytes()

    _install_fake_upload_manager(monkeypatch, FakeUploadManager)
    adapter = OCIObjectStorageAdapter(
        client=fake_client,
        namespace="n",
        bucket="b",
        prefix="backups",
        multipart_threshold=1024,
        part_size=512,
        parallelism=2,
    )
    local = tmp_path / "large.enc"
    local.write_bytes(b"x" * 4096)

    result = adapter.upload(local, "gen-large.tar.gz.enc")

    assert result["metadata_verified"] is True
    assert calls["key"] == "backups/gen-large.tar.gz.enc"
    assert calls["part_size"] == 512
    assert calls["parallel_processes"] == 2
    assert calls["opc_meta"]["sha256"] == hashlib.sha256(local.read_bytes()).hexdigest()


def test_small_upload_does_not_import_the_oci_package(adapter, tmp_path):
    assert "oci" not in sys.modules
    local = tmp_path / "archive.enc"
    local.write_bytes(b"injected client only")
    adapter.upload(local, "gen-1.tar.gz.enc")
    assert "oci" not in sys.modules
