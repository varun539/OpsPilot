# OCI Object Storage Off-Site Backup

## Status: IMPLEMENTED IN CODE — NOT YET EXERCISED AGAINST OCI

The adapter, envelope encryption, upload verification, status reporting and
version-aware retention planning exist and are covered by offline tests with
fake clients. **No real off-site upload, Vault call or Object Storage deletion has
been performed.** Disaster recovery is **NOT** operational until a real upload
and a clean-environment restore have both succeeded.

Operational detail lives in [`backup-operations.md`](backup-operations.md); this
document covers the OCI-specific contract.

## 1. Bucket configuration (planning values, not provisioned)

- Bucket: `opspilot-backups-<environment>` (e.g. `opspilot-backups-production`).
- **Object versioning must be enabled.** Retention is version-aware and relies on
  it; the design explicitly does not assume that deleting an object name removes
  stored versions.
- Lifecycle rules may tier data (Standard → Archive) but must not expire objects
  the retention policy still considers recoverable.
- Server-side encryption at rest is expected in addition to the client-side
  envelope encryption described below.

## 2. IAM

Prefer **instance principals** on OCI compute. A dedicated user with static keys
is a documented fallback only.

Required permissions on the backup prefix:

- `OBJECT_INSPECT` / `OBJECT_READ` for listing and read-back verification
- `OBJECT_CREATE` / `OBJECT_OVERWRITE` for upload (create-only where possible)
- `OBJECT_DELETE` **only** if version-aware retention is enabled at execution time
- `OBJECT_VERSION_DELETE` for exact-version deletion
- Vault: `use keys` on the wrapping key (generate/unwrap DEK)

Credentials never belong in code, unit files or command-line arguments.

## 3. Encryption

Two layers, both mandatory for a scheduled run:

1. **Archive encryption** — the generation is packaged into a single
   AES-256-GCM archive (`backup --encrypt`). Missing/malformed key = failure, never
   an unencrypted artifact.
2. **Envelope metadata** — the remote receipt records `envelope_version`,
   `vault_key_ocid`, `key_version` and the **wrapped DEK** (ciphertext only),
   together with the ciphertext size and SHA-256.

The plaintext DEK exists only in memory. The receipt is not a status record: it
must retain the wrapped DEK, otherwise retention could never prove a generation
is recoverable, so it is written with a receipt-specific sanitizer while raw keys
are still stripped.

## 4. Upload and verification contract

`remote-upload-secure` only reports `REMOTE_VERIFIED` when **all** of these hold:

| Check | Failure result |
| --- | --- |
| upload call returns | `UPLOAD_FAILED` |
| remote size equals local size | `UPLOAD_FAILED` (metadata mismatch) |
| remote SHA-256 metadata equals local SHA-256 | `UPLOAD_FAILED` |
| full read-back download hashes to the local digest | `UPLOAD_FAILED` |
| receipt sidecar uploaded | generation stays incomplete for retention |

`remote-verify-secure` re-runs the read-back independently from the receipt and
downgrades the receipt to `REMOTE_VERIFICATION_FAILED` on mismatch.

Retries happen inside the adapter (bounded, with backoff). A failed upload never
deletes the previous off-site generation and never reports a scheduled success.

ETags and object metadata are **not** treated as full-object SHA-256 proof.

## 5. Version-aware remote retention

Target policy: **7 daily / 4 weekly / 3 monthly** verified generations, grouped in
UTC; each bucket keeps its newest complete generation. A generation may satisfy
several buckets and is counted once.

Inventory uses `list_object_versions` with `opc-next-page` pagination. Each entry
is normalized to `{name, version_id, size, time_created, is_delete_marker,
is_latest}`; entries without a version id are dropped and a listing that cannot
complete raises instead of degrading to a partial inventory.

A generation is **complete** only when:

- the ciphertext object version exists (non-marker),
- the receipt sidecar version exists,
- the receipt has a wrapped DEK and a verified final status,
- the recorded ciphertext size matches the stored version.

Deletion is planned per **generation** and executed per **version id**:

```text
delete_object(namespace, bucket, object_name, version_id="<explicit id>")
```

Never by key alone. `OCIObjectStorageAdapter.delete()` (unversioned) raises; the
filesystem adapter refuses to model versions so a mock can never be mistaken for
a successful versioned deletion.

Absolute refusals: newest verified generation; the only recoverable generation;
incomplete generations; incomplete inventory; invalid receipts; unaccounted
components; any plan that would drop below `min_keep`.

Dry-run is the default, and a real deletion requires
`--apply --confirm-delete` **plus** `OPSPILOT_BACKUP_REMOTE_RETENTION_APPLY=1`.
An offline inventory (`--inventory-json`) can never authorize deletion.

## 6. Storage budget

`remote_storage_report` reports stored ciphertext per generation, version count
and versioned bytes, the estimated restore download volume and remaining budget
against configurable soft/hard limits.

- Incomplete multipart upload inventory is **not** measured (`null`), not guessed.
- If the inventory is unavailable the status is `unknown`, and no component may
  claim the budget is safe.
- Reaching the hard limit is reported as an alert condition; it never triggers
  deletion automatically.

## 7. Recovery from off-site storage (procedure, not yet rehearsed)

1. On a clean host, restore the backup env/key material out of band.
2. `remote-verify-secure` against the receipt, or download the ciphertext and
   compare SHA-256.
3. Decrypt: `python scripts/backup_restore.py decrypt --archive <ct> --output-dir <dir>`.
4. Verify: `python scripts/backup_restore.py verify --backup-dir <dir>`.
5. Restore into empty targets, then confirm application health and data.
6. Compare restored row counts/checksums with the manifest.

Space needed ≈ ciphertext + decrypted archive + extracted copy + working copy.

## 8. Runtime image

The `backup` Compose service (profile `backup`) builds
`backend/Dockerfile.backup` — a dedicated image, not the API image:

- **Python 3.13** (`python:3.13-slim-bookworm`, which currently resolves to
  3.13.18; the dependency set was resolved and validated on 3.13.8). This is
  evidence-backed:
  the OCI SDK publishes `Programming Language :: Python :: 3.10` through
  `3.13` classifiers, Oracle's "SDK for Python" support matrix stops at 3.13,
  and Oracle states that newer versions are not tested. Installing on 3.14 is
  therefore not a compatibility claim.
- **`requirements-backup-cloud.txt`** is installed into `/opt/venv` and is
  exactly pinned: `oci==2.194.0` and `cryptography==50.0.2` (inside the OCI
  SDK's own `cryptography < 51` requirement), plus the 22 transitive packages
  that resolution pulls in. The whole closure is pinned because the SDK's
  dependency ranges are otherwise largely unbounded; the set was re-installed
  from a clean Python 3.13.8 venv with `--only-binary=:all:` and checked with
  `pip check`.
- **`postgresql-client-16`** from PGDG, so `pg_dump`/`pg_restore` match the
  `postgres:16` server. The build asserts the client major version.
- Build-time import of `oci.object_storage.transfer.upload_manager`,
  `oci.auth.signers` and `oci.key_management` fails the image if the SDK is
  missing, and `backup_restore.py --help` runs in the build.
- No ports; `cap_drop: ALL`; uid/gid 10001. The API image stays on Python 3.14
  without `oci`.

The image has been built on linux/amd64 (851 MiB) and smoke-tested offline with
`--network none`, no mounts and no secrets: Python 3.13.18, `oci 2.194.0`,
`cryptography 50.0.2`, the four SDK imports the backup stages use,
`pg_dump`/`pg_restore` 16.16 reporting major 16, `pip check` clean, and
uid/gid 10001 with no `.oci` config or key material in the image.

ARM64: `oci` is a `py3-none-any` wheel and every compiled pin
(`cryptography`, `cffi`, `python-pkcs11`, `crc32c`, `aiohttp`, `multidict`,
`yarl`, `frozenlist`, `propcache`) publishes an aarch64 cp313/abi3 wheel;
PGDG publishes `postgresql-client-16` 16.16 for arm64 and the base image
publishes linux/arm64. No ARM64 build has run yet.

## 9. Remaining blockers

- Real upload, multipart completion and read-back against a bucket.
- Real Vault key generation/unwrap and IAM policy validation.
- Version-aware retention exercised against a **test** bucket.
- External alert delivery (journald is the only channel today).
- Real timer execution and missed-run behaviour.
- Clean-host restore rehearsal.
- ARM64 image build confirmation (the amd64 image builds; wheels and packages
  for arm64 exist, but no arm64 build has run).
