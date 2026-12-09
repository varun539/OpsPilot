"""Backup runtime packaging tests (Phase 29M.2.3.4.1).

Static review of the Dockerfile, Compose service and dependency pins. These do
not build or start anything; they prove the scheduled one-shot container is
wired to a runtime that contains the backup script, the OCI SDK and a
PostgreSQL client matching the server major version.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.production.yaml"
DOCKERFILE = ROOT / "backend" / "Dockerfile.backup"
CLOUD_REQUIREMENTS = ROOT / "requirements-backup-cloud.txt"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _backup_service() -> dict:
    return _compose()["services"]["backup"]


def test_backup_service_uses_a_dedicated_image() -> None:
    service = _backup_service()
    assert service["build"]["dockerfile"] == "backend/Dockerfile.backup"
    assert service["image"] == "opspilot-backup:production"
    # The public API image must not be reused for the cloud/backup tooling.
    assert service["image"] != _compose()["services"]["backend"]["image"]


def test_backup_service_is_profile_gated_and_one_shot() -> None:
    service = _backup_service()
    assert service["profiles"] == ["backup"]
    assert service["restart"] == "no"
    assert "ports" not in service


def test_backup_service_mounts_every_stage_and_network() -> None:
    service = _backup_service()
    volumes = service["volumes"]
    assert "opspilot-app-data:/var/lib/opspilot/app" in volumes
    assert "opspilot-checkpoint-data:/var/lib/opspilot/checkpoints" in volumes
    assert "opspilot-chroma-data:/var/lib/opspilot/chroma:ro" in volumes
    assert "opspilot-backups:/var/lib/opspilot/backups" in volumes
    assert service["networks"] == ["internal", "edge"]
    assert service["cap_drop"] == ["ALL"]


def test_backup_image_pins_a_python_version_supported_by_the_oci_sdk() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM python:3.13-slim-bookworm" in text
    # 3.14 is not an OCI SDK supported runtime; do not advertise it.
    assert "python:3.14" not in text


def test_backup_image_installs_the_cloud_dependencies_and_script() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY requirements-backup-cloud.txt" in text
    assert "pip install -r requirements-backup-cloud.txt" in text
    assert "COPY --chown=opspilot:opspilot scripts ./scripts" in text
    assert "import cryptography, oci" in text
    # The API dependency set stays out of this image.
    assert "COPY requirements.txt" not in text
    assert "requirements-embeddings" not in text


def test_backup_image_ships_matching_postgresql_client_binaries() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "postgresql-client-16" in text
    assert 'test "$(pg_dump --version | awk \'{print $3}\' | cut -d. -f1)" = "16"' in text
    assert "pg_restore --version" in text
    # Approximate check that the client is not pulled from bookworm's 15.x suite
    # without the PGDG repository.
    assert "apt.postgresql.org" in text


def test_backup_image_runs_unprivileged_with_matching_volume_ids() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "--uid 10001" in text
    assert "--gid 10001" in text
    assert "USER opspilot" in text
    assert "/var/lib/opspilot/backups" in text
    # No ENTRYPOINT directive: the host orchestrator supplies the subcommand.
    assert not re.search(r"^ENTRYPOINT\b", text, re.MULTILINE)


def test_cloud_requirements_are_exactly_pinned() -> None:
    pins = [
        line.split("#", 1)[0].strip()
        for line in CLOUD_REQUIREMENTS.read_text(encoding="utf-8").splitlines()
        if line.split("#", 1)[0].strip()
    ]
    assert pins, "requirements-backup-cloud.txt declares no dependencies"
    # Phase 29M.2.3.4.2: ranges allowed two builds of the same Dockerfile to
    # install different code, so every entry - direct or transitive - must be
    # an exact `==` pin.
    for pin in pins:
        assert re.fullmatch(r"[A-Za-z0-9._-]+==[A-Za-z0-9._+-]+", pin), pin
    direct = {pin.split("==", 1)[0].lower(): pin.split("==", 1)[1] for pin in pins}
    assert direct["oci"] == "2.194.0"
    assert direct["cryptography"] == "50.0.2"
    # The OCI SDK requires cryptography < 51.0.0; the pin must stay inside it.
    assert tuple(int(part) for part in direct["cryptography"].split(".")[:2]) < (51, 0)
    # A partially pinned file would defeat the point: the whole resolved
    # closure has to be fixed.
    assert len(pins) >= 20


def test_api_runtime_does_not_install_the_oci_sdk() -> None:
    api_requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    for line in api_requirements.splitlines():
        stripped = line.strip().lower()
        assert not stripped.startswith("oci"), line
    assert "cryptography" in api_requirements


def test_orchestrator_invokes_the_script_that_the_image_contains() -> None:
    orchestrator = (ROOT / "scripts" / "compose-backup.sh").read_text(encoding="utf-8")
    assert "python scripts/backup_restore.py" in orchestrator
    assert "run --rm --no-deps" in orchestrator
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "WORKDIR /app" in text
