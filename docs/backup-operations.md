# Backup Operations Guide (Phase 29M.2.3.4)

Operational reference for the scheduled OpsPilot backup, retention and
monitoring pipeline.

> **Status of this phase.** The code, units and offline tests exist. The timers
> have **not** been enabled or started on any machine, **no** real OCI upload has
> been performed, **no** remote object version has been deleted, **no** clean-host
> restore rehearsal has been done and real scheduling reliability has **not** been
> demonstrated. See [Limitations](#13-limitations).

---

## 1. Why the architecture looks like this

Persistent data lives in **Docker named volumes**, not on host paths:

| Data | Named volume | Container path |
| --- | --- | --- |
| Application SQLite | `opspilot-app-data` | `/var/lib/opspilot/app/opspilot_app.sqlite` |
| Checkpoint SQLite | `opspilot-checkpoint-data` | `/var/lib/opspilot/checkpoints/opspilot_checkpoints.sqlite` |
| Per-tenant checkpoints | `opspilot-checkpoint-data` | `/var/lib/opspilot/checkpoints/<sha256>.sqlite` |
| ChromaDB | `opspilot-chroma-data` | `/var/lib/opspilot/chroma` |
| Backup staging | `opspilot-backups` | `/var/lib/opspilot/backups` |

Those container paths **do not exist on the host**. A host systemd unit cannot
`ReadWritePaths=/var/lib/opspilot/backups`, because the host never sees that
directory. Reaching into `/var/lib/docker/volumes` would be an unsupported and
unsafe way to touch live SQLite files, so it is not done anywhere.

Keycloak's PostgreSQL runs on the Compose **internal** network with no published
host port; it is reachable as `postgres:5432` from inside the stack only.

Therefore:

- a **host** orchestrator (`scripts/compose-backup.sh`) owns the lock, the
  maintenance window and the ordering;
- a **one-shot `backup` Compose service** mounts the real named volumes and does
  all data access, including `pg_dump` over the internal network.

```
systemd (host)  ->  scripts/compose-backup.sh  ->  docker compose --profile backup run --rm backup ...
                                                    (named volumes + internal network)
```

## 2. Approved execution flow

`./scripts/compose-backup.sh backup` performs, in order:

1. **Single-run guard** — `flock` on `$OPSPILOT_BACKUP_STATE_DIR/backup.lock`
   (`/var/lib/opspilot-backup/backup.lock` under systemd). Acquired *before*
   anything else; a second invocation exits `3` immediately.
2. **Preflight** — measures the real source footprint, computes staging +
   verification space, applies the disk thresholds and checks that an encryption
   key is usable. Refusal exits non-zero **without touching the backend**.
3. **Preconditions** — refuses to start if the `postgres` service is not running
   (the dump is mandatory and never silently skipped), and refuses to start if
   the backend is not running: a run must end with a healthy backend, and
   restarting an already-down stack to then call the backup a success would be
   both unrequested and misleading.
4. **Quiesce** — `docker compose stop backend` (only the backend).
5. **Capture + encrypt** in the one-shot service: SQLite backup API for both
   application databases and per-tenant checkpoints, Chroma copy, `pg_dump`
   validated with `pg_restore --list`, manifest with SHA-256 per component, then
   AES-256-GCM archive of the generation.
6. **Local verification** — re-reads the manifest, re-checks checksums, sizes and
   `PRAGMA integrity_check`.
7. **Restart** — `docker compose start backend` and wait for `healthy`. A run that
   cannot restore service is a failure, even if the artifact is fine.
8. **Upload + proof** — uploads the encrypted archive, verifies remote metadata
   (size + SHA-256), performs a **full read-back hash**, publishes a receipt
   sidecar, and only then records remote success.
9. **Status** — a sanitized record is written after every attempt.

The backend is restarted by an `EXIT` trap on **every** path: success, failure,
timeout and interruption. The original error is never swallowed; a restart
failure is recorded separately and forces a non-zero exit.

**Retention is not part of this pipeline.** It never runs as a side effect of a
successful backup.

### Success requires all of

1. all local components captured;
2. PostgreSQL dump valid;
3. manifest verification passed;
4. encryption succeeded;
5. upload succeeded;
6. configured remote verification succeeded;
7. backend restarted and healthy.

Any failure → local generation kept, previous off-site generation kept, failure
status written, non-zero exit, alert condition, no retention, no off-site success.

## 3. Commands

```bash
# full pipeline (what the timer runs)
./scripts/compose-backup.sh backup

# preflight only (no maintenance window)
./scripts/compose-backup.sh preflight

# status, freshness and alerts (exit 1 when not fresh)
./scripts/compose-backup.sh status

# local retention plan — dry-run, never deletes
./scripts/compose-backup.sh plan-retention

# remote 7/4/3 version plan — dry-run; requires OCI read access
./scripts/compose-backup.sh plan-remote-retention

# verification / restore of a generation path inside the backups volume
./scripts/compose-backup.sh verify   /var/lib/opspilot/backups/generations/<stamp>
./scripts/compose-backup.sh restore  /var/lib/opspilot/backups/generations/<stamp> [--force]
```

Exit codes: `0` success, `1` failure/refusal, `2` usage error or preflight
refusal, `3` another run holds the guard.

The Python entry point is `scripts/backup_restore.py`. Its subcommands are the
authoritative interface:

`backup`, `verify`, `restore`, `encrypt`, `decrypt`, `remote-upload`,
`remote-verify`, `remote-upload-secure`, `remote-verify-secure`, `retention`,
`retention-remote`, `status`, `record-status`, `preflight`.

There is no `upload-object`/`delete-now` style command; nothing destructive is
exposed as a convenience.

The scheduled stage runs in the dedicated `backup` service
(`backend/Dockerfile.backup`): Python 3.13, the exactly pinned
`requirements-backup-cloud.txt` (`oci==2.194.0`, `cryptography==50.0.2` and
their pinned closure) and PostgreSQL 16 client tools. Python 3.13 is the
highest version the OCI SDK declares support for; 3.14 is not advertised. The
public API image does not install the cloud SDK. See
[`oci-offsite-storage.md`](oci-offsite-storage.md) §8.

## 4. systemd units

| Unit | Purpose |
| --- | --- |
| `opspilot-backup.service` | runs `compose-backup.sh backup` |
| `opspilot-backup.timer` | daily at **02:00 UTC**, `Persistent=true` |
| `opspilot-backup-retention.service` | runs `compose-backup.sh plan-retention` (dry-run) |
| `opspilot-backup-retention.timer` | daily at **04:00 UTC** |
| `opspilot-backup-alert.service` | runs `compose-backup.sh status`; `OnFailure=` target of the backup unit |
| `opspilot-backup-alert.timer` | hourly freshness / missed-schedule watchdog |

### Schedule and timezone

`OnCalendar=*-*-* 02:00:00 UTC` — the zone is explicit, so the schedule does not
follow the host timezone. `RandomizedDelaySec=300` spreads load without breaking
the daily cadence; `Persistent=true` catches up once after downtime.

To change the window, use a drop-in rather than editing a package file:

```bash
sudo systemctl edit opspilot-backup.timer     # add [Timer] OnCalendar=...
sudo systemctl daemon-reload
```

### Single-run protection

Two layers, each authoritative for its scope:

- **host layer**: `flock` on `/var/lib/opspilot-backup/backup.lock`, held for the
  whole orchestration (including the backend restart). Manual runs and timer runs
  use the same lock. `flock` is released by the kernel on crash, so a stale lock
  file never blocks the next run.
- **generation layer**: `BackupLock` on
  `/var/lib/opspilot/backups/generations/.opspilot-backup.lock` inside the
  backups volume, so two `backup` stages cannot overlap even if started by hand.
  A lock owned by another process is never removed by a non-owner.

`systemd` also refuses to start `opspilot-backup.service` while it is already
active (`Type=oneshot`, no queueing), and the retention unit uses the same host
lock.

### Hardening and the Docker security consequence

The units run as `root` with `NoNewPrivileges`, `PrivateTmp`, `PrivateDevices`,
`ProtectSystem=strict`, `ProtectHome`, `ProtectKernel*`, `ProtectControlGroups`,
`RestrictSUIDSGID`, `RestrictRealtime`, `LockPersonality`, an empty
`CapabilityBoundingSet`, `UMask=0077`, and a single writable path
(`/var/lib/opspilot-backup`, the `StateDirectory`).

**Permission to control the Docker daemon is effectively privileged host access.**
That is why the service runs as root and is hardened, instead of adding an
application user to the `docker` group. Do not "fix" the security model by
granting an unprivileged account docker access.

No unit declares a container path as writable, and no unit contains a secret.

## 5. Secrets and permissions

| File | Content | Permissions |
| --- | --- | --- |
| `deploy/.env.backup` | Keycloak PG password, backup key, OCI/Vault settings | `0600`, git-ignored |
| `deploy/.env.keycloak` | Keycloak/PostgreSQL identity secrets | `0600`, git-ignored |
| `/etc/opspilot/backup.env` | non-secret operator overrides only | `0644` acceptable |

`deploy/.env.backup` is read **only** by the `backup` service; the backend never
loads it, so the application still cannot read the database password or the
backup key. Values never appear in unit files or on command lines.

Generate a key:

```bash
python -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"
```

If a key **file** is used instead, `_validate_key_file_permissions` rejects
anything group- or world-readable (`0o600` or stricter). A malformed or missing
key fails the run closed; it never produces an unencrypted artifact.

## 6. Local retention

Source of truth is the **manifest** written by the backup stage. Directory names
are never parsed as epoch timestamps.

- retain the newest **3** verified generations (`--keep`, default 3);
- `--min-keep` (default 1) is a hard floor and is rejected if below 1;
- incomplete/corrupt generations are excluded from being recovery points and are
  never deleted by default;
- symlinked or out-of-root generation directories are ignored;
- the newest verified generation is **always** retained;
- `--require-remote-verified` additionally refuses to delete a generation whose
  off-site receipt is not verified;
- sizes and ages are reported for every candidate.

Dry-run is the default. `--apply` additionally requires
`OPSPILOT_BACKUP_LOCAL_RETENTION_APPLY=1`. No unit passes `--apply`.

## 7. Remote (version-aware) retention

Policy target: **7 daily / 4 weekly / 3 monthly** verified generations. Buckets
are computed in UTC: for each retained day/week/month the **newest complete**
generation is kept. One generation may satisfy several buckets; it is still
counted once.

Object versioning means deleting an object *name* leaves historical versions and
a delete marker behind, so deletion is always addressed by **explicit version
id**, never by key alone.

Safety rules enforced in code:

- never delete the newest verified generation;
- never delete the only recoverable generation;
- never delete an incomplete generation (missing ciphertext, missing receipt
  sidecar, missing wrapped DEK, unverified receipt);
- never delete when the version listing could not be fully paginated;
- never delete when receipts are invalid;
- never delete before the remaining recoverable count is recomputed;
- delete markers are distinguished from live versions and are only removed as
  part of a fully accounted generation purge.

Dry-run is the default. A real deletion needs **both**
`--apply --confirm-delete` **and** `OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY=1`,
and is refused outright when the inventory came from an offline JSON file.

### Procedure (not yet validated against a bucket)

```bash
# 1. plan (read-only)
./scripts/compose-backup.sh plan-remote-retention

# 2. review keep/delete lists and every refusal reason

# 3. only after validation against a test bucket, with both gates set:
OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY=1 \
  docker compose --profile backup run --rm --no-deps backup \
  python scripts/backup_restore.py retention-remote \
    --receipts-dir /var/lib/opspilot/backups/receipts \
    --apply --confirm-delete
```

## 8. Storage thresholds

Local, evaluated before any maintenance window:

- measure the real source bytes (application DB, checkpoints, Chroma);
- estimate the archive as source × 1.02 + 1 MiB (incompressible ciphertext — the
  old assumed 70% compression is **not** used);
- reserve one extra archive-sized copy for post-encryption verification;
- warning at **70%** used, critical at **85%**;
- keep at least **20%** free where feasible;
- at/over critical, or if staging would not fit, **refuse to start** and report
  the exact numbers.

Low disk never triggers retention deletion. Remote budget is reported as
`unknown` when the inventory cannot be measured, so the system never claims the
budget is safe on a guess. ETags/object metadata are not treated as full-object
SHA-256 proof.

Restore space (documented, not executed): ciphertext download + decrypted archive
+ extracted copy + working copy ≈ 4× ciphertext for a full rehearsal.

## 9. Monitoring and alerts

Status file (inside the backups volume):
`/var/lib/opspilot/backups/.state/backup-status.json` (mode `0640`), written
after every attempt and sanitized recursively — no password, token, key, raw DEK
or wrapped DEK ever reaches it.

Recorded: `last_attempted_backup_at`, `last_local_complete_backup_at`,
`last_encrypted_backup_at`, `last_verified_offsite_backup_at`,
`last_verified_generation_id`, per-stage `ok/failed/skipped/pending`,
`backend_restart_failed`, `failure_reason`.

```bash
./scripts/compose-backup.sh status          # JSON + freshness; exit 1 when stale
docker compose --profile backup run --rm --no-deps backup \
  python scripts/backup_restore.py status --status-file \
  /var/lib/opspilot/backups/.state/backup-status.json --alert
```

Alert conditions: local backup failure, PostgreSQL dump failure, encryption
failure, Vault/KMS unavailability, upload failure, remote metadata/checksum
mismatch, read-back failure, missed schedule, stale verified off-site generation,
low disk (warning/critical), insufficient temporary space, retention protection,
failed remote inventory/pagination, backend restart/health failure, timer not
running.

Notification channel is **journald/systemd**: a failed unit is visible through
`systemctl --failed` and `journalctl -u opspilot-backup.service`. Repeats are
de-duplicated with a cooldown stored in the status record. No external webhook is
configured.

### Freshness semantics

*A local success never resets off-site freshness.* `last_verified_offsite_backup_at`
only advances when the remote read-back verification stage succeeds. Freshness
defaults to 24h (`OPSPILOT_BACKUP_FRESHNESS_HOURS`; the alert unit uses 26h to
allow schedule jitter).

## 10. Recovery after a failed upload

1. Read `status` — `remote_upload` failure with `last_local_complete_backup_at`
   set means the generation is intact locally.
2. Keep the artifact: nothing is deleted automatically on failure, and the
   previous off-site generation is untouched.
3. Fix the cause (credentials, network, bucket policy).
4. Re-upload manually with the same backup id so the receipt matches the
   generation:
   ```bash
   docker compose --profile backup run --rm --no-deps backup \
     python scripts/backup_restore.py remote-upload-secure \
       --local-path /var/lib/opspilot/backups/encrypted/<stamp>.tar.gz.enc \
       --remote-key opspilot-backups/<stamp>.tar.gz.enc \
       --backup-id <stamp> \
       --receipt-out /var/lib/opspilot/backups/receipts/<stamp>.receipt.json
   ```
5. Re-verify, then let the next scheduled run continue normally.

Do not overwrite another generation and do not delete the previous successful
remote generation to "make room".

## 11. Verification checklist per deployment

```bash
bash -n scripts/compose-backup.sh
python -m py_compile scripts/backup_restore.py
python -m pytest tests/test_backup_scheduling.py tests/test_backup_retention.py \
                tests/test_backup_monitoring.py -q
systemd-analyze verify deploy/opspilot-backup*.service deploy/opspilot-backup*.timer
```

Then, and only then, enable the timers:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now opspilot-backup.timer
sudo systemctl enable --now opspilot-backup-retention.timer
sudo systemctl enable --now opspilot-backup-alert.timer
systemctl list-timers 'opspilot-*'
```

## 12. Unit and path reference

| Path | Meaning |
| --- | --- |
| `/var/lib/opspilot-backup/backup.lock` | host single-run guard |
| `/var/lib/opspilot-backup/backup.log` | captured output of the capture stage |
| `/var/lib/opspilot/backups/generations/<stamp>/` | local generation |
| `/var/lib/opspilot/backups/encrypted/<stamp>.tar.gz.enc` | encrypted archive |
| `/var/lib/opspilot/backups/receipts/<stamp>.receipt.json` | upload receipt |
| `/var/lib/opspilot/backups/.state/backup-status.json` | sanitized status |

## 13. Limitations

- No real OCI upload, Vault unwrap, IAM check or multipart verification has been
  performed.
- Version-aware retention has not run against a real (or test) bucket; only
  mocked SDK clients were used.
- Timers have not been enabled or started, so real scheduling reliability is
  unproven (missed-run recovery, DST-free UTC behavior in practice).
- No clean-host restore rehearsal; restore space numbers are estimates.
- No external alert delivery is configured — journald only.
- The backup image is defined and its dependency set was validated on Python
  3.13 (wheels only), but the image itself has not been built. ARM64 package /
  wheel availability is documented, not build-tested.
- The Keycloak PostgreSQL dump path has not been exercised against a real
  PostgreSQL instance from the backup container.
