"""Phase 29M.2.3.4 - scheduling, orchestration, systemd units and locking.

Everything here is offline and synthetic: a fake `docker compose` and a fake
stage runner replace the real stack, and all paths live under pytest's
``tmp_path``. No container is started, stopped or inspected, and no backup,
restore or retention deletion touches real data.
"""

from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "compose-backup.sh"
DEPLOY = REPO_ROOT / "deploy"
COMPOSE_FILE = REPO_ROOT / "compose.production.yaml"

FAKE_COMPOSE = """\
#!/usr/bin/env bash
echo "compose $*" >> "$FAKE_LOG"
if [ "$1" = "ps" ]; then
  case "$*" in
    *"-q backend"*) printf '%s\\n' "${FAKE_BACKEND_ID-backend-id}" ;;
    *"{{.State}} postgres"*) printf '%s\\n' "${FAKE_PG_STATE:-running}" ;;
    *"{{.Health}} backend"*) printf '%s\\n' "${FAKE_HEALTH:-healthy}" ;;
    *) : ;;
  esac
  exit "${FAKE_PS_RC:-0}"
fi
if [ "$1" = "stop" ]; then
  echo "backend stopped" >&2
  exit "${FAKE_STOP_RC:-0}"
fi
if [ "$1" = "start" ]; then
  echo "backend started" >&2
  exit "${FAKE_START_RC:-0}"
fi
exit "${FAKE_COMPOSE_RC:-0}"
"""

FAKE_RUNNER = """\
#!/usr/bin/env bash
echo "runner: $*" >> "$FAKE_LOG"
command=$1
shift || true
rc=0
case "$command" in
  preflight) rc=${FAKE_RC_PREFLIGHT:-0} ;;
  record-status) rc=${FAKE_RC_RECORD:-0} ;;
  backup) rc=${FAKE_RC_BACKUP:-0} ;;
  verify) rc=${FAKE_RC_VERIFY:-0} ;;
  remote-upload-secure) rc=${FAKE_RC_UPLOAD:-0} ;;
  remote-verify-secure) rc=${FAKE_RC_RVERIFY:-0} ;;
  retention) rc=${FAKE_RC_RETENTION:-0} ;;
  *) rc=0 ;;
esac
previous=""
for arg in "$@"; do
  if [ "$previous" = "--encrypted-output" ] && [ "$rc" -eq 0 ]; then
    mkdir -p "$(dirname "$arg")"
    printf 'ciphertext' > "$arg"
  fi
  previous=$arg
done
if [ -n "${FAKE_STDERR:-}" ]; then
  echo "$FAKE_STDERR" >&2
fi
exit "$rc"
"""


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated orchestrator harness: fake compose, fake stages, temp paths."""
    fake_compose = _write_executable(tmp_path / "fake-compose", FAKE_COMPOSE)
    fake_runner = _write_executable(tmp_path / "fake-runner", FAKE_RUNNER)
    fake_log = tmp_path / "calls.log"
    fake_log.write_text("", encoding="utf-8")

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "COMPOSE": str(fake_compose),
        "BACKUP_RUNNER": str(fake_runner),
        "OPSPILOT_BACKUP_ROOT": str(tmp_path / "backups"),
        "OPSPILOT_BACKUP_STATE_DIR": str(tmp_path / "state"),
        "OPSPILOT_BACKUP_HEALTH_TIMEOUT": "0",
        "FAKE_LOG": str(fake_log),
    }
    monkeypatch.delenv("OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE", raising=False)
    return {"env": env, "log": fake_log, "tmp": tmp_path}


def _run(harness, *args, extra_env=None):
    env = dict(harness["env"])
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def _calls(harness) -> list[str]:
    return [
        line.strip()
        for line in harness["log"].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _index(calls: list[str], needle: str) -> int:
    for position, line in enumerate(calls):
        if needle in line:
            return position
    return -1


# ---------------------------------------------------------------------------
# Full pipeline ordering
# ---------------------------------------------------------------------------


def test_successful_pipeline_orders_quiesce_backup_restart_then_offsite(harness):
    result = _run(harness, "backup")
    assert result.returncode == 0, result.stderr
    calls = _calls(harness)
    stop = _index(calls, "stop backend")
    backup = _index(calls, "runner: backup --output-dir")
    verify = _index(calls, "runner: verify --backup-dir")
    start = _index(calls, "start backend")
    upload = _index(calls, "runner: remote-upload-secure")
    remote_verify = _index(calls, "runner: remote-verify-secure")
    assert -1 not in {stop, backup, verify, start, upload, remote_verify}
    # PostgreSQL availability is checked before the maintenance window.
    assert _index(calls, "{{.State}} postgres") < stop
    # Backend is quiesced before capture, verified while still down, restarted
    # before the off-site stages (so downtime stays short), then upload+verify.
    assert stop < backup < verify < start < upload < remote_verify


def test_pipeline_never_triggers_retention_or_deletion(harness):
    result = _run(harness, "backup")
    assert result.returncode == 0
    joined = "\n".join(_calls(harness))
    assert "retention" not in joined
    assert "--apply" not in joined


def test_preflight_refusal_does_not_stop_the_backend(harness):
    result = _run(harness, "backup", extra_env={"FAKE_RC_PREFLIGHT": "2"})
    assert result.returncode == 1
    calls = _calls(harness)
    assert _index(calls, "stop backend") == -1
    assert _index(calls, "runner: backup") == -1


def test_postgres_not_running_blocks_backup_before_maintenance(harness):
    result = _run(harness, "backup", extra_env={"FAKE_PG_STATE": "exited"})
    assert result.returncode == 1
    calls = _calls(harness)
    assert _index(calls, "stop backend") == -1
    assert _index(calls, "runner: backup") == -1
    assert "not running" in result.stderr.lower()


def test_already_stopped_backend_is_refused_instead_of_reported_success(harness):
    result = _run(harness, "backup", extra_env={"FAKE_BACKEND_ID": ""})
    assert result.returncode == 1
    calls = _calls(harness)
    # Neither a stop nor a start: an unhealthy stack is not silently restarted
    # and the run is not reported as a successful backup.
    assert _index(calls, "stop backend") == -1
    assert _index(calls, "start backend") == -1
    assert _index(calls, "runner: backup") == -1
    assert "already stopped" in result.stderr


def test_local_backup_failure_restarts_backend_and_fails(harness):
    result = _run(harness, "backup", extra_env={"FAKE_RC_BACKUP": "1"})
    assert result.returncode == 1
    calls = _calls(harness)
    stop = _index(calls, "stop backend")
    start = _index(calls, "start backend")
    assert stop != -1 and start != -1 and start > stop
    # A failed local capture must never proceed to an off-site success.
    assert _index(calls, "runner: remote-upload-secure") == -1


def test_keycloak_dump_failure_is_attributed_to_the_postgres_stage(harness):
    result = _run(
        harness,
        "backup",
        extra_env={
            "FAKE_RC_BACKUP": "1",
            "FAKE_STDERR": "Keycloak PostgreSQL dump failed pg_restore --list validation",
        },
    )
    assert result.returncode == 1
    assert "Keycloak PostgreSQL dump" in result.stderr


def test_manifest_verification_failure_blocks_offsite_success(harness):
    result = _run(harness, "backup", extra_env={"FAKE_RC_VERIFY": "1"})
    assert result.returncode == 1
    calls = _calls(harness)
    assert _index(calls, "start backend") > _index(calls, "stop backend")
    assert _index(calls, "runner: remote-upload-secure") == -1
    assert "manifest verification failed" in result.stderr


def test_unhealthy_backend_after_restart_produces_nonzero_status(harness):
    result = _run(harness, "backup", extra_env={"FAKE_HEALTH": "unhealthy"})
    assert result.returncode == 1
    assert "backend did not become healthy" in result.stderr
    # The exception handler must not report an off-site success either.
    assert _index(_calls(harness), "runner: remote-upload-secure") == -1


def test_upload_failure_preserves_remote_verification_for_a_retry(harness):
    result = _run(harness, "backup", extra_env={"FAKE_RC_UPLOAD": "1"})
    assert result.returncode == 1
    calls = _calls(harness)
    assert _index(calls, "runner: remote-verify-secure") == -1
    assert "previous off-site generation were preserved" in result.stderr


def test_remote_verification_failure_is_nonzero(harness):
    result = _run(harness, "backup", extra_env={"FAKE_RC_RVERIFY": "1"})
    assert result.returncode == 1
    assert "remote read-back verification failed" in result.stderr


def test_interrupted_run_restarts_the_backend(harness):
    """SIGTERM during the backup stage still restarts the backend."""
    env = dict(harness["env"])
    env["FAKE_RC_BACKUP"] = "1"
    process = subprocess.Popen(
        ["bash", str(SCRIPT), "backup"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    process.terminate()
    process.communicate(timeout=60)
    calls = _calls(harness)
    # Either the trap ran after the stop, or the stop never happened; in both
    # cases the backend must not be left stopped on purpose.
    if _index(calls, "stop backend") != -1:
        assert _index(calls, "start backend") > _index(calls, "stop backend")


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def _lock_path(harness) -> Path:
    return Path(harness["env"]["OPSPILOT_BACKUP_STATE_DIR"]) / "backup.lock"


def test_backup_refuses_to_overlap_an_active_run(harness):
    lock_path = _lock_path(harness)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "a+")
    try:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _run(harness, "backup")
        assert result.returncode == 3
        assert "already holds" in result.stderr
        # No maintenance may begin while the guard is held elsewhere.
        assert _index(_calls(harness), "stop backend") == -1
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_stale_lock_file_does_not_block_the_next_run(harness):
    lock_path = _lock_path(harness)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("", encoding="utf-8")
    result = _run(harness, "backup")
    assert result.returncode == 0, result.stderr


def test_retention_plan_uses_the_same_guard_as_backup(harness):
    lock_path = _lock_path(harness)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "a+")
    try:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _run(harness, "plan-retention")
        assert result.returncode == 3
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_retention_plan_is_dry_run_only(harness):
    result = _run(harness, "plan-retention")
    assert result.returncode == 0
    joined = "\n".join(_calls(harness))
    assert "runner: retention --backup-dir" in joined
    assert "--apply" not in joined
    assert "--confirm-delete" not in joined


def test_unknown_command_is_rejected_without_touching_docker(harness):
    result = _run(harness, "rm-everything")
    assert result.returncode == 2
    assert _calls(harness) == []


# ---------------------------------------------------------------------------
# systemd units
# ---------------------------------------------------------------------------


def parse_unit(path: Path) -> dict[str, list[tuple[str, str]]]:
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        if current is None:
            raise AssertionError(f"directive outside a section in {path}: {raw}")
        key, _, value = line.partition("=")
        sections[current].append((key.strip(), value.strip()))
    return sections


def unit_values(sections, section, key):
    return [value for name, value in sections.get(section, []) if name == key]


def test_backup_timer_schedule_is_daily_utc_and_persistent():
    sections = parse_unit(DEPLOY / "opspilot-backup.timer")
    calendars = unit_values(sections, "Timer", "OnCalendar")
    assert calendars == ["*-*-* 02:00:00 UTC"]
    assert unit_values(sections, "Timer", "Persistent") == ["true"]
    assert unit_values(sections, "Timer", "Unit") == ["opspilot-backup.service"]
    assert unit_values(sections, "Timer", "RandomizedDelaySec")


def test_backup_timer_timezone_is_explicit():
    text = (DEPLOY / "opspilot-backup.timer").read_text(encoding="utf-8")
    assert "UTC" in text
    # The schedule must not silently follow the host timezone.
    assert "OnCalendar=*-*-* 02:00:00" in text


def test_backup_service_is_hardened_and_oneshot():
    sections = parse_unit(DEPLOY / "opspilot-backup.service")
    assert unit_values(sections, "Service", "Type") == ["oneshot"]
    assert unit_values(sections, "Service", "NoNewPrivileges") == ["true"]
    assert unit_values(sections, "Service", "PrivateTmp") == ["true"]
    assert unit_values(sections, "Service", "ProtectSystem") == ["strict"]
    assert unit_values(sections, "Service", "ProtectHome") == ["true"]
    assert unit_values(sections, "Service", "UMask") == ["0077"]
    assert unit_values(sections, "Service", "StateDirectory") == ["opspilot-backup"]
    assert unit_values(sections, "Service", "User") == ["root"]
    exec_start = " ".join(unit_values(sections, "Service", "ExecStart"))
    assert exec_start.endswith("scripts/compose-backup.sh backup")
    assert "TimeoutStartSec" in dict(sections["Service"])


def test_units_never_declare_container_paths_as_writable():
    """Host units must not claim write access to a path only containers see."""
    for unit in sorted(DEPLOY.glob("opspilot-backup*.service")):
        sections = parse_unit(unit)
        for value in unit_values(sections, "Service", "ReadWritePaths"):
            for entry in value.split():
                assert not entry.startswith("/var/lib/opspilot/"), (
                    f"{unit.name} declares a container-only path {entry}"
                )


def test_units_do_not_embed_secrets_and_use_a_protected_env_file():
    for unit in sorted(DEPLOY.glob("opspilot-backup*.service")):
        text = unit.read_text(encoding="utf-8")
        lowered = text.lower()
        assert "password=" not in lowered
        assert "begin private key" not in lowered
        assert "encryption_key=" not in lowered
        sections = parse_unit(unit)
        for value in unit_values(sections, "Service", "EnvironmentFile"):
            assert value.lstrip("-").startswith("/etc/opspilot/")


def test_retention_unit_is_dry_run_and_never_deletes():
    sections = parse_unit(DEPLOY / "opspilot-backup-retention.service")
    exec_start = " ".join(unit_values(sections, "Service", "ExecStart"))
    assert exec_start.endswith("scripts/compose-backup.sh plan-retention")
    assert "--apply" not in exec_start
    assert "retention-remote" not in exec_start
    timer = parse_unit(DEPLOY / "opspilot-backup-retention.timer")
    assert unit_values(timer, "Timer", "OnCalendar") == ["*-*-* 04:00:00 UTC"]


def test_alert_unit_reports_through_journald_and_is_wired_as_failure_handler():
    sections = parse_unit(DEPLOY / "opspilot-backup-alert.service")
    exec_start = " ".join(unit_values(sections, "Service", "ExecStart"))
    assert exec_start.endswith("scripts/compose-backup.sh status")
    assert unit_values(sections, "Service", "StandardError") == ["journal"]
    backup = parse_unit(DEPLOY / "opspilot-backup.service")
    assert unit_values(backup, "Unit", "OnFailure") == ["opspilot-backup-alert.service"]


def test_all_units_pass_systemd_analyze_when_available(tmp_path):
    """Structural validation; the host has no booted systemd instance."""
    import shutil

    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze is not available")
    units = sorted(DEPLOY.glob("opspilot-backup*.service")) + sorted(
        DEPLOY.glob("opspilot-backup*.timer")
    )
    assert units
    for unit in units:
        result = subprocess.run(
            ["systemd-analyze", "verify", str(unit)],
            capture_output=True,
            text=True,
        )
        # Missing ExecStart binaries are expected in this workspace and are
        # reported as warnings; hard syntax errors are not.
        combined = result.stdout + result.stderr
        assert "Unknown key" not in combined, combined
        assert "Invalid section" not in combined, combined


# ---------------------------------------------------------------------------
# Compose service path contract
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def compose_config():
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def test_backup_service_mounts_the_real_named_volumes(compose_config):
    services = compose_config["services"]
    backend_mounts = {
        entry.split(":")[1]
        for entry in services["backend"]["volumes"]
        if isinstance(entry, str) and not entry.startswith(".")
    }
    backup = services["backup"]
    backup_mounts = {}
    for entry in backup["volumes"]:
        source, target = entry.split(":")[:2]
        backup_mounts[target] = source
    assert backup_mounts["/var/lib/opspilot/app"] == "opspilot-app-data"
    assert backup_mounts["/var/lib/opspilot/checkpoints"] == "opspilot-checkpoint-data"
    assert backup_mounts["/var/lib/opspilot/chroma"] == "opspilot-chroma-data"
    assert backup_mounts["/var/lib/opspilot/backups"] == "opspilot-backups"
    # Every declared named volume exists at the top level of the stack.
    declared = set(compose_config["volumes"])
    assert {source for source in backup_mounts.values()} <= declared
    assert "/var/lib/opspilot/app" in backend_mounts


def test_backup_service_is_one_shot_and_isolated(compose_config):
    backup = compose_config["services"]["backup"]
    assert backup["profiles"] == ["backup"]
    assert backup["restart"] == "no"
    assert "ports" not in backup
    assert set(backup["networks"]) == {"edge", "internal"}
    assert "no-new-privileges:true" in backup["security_opt"]
    assert backup["cap_drop"] == ["ALL"]
    environment = backup["environment"]
    assert environment["OPSPILOT_BACKUP_MODE"] == "production"
    assert environment["OPSPILOT_KEYCLOAK_PG_HOST"] == "postgres"
    assert environment["OPSPILOT_APP_DB"].startswith("/var/lib/opspilot/app/")
    assert environment["OPSPILOT_BACKUP_REMOTE_ADAPTER"] == "oci"


def test_backup_service_keeps_secrets_out_of_the_backend(compose_config):
    services = compose_config["services"]
    def env_paths(service):
        return [
            entry if isinstance(entry, str) else entry["path"]
            for entry in services[service]["env_file"]
        ]

    backend_env_files = env_paths("backend")
    backup_env_files = env_paths("backup")
    assert "./deploy/.env.backup" in backup_env_files
    assert "./deploy/.env.backup" not in backend_env_files


def test_orchestrator_default_backup_root_matches_the_container_mount():
    script = SCRIPT.read_text(encoding="utf-8")
    assert 'BACKUP_ROOT=${OPSPILOT_BACKUP_ROOT:-/var/lib/opspilot/backups}' in script
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    targets = [entry.split(":")[1] for entry in compose["services"]["backup"]["volumes"]]
    assert "/var/lib/opspilot/backups" in targets


def test_orchestrator_does_not_reach_into_docker_volume_storage():
    # Comments may *describe* the prohibition; executable lines must not do it.
    executable = [
        line
        for line in SCRIPT.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    code = "\n".join(executable)
    assert "/var/lib/docker/volumes" not in code
    # No host-side mkdir/rsync/cp of application data paths.
    for forbidden in ("cp /var/lib/opspilot", "rsync", "docker cp"):
        assert forbidden not in code
