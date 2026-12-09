"""Phase 29M.2.3.4 - status record, freshness, alerts, budget guards and a
mocked end-to-end pipeline.

No network, no Docker, no real OCI client: the pipeline runs against a
filesystem "bucket" and temporary paths, and every failure is simulated.
"""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import backup_restore as br

UTC = timezone.utc


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _sqlite_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        connection.execute("INSERT INTO t (v) VALUES ('row')")
        connection.commit()
    finally:
        connection.close()
    return path


@pytest.fixture
def status_file(tmp_path: Path) -> Path:
    return tmp_path / "state" / "backup-status.json"


# ---------------------------------------------------------------------------
# Status record lifecycle
# ---------------------------------------------------------------------------


def test_new_status_record_starts_pending_with_no_verified_offsite_time():
    record = br.new_status_record(backup_id="gen-1")
    assert record["schema_version"] == br.STATUS_SCHEMA_VERSION
    assert record["status"] == br.RUN_RUNNING
    assert set(record["stages"]) == set(br.STAGES)
    assert record["last_verified_offsite_backup_at"] is None
    for stage in record["stages"].values():
        assert stage["status"] == br.STAGE_PENDING


def test_full_successful_run_marks_success_and_sets_offsite_time(status_file):
    br.update_status_record(status_file, backup_id="gen-1", new_attempt=True)
    for stage in br.MANDATORY_STAGES:
        br.update_status_record(status_file, stage=stage, result=br.STAGE_OK)
    record = br.read_backup_status(status_file)
    assert record["status"] == br.RUN_SUCCESS
    assert record["last_local_complete_backup_at"]
    assert record["last_encrypted_backup_at"]
    assert record["last_verified_offsite_backup_at"]
    assert record["last_verified_generation_id"] == "gen-1"
    assert record["completed_at"]


def test_local_success_never_advances_offsite_freshness(status_file):
    br.update_status_record(status_file, backup_id="gen-1", new_attempt=True)
    br.update_status_record(status_file, stage="local_backup", result=br.STAGE_OK)
    br.update_status_record(status_file, stage="encryption", result=br.STAGE_OK)
    record = br.read_backup_status(status_file)
    assert record["last_local_complete_backup_at"]
    assert record["last_verified_offsite_backup_at"] is None
    freshness = br.backup_freshness(record)
    assert freshness["fresh"] is False


def test_failed_mandatory_stage_fails_the_whole_run_even_if_later_stages_pass(status_file):
    br.update_status_record(status_file, backup_id="gen-1", new_attempt=True)
    br.update_status_record(status_file, stage="local_backup", result=br.STAGE_OK)
    br.update_status_record(
        status_file, stage="remote_upload", result=br.STAGE_FAILED, detail="HTTP 503"
    )
    for stage in ("manifest_verification", "encryption", "remote_verification", "backend_restart"):
        br.update_status_record(status_file, stage=stage, result=br.STAGE_OK)
    record = br.read_backup_status(status_file)
    assert record["status"] == br.RUN_FAILED
    assert "remote_upload" in record["failure_reason"]


def test_new_attempt_resets_stage_results_but_keeps_history(status_file):
    br.update_status_record(status_file, backup_id="gen-1", new_attempt=True)
    for stage in br.MANDATORY_STAGES:
        br.update_status_record(status_file, stage=stage, result=br.STAGE_OK)
    first = br.read_backup_status(status_file)

    br.update_status_record(status_file, backup_id="gen-2", new_attempt=True)
    second = br.read_backup_status(status_file)
    assert second["status"] == br.RUN_RUNNING
    assert second["backup_id"] == "gen-2"
    assert all(
        stage["status"] == br.STAGE_PENDING
        for stage in second["stages"].values()
    )
    # A yesterday success must not survive as today's stage result.
    assert second["last_verified_offsite_backup_at"] == first["last_verified_offsite_backup_at"]


def test_backend_restart_failure_is_recorded_separately(status_file):
    br.update_status_record(status_file, backup_id="gen-1", new_attempt=True)
    br.update_status_record(
        status_file,
        stage="backend_restart",
        result=br.STAGE_FAILED,
        detail="health check timed out",
    )
    record = br.read_backup_status(status_file)
    assert record["backend_restart_failed"] is True
    assert record["status"] == br.RUN_FAILED


def test_status_record_never_contains_secrets(status_file):
    br.update_status_record(
        status_file,
        backup_id="gen-1",
        stage="remote_upload",
        result=br.STAGE_OK,
        patch={
            "wrapped_dek": "ciphertext-should-not-be-here",
            "credentials": {"password": "hunter2", "token": "abc"},
            "nested": [{"private_key": "-----BEGIN PRIVATE KEY-----"}],
            "note": "uploaded",
        },
    )
    raw = status_file.read_text(encoding="utf-8")
    for secret in ("hunter2", "abc", "BEGIN PRIVATE KEY", "ciphertext-should-not-be-here"):
        assert secret not in raw
    record = json.loads(raw)
    assert record["note"] == "uploaded"


# ---------------------------------------------------------------------------
# Freshness
# ---------------------------------------------------------------------------


def test_freshness_uses_the_verified_offsite_timestamp():
    now = datetime(2026, 5, 10, 12, tzinfo=UTC)
    status = {"last_verified_offsite_backup_at": _iso(now - timedelta(hours=5))}
    freshness = br.backup_freshness(status, now=now, threshold_hours=24)
    assert freshness["fresh"] is True
    assert freshness["age_hours"] == pytest.approx(5.0)


def test_stale_verified_backup_is_detected():
    now = datetime(2026, 5, 10, 12, tzinfo=UTC)
    status = {"last_verified_offsite_backup_at": _iso(now - timedelta(hours=30))}
    freshness = br.backup_freshness(status, now=now, threshold_hours=24)
    assert freshness["fresh"] is False
    assert freshness["reason"] == "stale verified off-site backup"


def test_missed_schedule_is_detected_from_the_last_attempt():
    now = datetime(2026, 5, 10, 12, tzinfo=UTC)
    status = {
        "last_attempted_backup_at": _iso(now - timedelta(hours=72)),
        "last_verified_offsite_backup_at": _iso(now - timedelta(hours=72)),
    }
    freshness = br.backup_freshness(
        status, now=now, threshold_hours=24, schedule_interval_hours=24
    )
    assert freshness["schedule_missed"] is True


def test_no_verified_backup_is_reported_as_missing_not_fresh():
    freshness = br.backup_freshness({})
    assert freshness["fresh"] is False
    assert "no verified off-site backup" in freshness["reason"]


# ---------------------------------------------------------------------------
# Alert conditions and de-duplication
# ---------------------------------------------------------------------------


def _alerts_for(stage, result, detail=None, **kwargs):
    status = br.new_status_record(backup_id="gen-1")
    status["stages"][stage] = {"status": result, "detail": detail}
    status["status"] = br.RUN_FAILED
    return br.evaluate_alerts(status, **kwargs)


def test_each_failed_stage_maps_to_its_documented_alert():
    freshness = {"fresh": True, "schedule_missed": False}
    assert br.ALERT_LOCAL_BACKUP_FAILED in {
        a["code"] for a in _alerts_for("local_backup", "failed", freshness=freshness)
    }
    assert br.ALERT_POSTGRES_DUMP_FAILED in {
        a["code"] for a in _alerts_for("postgres_dump", "failed", freshness=freshness)
    }
    assert br.ALERT_ENCRYPTION_FAILED in {
        a["code"] for a in _alerts_for("encryption", "failed", freshness=freshness)
    }
    assert br.ALERT_UPLOAD_FAILED in {
        a["code"] for a in _alerts_for("remote_upload", "failed", freshness=freshness)
    }
    assert br.ALERT_REMOTE_READBACK_FAILED in {
        a["code"]
        for a in _alerts_for(
            "remote_verification", "failed", "downloaded digest differs", freshness=freshness
        )
    }
    assert br.ALERT_KMS_UNAVAILABLE in {
        a["code"]
        for a in _alerts_for(
            "encryption", "failed", "Vault KMS unavailable", freshness=freshness
        )
    }


def test_remote_metadata_mismatch_and_backend_restart_alerts():
    freshness = {"fresh": True, "schedule_missed": False}
    codes = {
        a["code"]
        for a in _alerts_for(
            "remote_verification", "failed", "checksum mismatch", freshness=freshness
        )
    }
    assert br.ALERT_REMOTE_METADATA_MISMATCH in codes

    status = br.new_status_record(backup_id="gen-1")
    status["backend_restart_failed"] = True
    codes = {a["code"] for a in br.evaluate_alerts(status, freshness=freshness)}
    assert br.ALERT_BACKEND_RESTART_FAILED in codes


def test_stale_and_missed_schedule_alerts():
    status = br.new_status_record(backup_id="gen-1")
    alerts = br.evaluate_alerts(
        status,
        freshness={"fresh": False, "schedule_missed": True, "reason": "stale"},
    )
    codes = {a["code"] for a in alerts}
    assert br.ALERT_VERIFIED_BACKUP_STALE in codes
    assert br.ALERT_SCHEDULE_MISSED in codes


def test_disk_alerts_come_from_the_budget_result():
    freshness = {"fresh": True, "schedule_missed": False}
    status = br.new_status_record()
    warning = br.evaluate_alerts(
        status, freshness=freshness, disk={"status": "warning", "used_percent": 75}
    )
    assert {a["code"] for a in warning} == {br.ALERT_LOW_DISK_WARNING}

    critical = br.evaluate_alerts(
        status, freshness=freshness, disk={"status": "critical", "used_percent": 90}
    )
    assert br.ALERT_LOW_DISK_CRITICAL in {a["code"] for a in critical}

    insufficient = br.evaluate_alerts(
        status, freshness=freshness, disk={"status": "insufficient", "used_percent": 40}
    )
    assert br.ALERT_INSUFFICIENT_TEMP_SPACE in {a["code"] for a in insufficient}


def test_retention_protection_and_timer_alerts():
    freshness = {"fresh": True, "schedule_missed": False}
    status = br.new_status_record(backup_id="gen-1")
    status["retention_refused"] = [{"reason": "would leave fewer than 1 verified generations"}]
    codes = {
        a["code"]
        for a in br.evaluate_alerts(status, freshness=freshness, identity={"timer_enabled": False})
    }
    assert br.ALERT_RETENTION_PROTECTION in codes
    assert br.ALERT_TIMER_NOT_RUNNING in codes

    status["inventory_incomplete"] = True
    codes = {a["code"] for a in br.evaluate_alerts(status, freshness=freshness)}
    assert br.ALERT_REMOTE_INVENTORY_FAILED in codes


def test_alert_deduplication_suppresses_repeats_within_the_cooldown():
    now = datetime(2026, 5, 10, 12, tzinfo=UTC)
    alerts = [
        {"code": br.ALERT_UPLOAD_FAILED, "severity": "critical", "dedupe_key": "UPLOAD_FAILED"}
    ]
    emitted, state = br.apply_alert_dedupe({}, alerts, now=now, cooldown_minutes=60)
    assert len(emitted) == 1
    assert "UPLOAD_FAILED" in state

    emitted, state = br.apply_alert_dedupe(
        state, alerts, now=now + timedelta(minutes=30), cooldown_minutes=60
    )
    assert emitted == []

    emitted, _state = br.apply_alert_dedupe(
        state, alerts, now=now + timedelta(minutes=90), cooldown_minutes=60
    )
    assert len(emitted) == 1


# ---------------------------------------------------------------------------
# Disk and storage budget
# ---------------------------------------------------------------------------

GB = 1024**3


def test_disk_budget_thresholds_and_refusal():
    ok = br.build_space_budget("/tmp", 10 * GB, usage=(1000 * GB, 100 * GB, 900 * GB))
    assert ok["status"] == "ok"
    assert ok["refuse"] is False

    warning = br.build_space_budget("/tmp", 10 * GB, usage=(1000 * GB, 750 * GB, 250 * GB))
    assert warning["status"] == "warning"
    assert warning["refuse"] is False

    critical = br.build_space_budget("/tmp", 10 * GB, usage=(1000 * GB, 860 * GB, 140 * GB))
    assert critical["status"] == "critical"
    assert critical["refuse"] is True
    assert "critical threshold" in critical["reason"]


def test_disk_budget_refuses_when_staging_cannot_fit():
    budget = br.build_space_budget("/tmp", 500 * GB, usage=(1000 * GB, 500 * GB, 500 * GB))
    assert budget["status"] == "insufficient"
    assert budget["refuse"] is True
    assert budget["required_bytes"] > 500 * GB


def test_disk_budget_refuses_when_a_backup_would_exhaust_the_volume():
    budget = br.build_space_budget("/tmp", 300 * GB, usage=(1000 * GB, 495 * GB, 505 * GB))
    assert budget["refuse"] is True
    # Staging plus verification would drive the volume negative.
    assert budget["free_after_bytes"] < 0
    assert str(budget["free_bytes"]) in budget["reason"]


def test_disk_budget_never_assumes_a_fixed_compression_ratio():
    source = 100 * GB
    budget = br.build_space_budget("/tmp", source, usage=(1000 * GB, 100 * GB, 900 * GB))
    # Incompressible ciphertext: the archive estimate tracks the source size, it
    # is not 70% of it.
    assert budget["archive_estimate_bytes"] >= source
    assert budget["verification_temp_bytes"] == budget["archive_estimate_bytes"]


def test_remote_budget_is_unknown_without_an_inventory():
    report = br.remote_storage_report([], inventory_available=False)
    assert report["status"] == "unknown"
    assert report["stored_ciphertext_bytes"] is None
    assert report["version_count"] is None


def test_remote_budget_reports_soft_and_hard_limits():
    generations = [
        {
            "backup_id": "gen-1",
            "object_name": "opspilot-backups/gen-1.tar.gz.enc",
            "complete": True,
            "components": [
                {
                    "name": "opspilot-backups/gen-1.tar.gz.enc",
                    "versions": [
                        {
                            "name": "opspilot-backups/gen-1.tar.gz.enc",
                            "size": 100,
                            "is_delete_marker": False,
                        },
                        {
                            "name": "opspilot-backups/gen-1.tar.gz.enc",
                            "size": 90,
                            "is_delete_marker": True,
                        },
                    ],
                }
            ],
        }
    ]
    report = br.remote_storage_report(
        generations, budget_bytes=1000, soft_limit_bytes=50, hard_limit_bytes=100
    )
    assert report["stored_ciphertext_bytes"] == 100
    assert report["version_count"] == 2
    assert report["remaining_budget_bytes"] == 900
    assert report["status"] == "hard_limit_reached"


def test_restore_space_estimate_covers_every_intermediate_copy():
    estimate = br.restore_space_estimate(ciphertext_bytes=100 * GB)
    assert estimate["ciphertext_download_bytes"] == 100 * GB
    assert estimate["decrypted_archive_bytes"] >= 100 * GB
    assert estimate["extracted_bytes"] >= 100 * GB
    assert estimate["total_required_bytes"] > 300 * GB


def test_estimate_source_bytes_measures_files_and_directories(tmp_path):
    directory = tmp_path / "chroma"
    (directory / "sub").mkdir(parents=True)
    (directory / "a.bin").write_bytes(b"x" * 100)
    (directory / "sub" / "b.bin").write_bytes(b"y" * 50)
    single = tmp_path / "app.sqlite"
    single.write_bytes(b"z" * 10)

    measured = br.estimate_source_bytes([str(directory), str(single)])
    assert measured["source_bytes"] == 160
    assert {entry["path"] for entry in measured["sources"]} == {str(directory), str(single)}


def test_estimate_source_bytes_does_not_follow_symlinks(tmp_path):
    target = tmp_path / "outside"
    target.mkdir()
    (target / "big.bin").write_bytes(b"x" * 1024)
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    measured = br.estimate_source_bytes([str(link)])
    assert measured["source_bytes"] == 0


# ---------------------------------------------------------------------------
# Status / preflight CLI
# ---------------------------------------------------------------------------


def test_status_cli_exit_code_tracks_freshness(status_file, capsys):
    now = datetime.now(UTC)
    br.write_backup_status(
        status_file,
        {"status": br.RUN_SUCCESS, "last_verified_offsite_backup_at": _iso(now)},
    )
    assert br.main(["status", "--status-file", str(status_file)]) == 0

    br.write_backup_status(
        status_file,
        {
            "status": br.RUN_SUCCESS,
            "last_verified_offsite_backup_at": _iso(now - timedelta(hours=48)),
        },
    )
    assert br.main(["status", "--status-file", str(status_file)]) == 1


def test_status_cli_alert_mode_prints_alerts_for_journald(status_file, capsys):
    br.write_backup_status(
        status_file,
        {
            "schema_version": br.STATUS_SCHEMA_VERSION,
            "status": br.RUN_FAILED,
            "stages": {"remote_upload": {"status": "failed", "detail": "HTTP 503"}},
            "last_verified_offsite_backup_at": _iso(datetime.now(UTC) - timedelta(hours=72)),
        },
    )
    rc = br.main(["status", "--status-file", str(status_file), "--alert"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "UPLOAD_FAILED" in captured.err
    assert "VERIFIED_BACKUP_STALE" in captured.err


def test_preflight_reports_budget_and_key_state(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.bin").write_bytes(b"x" * 1024)
    monkeypatch.delenv("OPSPILOT_BACKUP_REQUIRE_ENCRYPTION", raising=False)
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", raising=False)
    rc = br.main(
        ["preflight", "--backup-root", str(tmp_path), "--source", str(source), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source_bytes"] == 1024
    assert payload["budget"]["refuse"] is False
    assert payload["encryption_key"]["configured"] is False


def test_preflight_fails_closed_when_encryption_is_required_but_missing(
    tmp_path, monkeypatch, capsys
):
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.bin").write_bytes(b"x" * 1024)
    monkeypatch.setenv("OPSPILOT_BACKUP_REQUIRE_ENCRYPTION", "1")
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", raising=False)
    rc = br.main(
        ["preflight", "--backup-root", str(tmp_path), "--source", str(source), "--json"]
    )
    assert rc == 2
    assert "encryption is required" in capsys.readouterr().err


def test_preflight_accepts_a_valid_environment_key(tmp_path, monkeypatch, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "data.bin").write_bytes(b"x" * 1024)
    monkeypatch.setenv("OPSPILOT_BACKUP_REQUIRE_ENCRYPTION", "1")
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", raising=False)
    monkeypatch.setenv(
        "OPSPILOT_BACKUP_ENCRYPTION_KEY", base64.b64encode(b"k" * 32).decode()
    )
    rc = br.main(
        ["preflight", "--backup-root", str(tmp_path), "--source", str(source), "--json"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["encryption_key"]["usable"] is True


# ---------------------------------------------------------------------------
# End-to-end mocked pipeline
# ---------------------------------------------------------------------------


@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    app_db = _sqlite_file(tmp_path / "data" / "opspilot_app.sqlite")
    checkpoint_db = _sqlite_file(tmp_path / "data" / "opspilot_checkpoints.sqlite")
    chroma = tmp_path / "data" / "chroma"
    chroma.mkdir()
    (chroma / "segment.bin").write_bytes(b"vector-data")
    monkeypatch.setenv("OPSPILOT_APP_DB", str(app_db))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DB", str(checkpoint_db))
    monkeypatch.setenv("OPSPILOT_CHROMA_DIR", str(chroma))
    monkeypatch.setenv("OPSPILOT_CHECKPOINT_DIR", str(tmp_path / "data" / "checkpoints"))
    monkeypatch.delenv("OPSPILOT_BACKUP_MODE", raising=False)
    monkeypatch.delenv("OPSPILOT_PRODUCTION", raising=False)
    monkeypatch.setenv(
        "OPSPILOT_BACKUP_ENCRYPTION_KEY", base64.b64encode(b"k" * 32).decode()
    )
    return {
        "root": tmp_path / "backups",
        "bucket": tmp_path / "bucket",
        "status": tmp_path / "backups" / ".state" / "backup-status.json",
        "backup_id": "20260105T020000Z",
    }


def test_end_to_end_mocked_pipeline_reaches_verified_success(pipeline_env, capsys):
    env = pipeline_env
    generation = env["root"] / "generations" / env["backup_id"]
    encrypted = env["root"] / "encrypted" / f"{env['backup_id']}.tar.gz.enc"
    receipt = env["root"] / "receipts" / f"{env['backup_id']}.receipt.json"

    # 1. local backup + encryption (PostgreSQL dump is not configured here).
    assert (
        br.main(
            [
                "backup",
                "--output-dir",
                str(generation),
                "--encrypt",
                "--encrypted-output",
                str(encrypted),
            ]
        )
        == 0
    )
    assert (generation / "manifest.json").is_file()
    assert encrypted.is_file()

    # 2. manifest verification.
    assert br.main(["verify", "--backup-dir", str(generation)]) == 0

    # 3. upload with metadata + full read-back verification.
    remote_key = f"opspilot-backups/{env['backup_id']}.tar.gz.enc"
    assert (
        br.main(
            [
                "remote-upload-secure",
                "--local-path",
                str(encrypted),
                "--remote-key",
                remote_key,
                "--backup-id",
                env["backup_id"],
                "--receipt-out",
                str(receipt),
                "--mock-bucket-dir",
                str(env["bucket"]),
            ]
        )
        == 0
    )
    stored = json.loads(receipt.read_text(encoding="utf-8"))
    assert stored["final_status"] == "REMOTE_VERIFIED"
    assert stored["remote_metadata_verification_status"] is True
    assert stored["full_readback_verification_status"] is True
    assert (env["bucket"] / "bucket" / remote_key).is_file()
    sidecar = env["bucket"] / "bucket" / f"opspilot-backups/{env['backup_id']}.receipt.json"
    assert sidecar.is_file()

    # 4. independent re-verification.
    assert (
        br.main(
            [
                "remote-verify-secure",
                "--receipt",
                str(receipt),
                "--mock-bucket-dir",
                str(env["bucket"]),
            ]
        )
        == 0
    )

    # 5. status record reaches SUCCESS and records the off-site timestamp.
    for stage in br.MANDATORY_STAGES:
        br.update_status_record(
            env["status"], backup_id=env["backup_id"], stage=stage, result=br.STAGE_OK
        )
    record = br.read_backup_status(env["status"])
    assert record["status"] == br.RUN_SUCCESS
    assert record["last_verified_generation_id"] == env["backup_id"]
    freshness = br.backup_freshness(record)
    assert freshness["fresh"] is True

    # 6. retention stays a dry-run plan.
    assert br.main(["retention", "--backup-dir", str(env["root"] / "generations")]) == 0
    assert generation.is_dir()


def test_pipeline_encryption_failure_is_fail_closed(pipeline_env, monkeypatch, capsys):
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", raising=False)
    generation = pipeline_env["root"] / "generations" / "attempt"
    encrypted = pipeline_env["root"] / "encrypted" / "attempt.tar.gz.enc"
    rc = br.main(
        [
            "backup",
            "--output-dir",
            str(generation),
            "--encrypt",
            "--encrypted-output",
            str(encrypted),
        ]
    )
    assert rc == 1
    assert not encrypted.exists()
    assert "encryption" in capsys.readouterr().err.lower()


def test_pipeline_upload_failure_does_not_report_success(pipeline_env, monkeypatch, capsys):
    env = pipeline_env
    encrypted = env["root"] / "encrypted" / "x.tar.gz.enc"
    encrypted.parent.mkdir(parents=True)
    encrypted.write_bytes(b"ciphertext")

    def boom(self, local_path, remote_key):
        raise RuntimeError("object storage unavailable")

    monkeypatch.setattr(br.LocalFilesystemAdapter, "upload", boom)
    receipt = env["root"] / "receipts" / "x.receipt.json"
    rc = br.main(
        [
            "remote-upload-secure",
            "--local-path",
            str(encrypted),
            "--remote-key",
            "opspilot-backups/x.tar.gz.enc",
            "--backup-id",
            "x",
            "--receipt-out",
            str(receipt),
            "--mock-bucket-dir",
            str(env["bucket"]),
        ]
    )
    assert rc == 1
    stored = json.loads(receipt.read_text(encoding="utf-8"))
    assert stored["final_status"] == br.UPLOAD_FAILED
    # The failure is persisted for the alert path and limits cannot delete it.
    generations = br.associate_versions_with_generations([], [stored])
    assert generations[0]["complete"] is False


def test_pipeline_corrupted_remote_copy_fails_reverification(pipeline_env):
    env = pipeline_env
    encrypted = env["root"] / "encrypted" / "y.tar.gz.enc"
    encrypted.parent.mkdir(parents=True)
    encrypted.write_bytes(b"ciphertext-bytes")
    receipt = env["root"] / "receipts" / "y.receipt.json"
    remote_key = "opspilot-backups/y.tar.gz.enc"
    assert (
        br.main(
            [
                "remote-upload-secure",
                "--local-path",
                str(encrypted),
                "--remote-key",
                remote_key,
                "--backup-id",
                "y",
                "--receipt-out",
                str(receipt),
                "--mock-bucket-dir",
                str(env["bucket"]),
            ]
        )
        == 0
    )
    stored_path = env["bucket"] / "bucket" / remote_key
    stored_path.write_bytes(b"tampered")

    rc = br.main(
        [
            "remote-verify-secure",
            "--receipt",
            str(receipt),
            "--mock-bucket-dir",
            str(env["bucket"]),
        ]
    )
    assert rc == 1
    assert json.loads(receipt.read_text(encoding="utf-8"))["final_status"] == (
        "REMOTE_VERIFICATION_FAILED"
    )


def test_pipeline_never_falls_back_to_a_local_mock_silently(pipeline_env, monkeypatch):
    encrypted = pipeline_env["root"] / "encrypted" / "z.tar.gz.enc"
    encrypted.parent.mkdir(parents=True)
    encrypted.write_bytes(b"ciphertext")
    monkeypatch.delenv("OPSPILOT_OCI_NAMESPACE", raising=False)
    monkeypatch.delenv("OPSPILOT_OCI_BUCKET", raising=False)
    receipt = pipeline_env["root"] / "receipts" / "z.receipt.json"
    rc = br.main(
        [
            "remote-upload-secure",
            "--local-path",
            str(encrypted),
            "--remote-key",
            "opspilot-backups/z.tar.gz.enc",
            "--backup-id",
            "z",
            "--receipt-out",
            str(receipt),
        ]
    )
    assert rc == 1
    stored = json.loads(receipt.read_text(encoding="utf-8"))
    assert stored["final_status"] == br.UPLOAD_FAILED
    assert "OCI" in stored["failure_reason"]
