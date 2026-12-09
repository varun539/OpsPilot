"""Phase 29M.2.3.4 - local and version-aware remote retention.

All data is synthetic and lives under ``tmp_path``. The OCI behavior is
exercised through fake clients; no network call is made, and no deletion is
performed against a real bucket.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import timezone
from pathlib import Path

import pytest

from scripts import backup_restore as br

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_sqlite(path: Path) -> Path:
    """Write a minimal valid SQLite database (full manifest verification)."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO t DEFAULT VALUES")
        connection.commit()
    finally:
        connection.close()
    return path


def make_generation(
    root: Path,
    backup_id: str,
    created_at: str,
    *,
    complete: bool = True,
    keycloak_status: str = "ok",
    manifest_extra=None,
) -> Path:
    path = root / backup_id
    path.mkdir(parents=True, exist_ok=False)
    _write_sqlite(path / "app.sqlite")
    if complete:
        _write_sqlite(path / "checkpoints.sqlite")
    manifest = {
        "format_version": "2.0",
        "backup_id": backup_id,
        "created_at": created_at,
        "generated_at": created_at,
        "databases": {
            "app.sqlite": {"status": "ok"},
            "checkpoints.sqlite": {"status": "ok"},
        },
        "chroma": {"status": "skipped"},
        "keycloak": {"status": keycloak_status},
    }
    manifest.update(manifest_extra or {})
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path


def make_receipt(
    backup_id: str,
    *,
    verified: bool = True,
    wrapped_dek="wrapped-dek-ciphertext",
    created_at=None,
):
    stamp = br._parse_utc_timestamp(created_at or backup_id)
    completed = stamp.isoformat() if stamp else "2026-01-05T02:10:00+00:00"
    return br.build_upload_receipt(
        backup_id=backup_id,
        local_manifest_checksum="a" * 64,
        envelope_version="1.0",
        vault_key_ocid="ocid1.key.oc1..example",
        wrapped_dek=wrapped_dek,
        object_name=f"opspilot-backups/{backup_id}.tar.gz.enc",
        ciphertext_size=1024,
        ciphertext_sha256="b" * 64,
        upload_completed_at=completed,
        multipart_complete=True,
        remote_metadata_verified=verified,
        readback_verified=verified,
        status="REMOTE_VERIFIED" if verified else "UPLOAD_FAILED",
    )


def versions_for(receipt, *, size=1024, include_sidecar=True, delete_marker=False):
    """Build a current object version for every component of a receipt."""
    versions = [
        {
            "name": receipt["object_reference"]["object_name"],
            "version_id": f"v-{receipt['backup_id']}-ciphertext",
            "size": size,
            "is_delete_marker": delete_marker,
            "is_latest": True,
            "time_created": "2026-01-05T02:10:00+00:00",
        }
    ]
    if include_sidecar:
        versions.append(
            {
                "name": br.receipt_sidecar_key(receipt),
                "version_id": f"v-{receipt['backup_id']}-receipt",
                "size": 512,
                "is_delete_marker": False,
                "is_latest": True,
                "time_created": "2026-01-05T02:10:00+00:00",
            }
        )
    return versions


# ---------------------------------------------------------------------------
# Local retention
# ---------------------------------------------------------------------------


def test_local_retention_keeps_newest_three_and_reports_sizes(tmp_path):
    root = tmp_path / "generations"
    for day in range(1, 7):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    report = br.plan_local_retention_report(root, keep=3, min_keep=1)

    assert report["verified_generations"] == 6
    assert [item["backup_id"] for item in report["delete"]] == [
        "20260101T020000Z",
        "20260102T020000Z",
        "20260103T020000Z",
    ]
    retained = {item["backup_id"] for item in report["retain"]}
    assert retained == {"20260104T020000Z", "20260105T020000Z", "20260106T020000Z"}
    for item in report["delete"]:
        assert item["size_bytes"] > 0
        assert item["age_hours"] is not None
    assert report["dry_run"] is True


def test_local_retention_never_deletes_the_newest_even_with_zero_keep_window(tmp_path):
    root = tmp_path / "generations"
    make_generation(root, "20260101T020000Z", "2026-01-01T02:00:00+00:00")
    make_generation(root, "20260102T020000Z", "2026-01-02T02:00:00+00:00")
    report = br.plan_local_retention_report(root, keep=1, min_keep=1)
    assert [item["backup_id"] for item in report["delete"]] == ["20260101T020000Z"]
    assert report["retain"][0]["backup_id"] == "20260102T020000Z"


def test_local_retention_preserves_the_configured_minimum(tmp_path):
    root = tmp_path / "generations"
    for day in range(1, 4):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    report = br.plan_local_retention_report(root, keep=3, min_keep=3)
    assert report["delete"] == []
    assert len(report["retain"]) == 3


def test_min_keep_below_one_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        br.plan_local_retention_report(tmp_path, keep=3, min_keep=0)


def test_incomplete_generation_is_refused_not_deleted(tmp_path):
    root = tmp_path / "generations"
    for day in range(1, 5):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    make_generation(
        root, "20260101T030000Z", "2026-01-01T03:00:00+00:00", complete=False
    )
    report = br.plan_local_retention_report(root, keep=2, min_keep=1)
    deleted = {item["backup_id"] for item in report["delete"]}
    assert "20260101T030000Z" not in deleted
    refused = {item.get("backup_id") for item in report["refused"]}
    assert "20260101T030000Z" in refused


def test_failed_manifest_status_marks_generation_unverified(tmp_path):
    root = tmp_path / "generations"
    make_generation(root, "20260101T020000Z", "2026-01-01T02:00:00+00:00")
    make_generation(
        root,
        "20260102T020000Z",
        "2026-01-02T02:00:00+00:00",
        manifest_extra={"keycloak": {"status": "failed"}},
    )
    report = br.plan_local_retention_report(root, keep=1, min_keep=1)
    assert "20260102T020000Z" in {item.get("backup_id") for item in report["refused"]}


def test_ambiguous_generation_records_are_refused(tmp_path):
    root = tmp_path / "generations"
    first = make_generation(root, "20260102T020000Z", "2026-01-02T02:00:00+00:00")
    # A second directory claiming the same backup id.
    duplicate = root / "20260102T020000Z-copy"
    duplicate.mkdir()
    manifest = json.loads((first / "manifest.json").read_text(encoding="utf-8"))
    (duplicate / "app.sqlite").write_bytes(b"app")
    (duplicate / "checkpoints.sqlite").write_bytes(b"cp")
    (duplicate / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    make_generation(root, "20260103T020000Z", "2026-01-03T02:00:00+00:00")

    report = br.plan_local_retention_report(root, keep=1, min_keep=1)
    reasons = {item.get("reason") for item in report["refused"]}
    assert "ambiguous generation record: backup id is not unique" in reasons
    assert all(
        item["backup_id"] != "20260102T020000Z" for item in report["delete"]
    )


def test_verification_rejects_a_missing_or_tampered_keycloak_dump(tmp_path, monkeypatch):
    fake_pg_restore = tmp_path / "fake-pg_restore"
    fake_pg_restore.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_pg_restore.chmod(0o755)
    monkeypatch.setenv("OPSPILOT_PG_RESTORE_BIN", str(fake_pg_restore))

    root = tmp_path / "generations"
    generation = make_generation(root, "20260102T020000Z", "2026-01-02T02:00:00+00:00")
    dump = generation / "keycloak.dump"
    dump.write_bytes(b"custom-format-dump")
    manifest = json.loads((generation / "manifest.json").read_text(encoding="utf-8"))
    manifest["keycloak"] = {
        "status": "ok",
        "relative_path": "keycloak.dump",
        "bytes": dump.stat().st_size,
        "sha256": br._sha256_file(dump),
    }
    (generation / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert br._verify_backup(generation) is True

    dump.write_bytes(b"tampered-dump")
    assert br._verify_backup(generation) is False

    dump.unlink()
    assert br._verify_backup(generation) is False


def test_malformed_manifest_is_never_inventoried(tmp_path):
    root = tmp_path / "generations"
    good = make_generation(root, "20260102T020000Z", "2026-01-02T02:00:00+00:00")
    broken = root / "20260101T020000Z"
    broken.mkdir()
    (broken / "app.sqlite").write_bytes(b"app")
    (broken / "checkpoints.sqlite").write_bytes(b"cp")
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")

    report = br.plan_local_retention_report(root, keep=1, min_keep=1)
    inventory = {Path(item["path"]).name for item in report["inventory"]}
    assert inventory == {good.name}
    assert report["delete"] == []


def test_symlinked_generation_directory_is_ignored(tmp_path):
    root = tmp_path / "generations"
    root.mkdir()
    outside = tmp_path / "outside"
    make_generation(tmp_path, "outside-gen", "2026-01-01T02:00:00+00:00")
    outside = tmp_path / "outside-gen"
    (root / "20260101T020000Z").symlink_to(outside, target_is_directory=True)
    make_generation(root, "20260102T020000Z", "2026-01-02T02:00:00+00:00")

    report = br.plan_local_retention_report(root, keep=1, min_keep=1)
    assert [Path(item["path"]).name for item in report["inventory"]] == ["20260102T020000Z"]

    outcome = br.apply_local_retention_report(
        {"delete": [{"path": str(root / "20260101T020000Z")}]}, backup_root=root
    )
    assert outcome["deleted"] == []
    assert outcome["errors"]
    assert outside.is_dir()


def test_require_remote_verified_blocks_unverified_offsite_copies(tmp_path):
    root = tmp_path / "generations"
    for day in range(1, 6):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    report = br.plan_local_retention_report(
        root,
        keep=3,
        min_keep=1,
        require_remote_verified=True,
        verified_remote_ids={"20260102T020000Z"},
    )
    assert [item["backup_id"] for item in report["delete"]] == ["20260102T020000Z"]
    refused = {item.get("backup_id") for item in report["refused"]}
    assert refused == {"20260101T020000Z"}


def test_local_retention_cli_is_dry_run_by_default(tmp_path, capsys):
    root = tmp_path / "generations"
    for day in range(1, 5):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    assert br.main(["retention", "--backup-dir", str(root), "--keep", "2"]) == 0
    assert len(list(root.iterdir())) == 4
    assert "dry-run" in capsys.readouterr().err


def test_retention_refusals_are_persisted_for_the_alert_path(tmp_path, monkeypatch):
    root = tmp_path / "generations"
    for day in range(1, 4):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    make_generation(root, "20260101T030000Z", "2026-01-01T03:00:00+00:00", complete=False)
    status_file = tmp_path / "state" / "backup-status.json"
    monkeypatch.setenv("OPSPILOT_BACKUP_STATUS_FILE", str(status_file))
    assert br.main(["retention", "--backup-dir", str(root), "--keep", "2"]) == 0
    status = br.read_backup_status(status_file)
    assert status["retention_refused"]
    codes = {alert["code"] for alert in br.evaluate_alerts(status, freshness={"fresh": True})}
    assert br.ALERT_RETENTION_PROTECTION in codes


def test_local_retention_apply_requires_the_environment_gate(tmp_path, monkeypatch, capsys):
    root = tmp_path / "generations"
    for day in range(1, 5):
        make_generation(root, f"202601{day:02d}T020000Z", f"2026-01-{day:02d}T02:00:00+00:00")
    monkeypatch.delenv("OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY", raising=False)
    assert br.main(["retention", "--backup-dir", str(root), "--keep", "2", "--apply"]) == 1
    assert len(list(root.iterdir())) == 4
    assert "OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY" in capsys.readouterr().err

    monkeypatch.setenv("OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY", "1")
    assert br.main(["retention", "--backup-dir", str(root), "--keep", "2", "--apply"]) == 0
    assert len(list(root.iterdir())) == 2
    assert (root / "20260104T020000Z").is_dir()


# ---------------------------------------------------------------------------
# 7/4/3 grouping boundaries
# ---------------------------------------------------------------------------


def _entries(dates):
    return [
        {"backup_id": stamp, "created_at": created, "verified": True}
        for stamp, created in dates
    ]


def test_daily_policy_keeps_seven_most_recent_days():
    dates = [(f"gen-{day:02d}", f"2026-03-{day:02d}T02:00:00+00:00") for day in range(1, 11)]
    keep, delete = br.plan_remote_retention(_entries(dates), daily=7, weekly=4, monthly=3)
    # Seven daily generations (Mar 4-10) plus Mar 1 protected by the weekly
    # bucket (it is the newest generation of ISO 2026-W09).
    assert len(keep) == 8
    assert {"gen-04", "gen-05", "gen-06", "gen-07", "gen-08", "gen-09", "gen-10"} <= set(keep)
    assert "gen-01" in keep
    assert delete == ["gen-02", "gen-03"]
    assert len(set(keep)) == len(keep)


def test_weekly_grouping_across_a_year_boundary():
    dates = [
        ("w53-2020", "2020-12-28T02:00:00+00:00"),  # ISO 2020-W53
        ("w01-2021", "2021-01-04T02:00:00+00:00"),  # ISO 2021-W01
    ]
    keep, _delete = br.plan_remote_retention(_entries(dates), daily=0, weekly=2, monthly=0)
    assert sorted(keep) == ["w01-2021", "w53-2020"]


def test_leap_day_and_month_boundaries_are_distinct_buckets():
    dates = [
        ("leap", "2024-02-29T02:00:00+00:00"),
        ("jan", "2024-01-31T02:00:00+00:00"),
        ("feb", "2024-02-01T02:00:00+00:00"),
        ("mar", "2024-03-01T02:00:00+00:00"),
    ]
    keep, delete = br.plan_remote_retention(_entries(dates), daily=0, weekly=0, monthly=4)
    # Three calendar months, so the newest generation of each is kept: the leap
    # day wins February and the 1st of February is then eligible.
    assert sorted(keep) == ["jan", "leap", "mar"]
    assert delete == ["feb"]


def test_newest_verified_generation_is_always_kept():
    dates = [(f"gen-{day:02d}", f"2026-05-{day:02d}T02:00:00+00:00") for day in range(1, 4)]
    keep, delete = br.plan_remote_retention(_entries(dates), daily=0, weekly=0, monthly=0)
    assert keep == ["gen-03"]
    assert delete == ["gen-01", "gen-02"]


def test_unverified_entries_are_never_selected_for_deletion():
    entries = [
        {"backup_id": "verified", "created_at": "2026-05-01T02:00:00+00:00", "verified": True},
        {
            "backup_id": "upload-failed",
            "created_at": "2026-05-02T02:00:00+00:00",
            "verified": False,
        },
    ]
    _keep, delete = br.plan_remote_retention(entries, daily=0, weekly=0, monthly=0)
    assert delete == []


# ---------------------------------------------------------------------------
# Object-version inventory
# ---------------------------------------------------------------------------


class FakePagesClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def list_object_versions(self, namespace, bucket, **kwargs):
        self.calls.append(dict(kwargs))
        page = kwargs.get("page")
        index = 0 if page is None else int(page)
        data = type("Data", (), {"items": self.pages[index]})()
        headers = {}
        if index + 1 < len(self.pages):
            headers["opc-next-page"] = str(index + 1)
        return type("Response", (), {"data": data, "headers": headers})()


def test_object_version_pagination_follows_next_page_tokens():
    pages = [
        [{"name": "a", "version_id": "v1", "size": 1, "is_latest": False}],
        [{"name": "a", "version_id": "v2", "size": 2, "is_latest": False}],
        [{"name": "a", "version_id": "v3", "size": 3, "is_latest": True}],
    ]
    client = FakePagesClient(pages)
    versions, complete, pages_seen = br.collect_object_versions(client, "ns", "bucket", "pfx/")
    assert complete is True
    assert pages_seen == 3
    assert [item["version_id"] for item in versions] == ["v1", "v2", "v3"]
    assert [call.get("page") for call in client.calls] == [None, "1", "2"]


def test_object_version_pagination_rejects_a_repeated_token():
    class StuckClient:
        def list_object_versions(self, namespace, bucket, **kwargs):
            data = type("Data", (), {"items": []})()
            return type("Response", (), {"data": data, "headers": {"opc-next-page": "same"}})()

    with pytest.raises(RuntimeError):
        br.collect_object_versions(StuckClient(), "ns", "bucket", "pfx/")


def test_object_version_listing_failure_is_an_error_not_an_empty_inventory():
    class BrokenClient:
        def list_object_versions(self, namespace, bucket, **kwargs):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        br.collect_object_versions(BrokenClient(), "ns", "bucket", "pfx/")


def test_normalize_object_versions_keeps_delete_markers_and_drops_ids_missing():
    raw = [
        {"name": "obj", "version_id": "v1", "size": 10, "is_delete_marker": True},
        {"name": "obj", "size": 10},
        {"name": "obj", "version_id": "v2", "size": None, "is_latest": True},
    ]
    normalized = br.normalize_object_versions(raw)
    assert len(normalized) == 2
    assert normalized[0]["is_delete_marker"] is True
    assert normalized[1]["version_id"] == "v2"


# ---------------------------------------------------------------------------
# Generation association and version-aware deletion planning
# ---------------------------------------------------------------------------


def test_complete_generation_requires_all_components_and_a_wrapped_dek():
    receipt = make_receipt("gen-1")
    versions = versions_for(receipt)
    generations = br.associate_versions_with_generations(versions, [receipt])
    assert generations[0]["complete"] is True

    missing_sidecar = br.associate_versions_with_generations(
        versions_for(receipt, include_sidecar=False), [receipt]
    )
    assert missing_sidecar[0]["complete"] is False
    assert any("missing component" in reason for reason in missing_sidecar[0]["reasons"])

    no_dek = make_receipt("gen-2", wrapped_dek=None)
    reasons = br.associate_versions_with_generations(versions_for(no_dek), [no_dek])[0]["reasons"]
    assert any("wrapped DEK" in reason for reason in reasons)


def test_unverified_receipt_makes_a_generation_incomplete():
    receipt = make_receipt("gen-1", verified=False)
    generation = br.associate_versions_with_generations(versions_for(receipt), [receipt])[0]
    assert generation["complete"] is False
    assert any("not verified" in reason for reason in generation["reasons"])


def test_remote_retention_plans_exact_version_ids_and_delete_markers():
    receipts = []
    versions = []
    for day in range(1, 5):
        backup_id = f"202601{day:02d}T020000Z"
        receipt = make_receipt(backup_id)
        receipts.append(receipt)
        day_versions = versions_for(receipt)
        day_versions.append(
            {
                "name": receipt["object_reference"]["object_name"],
                "version_id": f"old-{backup_id}",
                "size": 1024,
                "is_delete_marker": True,
                "is_latest": False,
            }
        )
        versions.extend(day_versions)
    generations = br.associate_versions_with_generations(versions, receipts)
    plan = br.plan_remote_version_deletions(generations, daily=2, weekly=0, monthly=0)

    assert plan["dry_run"] is True
    assert plan["delete_generations"] == ["20260101T020000Z", "20260102T020000Z"]
    action_ids = {action["version_id"] for action in plan["actions"]}
    assert "old-20260101T020000Z" in action_ids
    assert "v-20260101T020000Z-ciphertext" in action_ids
    # Three versions per removed generation (ciphertext, receipt sidecar and the
    # historical delete marker), every one addressed by its own version id.
    assert len(plan["actions"]) == 6
    assert all(action["version_id"] for action in plan["actions"])
    assert {action["backup_id"] for action in plan["actions"]} == set(plan["delete_generations"])
    # The newest generation is never part of a deletion action.
    assert "20260104T020000Z" not in {action["backup_id"] for action in plan["actions"]}


def test_remote_retention_refuses_an_incomplete_inventory():
    receipt = make_receipt("gen-1")
    generations = br.associate_versions_with_generations(
        versions_for(receipt), [receipt], inventory_complete=False
    )
    plan = br.plan_remote_version_deletions(
        generations, daily=0, weekly=0, monthly=0, inventory_complete=False
    )
    assert plan["actions"] == []
    assert plan["refused"]


def test_remote_retention_never_deletes_the_only_recoverable_generation():
    receipt = make_receipt("gen-1")
    generations = br.associate_versions_with_generations(versions_for(receipt), [receipt])
    plan = br.plan_remote_version_deletions(generations, daily=0, weekly=0, monthly=0)
    assert plan["delete_generations"] == []
    assert plan["actions"] == []


def test_remote_retention_refuses_incomplete_generations():
    receipts = [make_receipt(f"gen-{day}") for day in range(1, 4)]
    versions = []
    for receipt in receipts:
        versions.extend(
            versions_for(receipt, include_sidecar=receipt["backup_id"] != "gen-1")
        )
    generations = br.associate_versions_with_generations(versions, receipts)
    plan = br.plan_remote_version_deletions(generations, daily=1, weekly=0, monthly=0)
    # gen-1 cannot be reconciled, so it must never appear as a deletion target
    # and none of its object versions may be touched.
    assert "gen-1" not in plan["delete_generations"]
    assert "gen-1" not in {action["backup_id"] for action in plan["actions"]}
    incomplete = [item for item in plan["generations"] if item["backup_id"] == "gen-1"]
    assert incomplete and incomplete[0]["complete"] is False


def test_remote_retention_min_keep_blocks_a_destructive_plan():
    receipts = [make_receipt(f"gen-{day}") for day in range(1, 5)]
    versions = []
    for receipt in receipts:
        versions.extend(versions_for(receipt))
    generations = br.associate_versions_with_generations(versions, receipts)
    plan = br.plan_remote_version_deletions(
        generations, daily=0, weekly=0, monthly=0, min_keep=4
    )
    assert plan["actions"] == []
    assert plan["refused"]


# ---------------------------------------------------------------------------
# Exact-version deletion (mocked SDK only)
# ---------------------------------------------------------------------------


class RecordingDeleteClient:
    def __init__(self):
        self.calls = []

    def delete_object(self, namespace, bucket, name, version_id=None):
        self.calls.append(
            {"namespace": namespace, "bucket": bucket, "name": name, "version_id": version_id}
        )
        return type("Response", (), {"request_id": "req-1"})()


def test_delete_object_version_is_dry_run_by_default():
    client = RecordingDeleteClient()
    adapter = br.OCIObjectStorageAdapter(
        client=client, namespace="ns", bucket="bucket", prefix="opspilot-backups"
    )
    result = adapter.delete_object_version("gen.enc", "v-1")
    assert result["status"] == "DRY_RUN"
    assert client.calls == []


def test_delete_object_version_targets_the_exact_version_id():
    client = RecordingDeleteClient()
    adapter = br.OCIObjectStorageAdapter(
        client=client, namespace="ns", bucket="bucket", prefix="opspilot-backups"
    )
    result = adapter.delete_object_version("gen.enc", "v-7", dry_run=False)
    assert result["status"] == "DELETED"
    assert client.calls == [
        {
            "namespace": "ns",
            "bucket": "bucket",
            "name": "opspilot-backups/gen.enc",
            "version_id": "v-7",
        }
    ]


def test_delete_object_version_requires_an_explicit_version_id():
    client = RecordingDeleteClient()
    adapter = br.OCIObjectStorageAdapter(
        client=client, namespace="ns", bucket="bucket", prefix="opspilot-backups"
    )
    with pytest.raises(ValueError):
        adapter.delete_object_version("gen.enc", "", dry_run=False)
    assert client.calls == []


def test_unversioned_database_adapter_delete_is_refused():
    client = RecordingDeleteClient()
    adapter = br.OCIObjectStorageAdapter(
        client=client, namespace="ns", bucket="bucket", prefix="opspilot-backups"
    )
    with pytest.raises(NotImplementedError):
        adapter.delete("gen.enc")


def test_filesystem_adapter_cannot_pretend_to_delete_versions(tmp_path):
    adapter = br.LocalFilesystemAdapter(tmp_path)
    with pytest.raises(NotImplementedError):
        adapter.delete_object_version("gen.enc", "v-1", dry_run=False)


# ---------------------------------------------------------------------------
# Receipts on disk
# ---------------------------------------------------------------------------


def test_upload_receipt_round_trip_preserves_the_wrapped_dek(tmp_path):
    receipt = make_receipt("gen-1")
    path = br.write_upload_receipt(tmp_path / "receipts" / "gen-1.receipt.json", receipt)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["wrapped_dek"] == "wrapped-dek-ciphertext"
    assert stored["object_reference"]["object_name"].endswith("gen-1.tar.gz.enc")
    assert path.stat().st_mode & 0o007 == 0

    loaded, invalid = br.load_remote_receipts(path.parent)
    assert invalid == []
    generations = br.associate_versions_with_generations(
        versions_for(stored), loaded
    )
    assert generations[0]["complete"] is True


def test_status_record_writer_strips_the_dek_but_the_receipt_writer_keeps_it(tmp_path):
    payload = {"backup_id": "gen-1", "wrapped_dek": "ciphertext", "nested": {"password": "hunter2"}}
    br.write_backup_status(tmp_path / "status.json", payload)
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert "wrapped_dek" not in status
    assert "password" not in status["nested"]

    br.write_upload_receipt(tmp_path / "receipt.json", payload)
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["wrapped_dek"] == "ciphertext"
    assert "password" not in receipt["nested"]


def test_remote_retention_cli_plan_from_offline_inventory(tmp_path, capsys):
    receipts_dir = tmp_path / "receipts"
    receipts = []
    versions = []
    for day in range(1, 6):
        backup_id = f"202601{day:02d}T020000Z"
        receipt = make_receipt(backup_id)
        br.write_upload_receipt(receipts_dir / f"{backup_id}.receipt.json", receipt)
        receipts.append(receipt)
        versions.extend(versions_for(receipt))
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"versions": versions, "complete": True}), encoding="utf-8")

    rc = br.main(
        [
            "retention-remote",
            "--receipts-dir",
            str(receipts_dir),
            "--inventory-json",
            str(inventory),
            "--daily",
            "2",
            "--weekly",
            "0",
            "--monthly",
            "0",
            "--json",
        ]
    )
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert plan["delete_generations"] == [
        "20260101T020000Z",
        "20260102T020000Z",
        "20260103T020000Z",
    ]
    assert plan["inventory_source"] == "offline-json"


def test_remote_retention_apply_is_refused_for_an_offline_inventory(tmp_path, monkeypatch, capsys):
    receipts_dir = tmp_path / "receipts"
    receipts_dir.mkdir()
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"versions": [], "complete": True}), encoding="utf-8")
    monkeypatch.setenv("OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY", "1")
    rc = br.main(
        [
            "retention-remote",
            "--receipts-dir",
            str(receipts_dir),
            "--inventory-json",
            str(inventory),
            "--apply",
            "--confirm-delete",
        ]
    )
    assert rc == 1
    assert "offline inventory" in capsys.readouterr().err


def test_remote_retention_apply_requires_both_gates(tmp_path, monkeypatch, capsys):
    receipts_dir = tmp_path / "receipts"
    receipts_dir.mkdir()
    monkeypatch.delenv("OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY", raising=False)
    rc = br.main(["retention-remote", "--receipts-dir", str(receipts_dir), "--apply"])
    assert rc == 1
    assert "--confirm-delete" in capsys.readouterr().err

    rc = br.main(
        ["retention-remote", "--receipts-dir", str(receipts_dir), "--apply", "--confirm-delete"]
    )
    assert rc == 1
    assert "OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY" in capsys.readouterr().err
