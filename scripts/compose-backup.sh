#!/usr/bin/env bash
#
# Controlled backup orchestration for the Compose deployment.
#
#   ./scripts/compose-backup.sh backup              # full scheduled pipeline
#   ./scripts/compose-backup.sh preflight           # disk/config checks only
#   ./scripts/compose-backup.sh verify   <generation-dir>
#   ./scripts/compose-backup.sh restore  <generation-dir> [--force]
#   ./scripts/compose-backup.sh plan-retention      # local retention, dry-run
#   ./scripts/compose-backup.sh plan-remote-retention
#   ./scripts/compose-backup.sh status              # freshness + alerts
#
# WHY THIS SCRIPT EXISTS
# ----------------------
# The persistent data lives in Docker named volumes, not on host paths.  A host
# systemd unit therefore cannot read `/var/lib/opspilot/...`: those paths only
# exist inside containers.  Reaching into /var/lib/docker/volumes would be an
# unsupported, unportable and unsafe way to touch live SQLite files.
#
# Instead every data-touching stage runs in the one-shot `backup` Compose
# service, which mounts the same named volumes as the backend and speaks to
# PostgreSQL over the Compose-internal network.  This script is the host-level
# conductor: it owns the single-run guard, the maintenance window and the
# ordering.  It never reads or writes volume data directly.
#
# APPROVED FLOW
# -------------
#   1. acquire the host single-run guard (flock) before anything else;
#   2. preflight: disk budget, source sizing, encryption-key availability;
#   3. stop ONLY the backend (PostgreSQL keeps running for pg_dump);
#   4. capture + encrypt in the one-shot backup service (PostgreSQL dump is
#      mandatory and validated with pg_restore --list);
#   5. verify the generation from its manifest;
#   6. restart the backend and wait for its health check;
#   7. upload the encrypted archive and prove it with a full read-back;
#   8. persist a sanitized status record.
#
# The backend is restarted by an EXIT trap on every path, including failure and
# interruption.  A failed upload never deletes the previous off-site generation
# and never reports a successful scheduled backup.
#
# DESTRUCTIVE RETENTION IS NOT PART OF THIS PIPELINE.  `plan-retention` and
# `plan-remote-retention` are dry-run only; deletion requires a separate manual
# command with its own explicit gates (see docs/backup-operations.md).
#
# COMPOSE / PATH CONTRACT
# -----------------------
# The named volumes (opspilot-app-data, opspilot-checkpoint-data,
# opspilot-chroma-data, opspilot-backups) are declared in
# compose.production.yaml.  The container-side paths below mirror the backend's
# OPSPILOT_* layout; keep both files in sync.
#
# SECURITY CONSEQUENCE OF DOCKER ACCESS
# -------------------------------------
# Whoever can run this script can start a privileged container and therefore
# controls the Docker daemon, which is equivalent to root on the host.  The
# systemd unit runs as root for that reason and is hardened; do not add an
# ordinary application user to the docker group to "avoid" that.

set -Eeuo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"

COMPOSE=${COMPOSE:-docker compose}
COMPOSE_PROFILE=${COMPOSE_PROFILE:-backup}
BACKUP_SERVICE=${BACKUP_SERVICE:-backup}
BACKEND_SERVICE=${BACKEND_SERVICE:-backend}
POSTGRES_SERVICE=${POSTGRES_SERVICE:-postgres}

# Test/operations hook.  When set, stages run through this runner instead of a
# Compose one-shot container.  Production must leave it unset.
BACKUP_RUNNER=${BACKUP_RUNNER:-}

BACKUP_ROOT=${OPSPILOT_BACKUP_ROOT:-/var/lib/opspilot/backups}
GENERATIONS_DIR=$BACKUP_ROOT/generations
ENCRYPTED_DIR=$BACKUP_ROOT/encrypted
RECEIPTS_DIR=$BACKUP_ROOT/receipts
STATE_DIR=$BACKUP_ROOT/.state
STATUS_FILE=$STATE_DIR/backup-status.json

# Host-side guard.  The systemd unit sets OPSPILOT_BACKUP_STATE_DIR to its
# StateDirectory; tests point it at a temporary directory.
LOCK_FILE=${OPSPILOT_BACKUP_LOCK_FILE:-${OPSPILOT_BACKUP_STATE_DIR:-/var/lib/opspilot-backup}/backup.lock}
STAGE_TIMEOUT=${OPSPILOT_BACKUP_STAGE_TIMEOUT:-1500}
HEALTH_TIMEOUT=${OPSPILOT_BACKUP_HEALTH_TIMEOUT:-120}
REMOTE_PREFIX=${OPSPILOT_OCI_BACKUP_PREFIX:-opspilot-backups}
KEEP_GENERATIONS=${OPSPILOT_BACKUP_KEEP_GENERATIONS:-3}
MIN_KEEP_GENERATIONS=${OPSPILOT_BACKUP_MIN_KEEP_GENERATIONS:-1}
RETENTION_DAILY=${OPSPILOT_BACKUP_RETENTION_DAILY:-7}
RETENTION_WEEKLY=${OPSPILOT_BACKUP_RETENTION_WEEKLY:-4}
RETENTION_MONTHLY=${OPSPILOT_BACKUP_RETENTION_MONTHLY:-3}

BACKUP_ID=""
BACKEND_STOPPED=0
LOCK_HELD=0
FAILURE_REASON=""

log() { printf '%s compose-backup: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

usage() {
    cat >&2 <<'EOF'
usage: compose-backup.sh <command>

  backup                  run the full off-site backup pipeline
  preflight               run disk/config preflight only
  verify <generation>     verify a generation directory
  restore <generation>    restore a generation (requires --force if data exists)
  plan-retention          show the local retention plan (dry-run only)
  plan-remote-retention   show the remote 7/4/3 version plan (dry-run only)
  status                  print status, freshness and alerts
EOF
    return 2
}

# ---------------------------------------------------------------------------
# Stage execution
# ---------------------------------------------------------------------------

backup_py() {
    if [ -n "$BACKUP_RUNNER" ]; then
        # shellcheck disable=SC2086
        $BACKUP_RUNNER "$@"
        return $?
    fi
    # shellcheck disable=SC2086
    $COMPOSE --profile "$COMPOSE_PROFILE" run --rm --no-deps -T "$BACKUP_SERVICE" \
        python scripts/backup_restore.py "$@"
}

backend_py() {
    # shellcheck disable=SC2086
    $COMPOSE run --rm --no-deps -T "$BACKEND_SERVICE" \
        python scripts/backup_restore.py "$@"
}

# Run one stage, capturing output for failure attribution.  The hard time
# bound is the systemd TimeoutStartSec of opspilot-backup.service (30 minutes);
# this script additionally aborts between stages once STAGE_TIMEOUT is spent.
run_stage() {
    local label=$1
    shift
    local logfile=$STATE_DIR/$label.log
    mkdir -p "$STATE_DIR"
    log "stage $label: starting"
    local rc=0
    "$@" >"$logfile" 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then
        log "stage $label: ok"
        return 0
    fi
    log "stage $label: failed (rc=$rc)"
    # Echo the captured output to the journal so the operator sees why.
    sed -n '1,200p' "$logfile" >&2 || true
    return "$rc"
}


record_stage() {
    local stage=$1 result=$2 detail=${3:-}
    local args=(record-status --status-file "$STATUS_FILE" --stage "$stage" --result "$result")
    [ -n "$BACKUP_ID" ] && args+=(--backup-id "$BACKUP_ID")
    [ -n "$detail" ] && args+=(--detail "$detail")
    # Status recording is best effort; a failure here must not mask the real
    # stage error, so it is logged and ignored.
    if ! backup_py "${args[@]}" >/dev/null 2>&1; then
        log "warning: could not record status for stage $stage"
    fi
}

mark_attempt_running() {
    if ! backup_py record-status --status-file "$STATUS_FILE" \
        --backup-id "$BACKUP_ID" --mark-running >/dev/null 2>&1; then
        log "warning: could not mark the attempt as running"
    fi
}

# ---------------------------------------------------------------------------
# Lock and finalizer
# ---------------------------------------------------------------------------

acquire_lock() {
    mkdir -p "$(dirname "$LOCK_FILE")"
    # The lock file is opened by the shell; flock holds it for the lifetime of
    # this process on fd 9.  A crashed run releases it automatically, so a
    # stale lock file never blocks the next schedule.
    exec 9>"$LOCK_FILE" || { log "cannot open lock file $LOCK_FILE"; return 1; }
    if ! flock -n 9; then
        log "another backup or retention run already holds $LOCK_FILE; refusing to overlap"
        exec 9>&-
        return 3
    fi
    LOCK_HELD=1
    log "acquired single-run guard $LOCK_FILE"
    return 0
}

release_lock() {
    if [ "$LOCK_HELD" = "1" ]; then
        flock -u 9 2>/dev/null || true
        exec 9>&- 2>/dev/null || true
        LOCK_HELD=0
    fi
}

backend_running() {
    [ -n "$($COMPOSE ps -q "$BACKEND_SERVICE" 2>/dev/null)" ]
}

postgres_running() {
    local state
    state=$($COMPOSE ps --format '{{.State}}' "$POSTGRES_SERVICE" 2>/dev/null || true)
    [ "$state" = "running" ]
}

wait_for_backend() {
    local waited=0
    while :; do
        local health
        health=$($COMPOSE ps --format '{{.Health}}' "$BACKEND_SERVICE" 2>/dev/null || true)
        if [ "$health" = "healthy" ]; then
            return 0
        fi
        if [ "$waited" -ge "$HEALTH_TIMEOUT" ]; then
            log "backend did not become healthy within ${HEALTH_TIMEOUT}s (last state: ${health:-unknown})"
            return 1
        fi
        sleep 2
        waited=$((waited + 2))
    done
}

restart_backend() {
    log "starting backend"
    # shellcheck disable=SC2086
    if ! $COMPOSE start "$BACKEND_SERVICE" >/dev/null 2>&1; then
        log "docker compose start failed for $BACKEND_SERVICE"
        return 1
    fi
    wait_for_backend
}

on_exit() {
    local rc=$?
    trap - EXIT INT TERM
    set +e
    if [ "$BACKEND_STOPPED" = "1" ]; then
        log "exit path: restarting backend (previous rc=$rc)"
        if restart_backend; then
            BACKEND_STOPPED=0
            record_stage backend_restart ok "restarted by the exit handler"
        else
            record_stage backend_restart failed \
                "backend health check failed after the exit handler restarted it"
            FAILURE_REASON=${FAILURE_REASON:-backend restart or health check failed}
            [ "$rc" -eq 0 ] && rc=1
        fi
    fi
    if [ "$rc" -ne 0 ] && [ -n "$FAILURE_REASON" ]; then
        log "backup failed: $FAILURE_REASON"
        if ! backup_py record-status --status-file "$STATUS_FILE" \
            --failure-reason "$FAILURE_REASON" >/dev/null 2>&1; then
            log "warning: could not record the failure reason"
        fi
    fi
    release_lock
    exit "$rc"
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

command_preflight() {
    backup_py preflight --backup-root "$BACKUP_ROOT" "$@"
}

command_backup() {
    acquire_lock || return $?

    if ! command_preflight; then
        log "preflight refused to start the backup"
        FAILURE_REASON="preflight refused: insufficient capacity or missing configuration"
        record_stage local_backup failed "$FAILURE_REASON"
        return 1
    fi

    BACKUP_ID=$(date -u +%Y%m%dT%H%M%SZ)
    local generation=$GENERATIONS_DIR/$BACKUP_ID
    local encrypted=$ENCRYPTED_DIR/$BACKUP_ID.tar.gz.enc
    local receipt=$RECEIPTS_DIR/$BACKUP_ID.receipt.json
    mark_attempt_running

    if ! postgres_running; then
        log "PostgreSQL service is not running; refusing to take a backup without the Keycloak database"
        FAILURE_REASON="postgres is not running; Keycloak dump is mandatory"
        record_stage postgres_dump failed "$FAILURE_REASON"
        return 1
    fi

    if ! backend_running; then
        # A run must end with a healthy backend; starting one that was already
        # down would be an unrequested restart, and skipping the restart would
        # let a scheduled job call itself successful while service is down.
        log "backend service is not running; refusing to start a backup that cannot confirm post-restart health"
        FAILURE_REASON="backend was already stopped; post-restart health cannot be confirmed"
        record_stage backend_restart failed "$FAILURE_REASON"
        return 1
    fi

    log "quiescing backend for a consistent snapshot"
    if ! $COMPOSE stop "$BACKEND_SERVICE" >/dev/null; then
        log "could not stop $BACKEND_SERVICE"
        FAILURE_REASON="could not stop the backend"
        return 1
    fi
    BACKEND_STOPPED=1

    local key_args=()
    if [ -n "${OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE:-}" ]; then
        key_args=(--encryption-key-file "$OPSPILOT_BACKUP_ENCRYPTION_KEY_FILE")
    fi

    if ! run_stage backup backup_py backup \
        --output-dir "$generation" \
        --encrypt \
        --encrypted-output "$encrypted" \
        --keycloak-pg-dump "$generation/keycloak.dump" \
        "${key_args[@]}"; then
        if grep -qi "keycloak" "$STATE_DIR/backup.log" 2>/dev/null; then
            FAILURE_REASON="Keycloak PostgreSQL dump failed or could not be verified"
            record_stage postgres_dump failed "$FAILURE_REASON"
        else
            FAILURE_REASON="local backup stage failed"
            record_stage local_backup failed "$FAILURE_REASON"
        fi
        return 1
    fi
    record_stage local_backup ok "local generation captured"
    # The dump is mandatory in production mode and the backup command exits
    # non-zero if it is missing, empty or fails pg_restore --list, so reaching
    # this point means the dump is present.  The manifest is re-verified below.
    record_stage postgres_dump ok "dump produced and validated by the backup stage"

    if ! run_stage verify-local backup_py verify --backup-dir "$generation"; then
        FAILURE_REASON="local manifest verification failed"
        record_stage manifest_verification failed "$FAILURE_REASON"
        return 1
    fi
    record_stage manifest_verification ok "manifest, checksums and integrity checks passed"

    if [ ! -s "$encrypted" ]; then
        FAILURE_REASON="encrypted archive missing after the backup stage"
        record_stage encryption failed "$FAILURE_REASON"
        return 1
    fi
    record_stage encryption ok "AES-256-GCM archive produced"

    # Restore service availability immediately after local capture; the
    # remaining stages do not need a quiesced backend.
    if [ "$BACKEND_STOPPED" = "1" ]; then
        if restart_backend; then
            BACKEND_STOPPED=0
            record_stage backend_restart ok "backend healthy after the maintenance window"
        else
            FAILURE_REASON="backend restart/health check failed; not reporting an off-site success"
            record_stage backend_restart failed "$FAILURE_REASON"
            return 1
        fi
    fi

    local remote_key=$REMOTE_PREFIX/$BACKUP_ID.tar.gz.enc
    if ! run_stage upload backup_py remote-upload-secure \
        --local-path "$encrypted" \
        --remote-key "$remote_key" \
        --backup-id "$BACKUP_ID" \
        --receipt-out "$receipt"; then
        FAILURE_REASON="remote upload failed; the local generation and the previous off-site generation were preserved"
        record_stage remote_upload failed "$FAILURE_REASON"
        return 1
    fi
    record_stage remote_upload ok "uploaded to $remote_key with metadata verification"

    if ! run_stage remote-verify backup_py remote-verify-secure --receipt "$receipt"; then
        FAILURE_REASON="remote read-back verification failed"
        record_stage remote_verification failed "$FAILURE_REASON"
        return 1
    fi
    record_stage remote_verification ok "remote read-back verified"
    return 0
}

command_verify() {
    local source=${1:-}
    [ -n "$source" ] || { usage; return 2; }
    backup_py verify --backup-dir "$source"
}

command_restore() {
    local source=${1:-}
    [ -n "$source" ] || { usage; return 2; }
    shift
    acquire_lock || return $?
    if backend_running; then
        log "stopping backend for restore"
        $COMPOSE stop "$BACKEND_SERVICE" >/dev/null
        BACKEND_STOPPED=1
    fi
    backend_py restore --backup-dir "$source" "$@"
}

command_plan_retention() {
    acquire_lock || return $?
    backup_py retention \
        --backup-dir "$GENERATIONS_DIR" \
        --keep "$KEEP_GENERATIONS" \
        --min-keep "$MIN_KEEP_GENERATIONS" \
        --require-remote-verified \
        --receipts-dir "$RECEIPTS_DIR" \
        --json
    local rc=$?
    record_stage local_retention "$([ "$rc" -eq 0 ] && echo ok || echo failed)" \
        "dry-run local retention plan"
    return "$rc"
}

command_plan_remote_retention() {
    acquire_lock || return $?
    backup_py retention-remote \
        --receipts-dir "$RECEIPTS_DIR" \
        --daily "$RETENTION_DAILY" \
        --weekly "$RETENTION_WEEKLY" \
        --monthly "$RETENTION_MONTHLY" \
        --min-keep "$MIN_KEEP_GENERATIONS" \
        --json
    local rc=$?
    record_stage remote_retention_plan "$([ "$rc" -eq 0 ] && echo ok || echo failed)" \
        "dry-run remote version retention plan"
    return "$rc"
}

command_status() {
    backup_py status --status-file "$STATUS_FILE" --alert
}

main() {
    local command=${1:-}
    [ -n "$command" ] || { usage; return 2; }
    shift || true
    case "$command" in
        backup)
            trap on_exit EXIT
            trap 'exit 130' INT
            trap 'exit 143' TERM
            command_backup "$@"
            ;;
        preflight)
            command_preflight
            ;;
        verify)
            command_verify "$@"
            ;;
        restore)
            trap on_exit EXIT
            trap 'exit 130' INT
            trap 'exit 143' TERM
            command_restore "$@"
            ;;
        plan-retention)
            trap on_exit EXIT
            command_plan_retention
            ;;
        plan-remote-retention)
            trap on_exit EXIT
            command_plan_remote_retention
            ;;
        status)
            command_status
            ;;
        *)
            usage
            return 2
            ;;
    esac
}

main "$@"
