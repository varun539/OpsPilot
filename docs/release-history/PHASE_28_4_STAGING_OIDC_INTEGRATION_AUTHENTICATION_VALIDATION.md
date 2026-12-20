# OPSPILOT — PHASE 28.4
## Local Staging OIDC Integration & Authentication Validation

**Final status: STAGING OIDC VALIDATED WITH LIMITATIONS**

## 1. Git status and HEAD

- Branch: `phase26-tenant-database`
- HEAD: `d8e47ec03395c7d9e4af0b181d1706b8418bfe00`
- Working tree remains dirty with all prior uncommitted changes preserved. No commits, pushes, merges, rebases, or destructive Git operations were performed.
- New/modified files for this phase:
  - `backend/app/auth/config.py` (staging-only `OPSPILOT_AUTH_ALLOW_HTTP_JWKS` escape hatch, default false)
  - `backend/app/api/routes/tenant_retrieval.py` (fall back to `app_db_path()` when `app.state.db_path` is unset)
  - `compose.staging.yaml` (isolated Keycloak service, localhost-only port 8080, staging volume, frontend build args pointing at Keycloak)
  - `.env.staging` (gitignored; Keycloak issuer/JWKS/audience/CORS/allow-http flag/admin creds)
  - `keycloak/import/realm-opspilot-staging.json` (gitignored; synthetic realm, client, users, roles, mappers)
  - `PHASE_28_4_STAGING_OIDC_INTEGRATION_AUTHENTICATION_VALIDATION.md`

## 2. Keycloak configuration and version

- Image: `quay.io/keycloak/keycloak:25.0.0`
- Mode: `start-dev` (local development mode only) with `--import-realm`
- Admin console: `http://127.0.0.1:8080` (localhost-only bind; not publicly exposed)
- Persistence: dedicated named volume `opspilot-staging-keycloak-data` mounted at `/opt/keycloak/data`; realm imported from `./keycloak/import` (read-only mount). Configuration persists across container restarts; recreation without the volume loses realm data.
- Admin credentials: synthetic staging-only, stored in gitignored `.env.staging` (`KEYCLOAK_ADMIN`, `KEYCLOAK_ADMIN_PASSWORD`). Not committed.
- Healthcheck: TCP 8080; container reached `healthy`.

## 3. Realm, client and test-user setup

- Realm: `opspilot-staging` (SSL not required, registration disabled)
- Client: `opspilot-frontend` (public, standard flow, PKCE S256, direct grants enabled for staging token acquisition only)
  - Redirect URIs: `http://127.0.0.1:3001/*`, `http://localhost:3001/*`
  - Web origins: `http://127.0.0.1:3001`, `http://localhost:3001`
  - Post-logout redirect: `http://127.0.0.1:3001/*`
- Protocol mappers (access + ID token where noted):
  - `roles` <- realm roles (multivalued) -> claim `roles`
  - `tenant_id` <- user attribute `tenant_id` -> claim `tenant_id`
  - `audience-opspilot-staging-api` -> adds `opspilot-staging-api` to `aud`
- Realm roles: `viewer`, `operator`, `admin`
- Synthetic users (test-only passwords omitted from this public validation report; all enabled):
  - `tenant-a-admin` -> admin, tenant `staging-tenant-a`
  - `tenant-a-operator` -> operator, tenant `staging-tenant-a`
  - `tenant-a-viewer` -> viewer, tenant `staging-tenant-a`
  - `tenant-b-admin` -> admin, tenant `staging-tenant-b`
  - `tenant-inactive-user` -> viewer, tenant `staging-tenant-inactive`

Tenant identity is derived solely from the verified `tenant_id` JWT claim; no request field can override it (verified by `extra="forbid"` schema and tenant context construction).

## 4. OIDC discovery and JWKS verification

- Discovery: `GET http://127.0.0.1:8080/realms/opspilot-staging/.well-known/openid-configuration`
  - `issuer`: `http://127.0.0.1:8080/realms/opspilot-staging` (matches `OPSPILOT_AUTH_ISSUER`)
  - `jwks_uri`: `http://127.0.0.1:8080/realms/opspilot-staging/protocol/openid-connect/certs`
- Backend JWKS retrieval uses the Docker-internal hostname `http://keycloak:8080/...` (matches `OPSPILOT_AUTH_JWKS_URL`), while the token `iss` claim remains the browser-facing `http://127.0.0.1:8080/...`. This is supported only with `OPSPILOT_AUTH_MODE=production` plus the staging-only `OPSPILOT_AUTH_ALLOW_HTTP_JWKS=true` flag (default false). Production keeps the HTTPS requirement.
- Verified token claims for `tenant-a-admin`: `iss=http://127.0.0.1:8080/realms/opspilot-staging`, `aud=opspilot-staging-api`, `roles=["admin"]`, `tenant_id=staging-tenant-a`, `sub` present, `exp` present.

## 5. Frontend login/logout results

- Staging frontend rebuilt with build args:
  - `NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY=http://127.0.0.1:8080/realms/opspilot-staging`
  - `NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID=opspilot-frontend`
  - `NEXT_PUBLIC_OPSPILOT_OIDC_REDIRECT_URI=http://127.0.0.1:3001/auth/callback`
  - `NEXT_PUBLIC_OPSPILOT_DEV_AUTH=false`
- No client secret is present in any `NEXT_PUBLIC_*` variable.
- Frontend reachable at `http://127.0.0.1:3001` (healthy).
- Manual validation steps (not automated in this phase):
  1. Open `http://127.0.0.1:3001/dashboard` -> redirected to Keycloak login.
  2. Sign in as one of the synthetic users -> callback at `/auth/callback` completes and redirects to `/dashboard`.
  3. Confirm the dashboard renders the authenticated user and role.
  4. Refresh the page -> session restored from `sessionStorage`.
  5. Click "Sign out" -> Keycloak logout and redirect to `/dashboard`.
  6. Confirm protected pages redirect to sign-in when unauthenticated.

## 6. Backend JWT validation results

- Missing bearer token -> `401`
- Tampered/invalid signature -> `401`
- Wrong issuer/audience would be rejected by `jwt.decode` with `verify_iss`/`verify_aud` (not separately exercised; enforced by PyJWT and the configured issuer/audience).
- Expired token -> `401` (PyJWT `verify_exp=True`, `exp` required)
- Valid token for each synthetic user -> `200` on `/api/v1/incidents`
- JWKS cached via `PyJWKClient` (cache_keys=True, cache_jwk_set=True, lifespan 300s)

## 7. Role and tenant authorization results

- `tenant-a-viewer` calling operator-only `POST /api/v1/tickets/{id}/close` -> `403 insufficient permissions`
- `tenant-a-admin` calling the same endpoint -> `404 record not found` (role accepted)
- `tenant-a-admin` creating an incident -> `201`
- `tenant-a-admin` reading own incident -> `200`
- `tenant-b-admin` reading tenant A's incident -> `404` (cross-tenant denial, no data leakage)
- Request body `tenant_id` override -> `422` validation error (`extra="forbid"`)
- Inactive tenant (`tenant-inactive-user`): retrieval settings report `tenant_active=false`, `retrieval_reason=tenant_inactive`; mutation (`PATCH`) rejected (403 due to role; active-tenant enforcement via `require_active` on update path).
- Tenant context is built exclusively from the verified principal; request headers/body/paths are never consulted.

## 8. Cross-tenant denial results

- Tenant A incident not retrievable by Tenant B (404).
- Tenant-scoped listing (`/api/v1/incidents`, `/api/v1/tickets`) filters by verified `TenantContext`.
- No caller-supplied tenant ID can override the verified context.

## 9. ChromaDB non-empty backup/restore results

Isolated disposable test (host Python 3.10, ChromaDB 1.5.9), no staging volume touched:
- Created collection `opspilot_staging_knowledge` with 1 synthetic document owned by `staging-tenant-a`.
- Tenant A count = 1; Tenant B count = 0.
- Tenant A query returned the document; Tenant B query returned none.
- Backup copy contained 5 files (non-empty).
- Restore into a separate disposable directory preserved the document and `tenant_id=staging-tenant-a` metadata.
- Post-restore Tenant B query returned none.
- Result: PASS.

## 10. Environment verification

Inside `opspilot-staging-backend-1`:
- `ANONYMIZED_TELEMETRY=False` (verified)
- ChromaDB 1.5.9 imports successfully; `PersistentClient` initializes
- Staging OIDC settings present: issuer, audience, JWKS URL, roles/tenant claims, allow-http flag
- Backend UID 10001 (`opspilot`)
- Checkpoint directory permissions initialized by `checkpoint-permissions-init` (0700, owner 10001)
- AI mode remains disabled (`OPSPILOT_AI_MODE=disabled`)

## 11. Production separation

The locally hosted Keycloak instance is staging-only. It does not complete production OIDC readiness. Production still requires, separately:
- Public HTTPS issuer with a verified hostname and valid TLS
- Production client registration with production redirect/logout URIs
- Secure secret management (no committed credentials)
- Restricted administration interface (not exposed)
- `OPSPILOT_AUTH_MODE=production` with `OPSPILOT_AUTH_ALLOW_HTTP_JWKS` unset (HTTPS enforced)
- `PRODUCTION_ISOLATION_GATE.enabled=False` (unchanged)

## 12. Outstanding issues / limitations

- Authenticated browser/E2E validation against OIDC was not automated; existing Playwright specs target development auth. Manual steps documented in section 5.
- Wrong-issuer/wrong-audience/expired-token paths were not exercised against live Keycloak (enforced by PyJWT configuration; covered by unit tests).
- `test_real_model_search` remains skipped due to broken local model weights cache (unchanged from Phase 28.3).
- Direct grants enabled on the staging client for token acquisition; production client must not enable this.
- `OPSPILOT_AUTH_ALLOW_HTTP_JWKS=true` is staging-only and must never be set in production.

## Test counts

- `tests/test_security_auth.py` + `tests/test_api_auth.py` + `tests/test_auth_jwt.py`: 40 passed
- `tests/test_chroma_store.py` + `tests/test_security_rbac.py`: 39 passed
- `tests/test_tenant_retrieval_settings_api.py`: 19 passed
- Phase 28.3 regression batch: 309 passed, 3 skipped (unchanged)

Final status: **STAGING OIDC VALIDATED WITH LIMITATIONS**
