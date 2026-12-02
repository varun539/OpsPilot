# OPSPILOT — PHASE 28.3
## Staging Reliability, Environment Consistency & Recovery Validation Report

**Date:** 2026-12-01
**Branch:** phase26-tenant-database
**HEAD before/after:** d8e47ec (Merge pull request #5 from varun539/phase26-tenant-identity)
**Git status:** dirty working tree preserved; no commits, pushes, merges, rebases, or destructive git commands performed.
**Final decision:** STAGING RECOVERY VALIDATED WITH LIMITATIONS

---

## 1. Git status and HEAD

- HEAD: `d8e47ec03395c7d9e4af0b181d1706b8418bfe00` (unchanged before/after).
- Branch: `phase26-tenant-database`.
- Working tree remains dirty (all pre-existing uncommitted changes preserved; no source changes lost).
- No staging, commit, push, merge, rebase, or destructive git command executed.

---

## 2. Three failure diagnoses and fixes

### Failure 1 — `tests/test_api_dashboard.py::test_dashboard_requires_authentication`
- **Actual failure:** `TenantRegistryUnavailableError: tenant registry is missing the required tenants table` raised during `create_app()` (orchestration service startup validation). The fresh/empty DB created by `IncidentService` has no `tenants` table, so the new fail-closed tenant-registry validation prevented application startup and the test could never reach the 401 assertion.
- **Classification:** Test interaction with the new tenant-registry fail-closed contract (production wiring is intentional).
- **Tenant/security impact:** None. Fail-closed startup is the desired production behavior.
- **Minimal remediation:** Updated the test to provision a migrated tenant database (via `provision_tenant_database`) so application startup succeeds while still asserting unauthenticated `/api/v1/dashboard/stats` returns 401. No assertion removed.
- **Result:** PASS.

### Failure 2 — `tests/test_incident_tenant_creation.py::test_schema_not_ready_api_error_is_sanitized`
- **Actual failure:** Same root cause as Failure 1 — `TenantRegistryUnavailableError` at startup for a v0 (unmigrated) database, so the HTTP 503 path was never exercised.
- **Classification:** Test interaction with the new tenant-registry contract.
- **Tenant/security impact:** None. The 503 schema-not-ready path remains enforced at request time by `ensure_tenant_schema_ready`.
- **Minimal remediation:** Updated the test fixture to create a database whose `tenants` table is structurally valid (so startup succeeds) but whose v1 migration is not applied (no `schema_migrations`, no `tenant_id` column, no FK/triggers), preserving the 503 assertion. The service-level 503 behavior continues to be covered by `test_v0_database_is_not_ready_and_stays_v0`.
- **Result:** PASS.

### Failure 3 — `tests/test_semantic_search.py::test_real_model_search`
- **Actual failure:** `ModelLoadError: ... does not appear to have a file named pytorch_model.bin or model.safetensors` because the cached `sentence-transformers/all-MiniLM-L6-v2` snapshot contains only a broken `model.safetensors` symlink (target blob missing).
- **Classification:** Environment configuration issue (incomplete local model cache), not an application defect.
- **Tenant/security impact:** None.
- **Minimal remediation:** Tightened `HAS_MODEL_CACHE` to also verify a non-empty `model.safetensors` file exists, so the test skips (as designed) instead of erroring when weights are absent. No external download performed; no LLM provider contacted.
- **Result:** SKIPPED (environment limitation). Documented under Remaining operator actions.

---

## 3. Actual ChromaDB telemetry configuration inside the container

- Running staging backend container `opspilot-staging-backend-1` (ID `3b226c52975a...`):
  - `ANONYMIZED_TELEMETRY` is **not set** in the running container environment (`None`).
  - No `sitecustomize.py` is present in the image.
  - ChromaDB version: 1.5.9; `PersistentClient` initializes successfully.
- **Fix applied (staging only, production unchanged):**
  - Added `ANONYMIZED_TELEMETRY: "False"` to the backend `environment` block in `compose.staging.yaml`.
  - Added `ANONYMIZED_TELEMETRY=False` to `.env.staging`.
  - Production `compose.yaml` and production env were not modified.
- **Verification:** A disposable one-off container started from `opspilot-backend:local` with `ANONYMIZED_TELEMETRY=False` reported `env= False` and successfully created a `PersistentClient` + collection. The healthy staging container was not recreated or disrupted.

---

## 4. Backup consistency findings

- Backup tooling inspected: `scripts/backup_restore.py` (SQLite online backup API, ChromaDB directory copy, manifest, verify, restore-with-preservation) and `scripts/compose-backup.sh` (stops backend for quiescence, stages in backup volume, copies to host).
- The script explicitly requires the backend to be stopped for a consistent ChromaDB snapshot. Creating a new consistent backup against the live staging stack would disrupt the healthy backend; per safety constraints this was not done without operator approval.
- No pre-existing consistent staging backup was present.
- **Online (non-disruptive) verification performed:** Ran `backup_restore.py backup` against the live staging data into `/tmp/phase283-backup` inside the container (SQLite backup API is online-safe; staging ChromaDB is empty). Result: app DB integrity `ok` (217,088 bytes), checkpoint DB integrity `ok` (4,096 bytes), chroma 0 files, manifest written. `verify` returned OK.
- **Conclusion:** Backup tooling is functional and consistent for SQLite; ChromaDB consistency requires backend quiescence (documented). Operator approval is required before a live backup/restore rehearsal against the healthy staging stack.

---

## 5. Recovery environment volume inventory

Isolated recovery targets used (inside the container, separate from staging volumes — no staging volume mounted or modified):
- `/tmp/phase283-backup/` — consistent backup (app.sqlite, checkpoints.sqlite, chroma/, manifest.json)
- `/tmp/recovery-app.sqlite` — restored application database
- `/tmp/recovery-checkpoints.sqlite` — restored checkpoint database
- `/tmp/recovery-chroma/` — restored ChromaDB directory (empty)

No existing staging volume (`opspilot-staging-*`) was touched, renamed, or deleted.

---

## 6. Restore verification results

- Restore into `/tmp/recovery-*` via `backup_restore.py restore` completed successfully with integrity checks `ok`.
- Restored app DB tables: approvals, evidence, incident_events, incidents, investigations, resolutions, schema_migrations, tenant_retrieval_settings, tenants, tickets.
- Tenant registry rows: `staging-tenant-a (active)`, `staging-tenant-b (active)`, `staging-tenant-inactive (inactive)`.
- Integrity check: `ok`. Incidents: 0, investigations: 0 (matches staging state). Chroma: 0 files (matches staging state).

---

## 7. Restart and persistence results

Performed in the isolated recovery location (no disruption to staging):
- Wrote a synthetic investigation marker (`inv-persist-test`, tenant `staging-tenant-a`) and a synthetic checkpoint (`thread-persist-test`) into the restored databases.
- Reopened both databases: app integrity `ok`, investigation count 1, marker row present with correct tenant; checkpoint integrity `ok`, marker thread present.
- Persistence across reopen: **verified**.
- Cross-tenant and inactive-tenant access rejection: covered by existing suites (`test_tenant_e2e_isolation`, `test_agent_resume_tenant_ownership`, `test_production_registry_wiring`) — 309 passed in regression batch. No change observed.

---

## 8. Tenant isolation after recovery

- Restored tenant registry and lifecycle statuses preserved exactly (active/inactive).
- Tenant-scoped checkpoint and app DB isolation unchanged; cross-tenant resume rejected before saver access (verified by existing suites).
- No cross-tenant data leakage observed.

---

## 9. Exact test counts and commands

- `tests/test_api_dashboard.py::test_dashboard_requires_authentication` + `tests/test_incident_tenant_creation.py::test_schema_not_ready_api_error_is_sanitized` + `tests/test_semantic_search.py::test_real_model_search`:
  - Command: `python -m pytest tests/test_api_dashboard.py::test_dashboard_requires_authentication tests/test_incident_tenant_creation.py::test_schema_not_ready_api_error_is_sanitized tests/test_semantic_search.py::test_real_model_search -q`
  - Result: **2 passed, 1 skipped**.
- Regression batch:
  - Command: `python -m pytest tests/test_tenant_checkpoint_factory.py tests/test_agent_resume_tenant_ownership.py tests/test_tenant_e2e_isolation.py tests/test_production_registry_wiring.py tests/test_synthetic_staging_rehearsal.py tests/test_incident_management.py tests/test_investigation_api.py tests/test_tenant_retrieval_isolation.py tests/test_chroma_store.py tests/test_checkpoint_migration.py -q`
  - Result: **309 passed, 3 skipped**.
- Synthetic staging rehearsal alone: `python -m pytest tests/test_synthetic_staging_rehearsal.py -q` → **15 passed**.

No overlapping suites were double-counted; counts are per-command.

---

## 10. OIDC and AI limitations

- **OIDC:** Placeholder issuer `https://staging-idp.example.com/realms/staging` remains. Authenticated external staging validation is NOT complete. Required from a real staging IdP (not fabricated): issuer, audience, JWKS URL, client ID, redirect URI, allowed origins.
- **AI:** `OPSPILOT_AI_MODE=disabled`. No external LLM calls made. Deterministic synthetic providers used for workflow tests only. Required for later controlled integration: `OPSPILOT_AI_MODE=live`, provider, model, API key via secrets, timeout/token limits.

---

## 11. Production invariant confirmation

- `PRODUCTION_ISOLATION_GATE.enabled` remains `False` (default).
- No production database or checkpoint storage accessed.
- No production ChromaDB accessed.
- No production migration executed.
- No production secrets or configuration modified.
- Production `compose.yaml` telemetry configuration unchanged (ANONYMIZED_TELEMETRY not added to production).
- Existing staging volumes remain intact (no deletion, no `down -v`).
- All recovery operations used staging data and isolated `/tmp` recovery targets.
- No external LLM calls made.
- Backend not run as root (UID 10001).
- Staging AI mode remains disabled.

---

## 12. Remaining operator actions

1. Provide a real staging OIDC IdP and replace placeholder issuer/audience/JWKS/client/redirect values; rerun authenticated staging validation.
2. Enable AI mode in an isolated controlled environment with real (secret-managed) credentials to validate live investigations.
3. Approve and execute a live staging backup (`scripts/compose-backup.sh backup`) which stops the backend briefly, then restore into an isolated recovery project for full rehearsal.
4. Restore or re-download the `sentence-transformers/all-MiniLM-L6-v2` model weights (revision `1110a243...`) into the model cache to enable `test_real_model_search`.
5. Recreate the staging container (operator-approved) to activate `ANONYMIZED_TELEMETRY=False` from the updated compose/env; verify post-recreation.

---

## Final decision

**STAGING RECOVERY VALIDATED WITH LIMITATIONS**
