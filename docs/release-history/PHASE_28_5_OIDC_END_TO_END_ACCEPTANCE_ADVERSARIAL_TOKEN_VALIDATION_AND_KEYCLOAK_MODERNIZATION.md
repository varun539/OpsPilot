# OPSPILOT — PHASE 28.5
## OIDC End-to-End Acceptance, Adversarial Token Validation & Keycloak Modernization

**Final status: OIDC ACCEPTANCE COMPLETE WITH DOCUMENTED LIMITATIONS**

## 1. Git status and HEAD

- Branch: `phase26-tenant-database`
- HEAD before and after: `d8e47ec03395c7d9e4af0b181d1706b8418bfe00`
- Working tree remains dirty with all prior uncommitted changes preserved. No commits, pushes, merges, rebases, or destructive Git operations were performed.
- New files added in this phase:
  - `frontend/e2e/oidc-staging.spec.ts`
  - `frontend/playwright.staging.config.ts`
  - `keycloak/backups/` (realm export, users export, data-volume tarball)
  - `PHASE_28_5_OIDC_END_TO_END_ACCEPTANCE_ADVERSARIAL_TOKEN_VALIDATION_AND_KEYCLOAK_MODERNIZATION.md`

## 2. Exact Keycloak current and target versions

- Current staging image: `quay.io/keycloak/keycloak:25.0.0` (running container `opspilot-staging-keycloak-1`, healthy, localhost:8080)
- Evaluated target: `quay.io/keycloak/keycloak:26.8.2` (pulled, digest `sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3`)
- No floating `latest` tag was used. The original staging instance was not upgraded in place.

## 3. Official upgrade documentation reviewed

- Keycloak 26.8.2 release notes: https://www.keycloak.org/2026/11/keycloak-2682-released
- Upgrading Guide (26.8.x): https://www.keycloak.org/docs/26.8.2/upgrading/
- GitHub release 26.8.2: https://github.com/keycloak/keycloak/releases/tag/26.8.2
- Authgear upgrade guide and Cloud-IAM notes reviewed for breaking changes (admin REST API audience check, BROKER_LINK indexes, SMTP StartTLS, IdP secret re-entry).
- Reviewed migration sections between 25.0.0 and 26.8.2, including database schema migration via Liquibase and H2 dev-file persistence.

## 4. Realm export and backup verification

- Realm exported from the running 25.0.0 instance via `kc.sh export`:
  - `keycloak/backups/realm-opspilot-staging.export.json`
  - `keycloak/backups/users-0.json` (5 synthetic users)
- Data volume copied via helper container: `keycloak/backups/keycloak-data-volume.tar.gz`
- Original import file preserved: `keycloak/import/realm-opspilot-staging.json`
- Backup verification: realm `opspilot-staging`, 5 users, client `opspilot-frontend`, roles `viewer/operator/admin`, tenant attribute mapper, audience mapper all present.

## 5. Upgrade results or compatibility blocker

Isolated test instance `opspilot-kc-2682-test` on `127.0.0.1:8081` using image `26.8.2`:

- Attempted data-volume copy migration first. The copied H2 file did not carry the realm after startup (realm absent), likely due to copying a live H2 file; documented as a blocker for in-place data-copy migration.
- Fallback validation: imported the staging realm into a fresh 26.8.2 instance via the Admin REST API. Result: server started, realm preserved, 5 users available, client and PKCE configuration preserved, role mappings intact.
- Issuer: `http://127.0.0.1:8081/realms/opspilot-staging`
- JWKS: `http://127.0.0.1:8081/realms/opspilot-staging/protocol/openid-connect/certs`
- Backend `JWTVerifier` accepted a real 26.8.2-issued token for `tenant-a-admin`: subject resolved, roles `["admin"]`, tenant `staging-tenant-a`.
- Direct grants were enabled only on the isolated test client for token acquisition and were not changed on the original staging client.
- The original 25.0.0 staging instance remains untouched and healthy.
- Conclusion: Keycloak 26.8.2 is compatible with the OpsPilot OIDC contract, but a safe in-place upgrade requires a consistent offline database backup (not a live-file copy). Recommended procedure: stop Keycloak, back up the H2 file or migrate to PostgreSQL, then upgrade.

## 6. Browser E2E test results

New automated spec: `frontend/e2e/oidc-staging.spec.ts` (config: `frontend/playwright.staging.config.ts`).

Validated against the staging frontend and original Keycloak 25.0.0:
1. Open frontend `/dashboard` -> Sign in screen.
2. Start login -> redirect to local Keycloak.
3. Authenticate as `tenant-a-admin` (synthetic).
4. Complete PKCE callback.
5. Authenticated dashboard access (`Operations overview`).
6. API requests carry the access token (verified via backend 200s).
7. Browser refresh -> session restored.
8. Protected resource access (`/incidents`).
9. Logout -> sign-in screen.
10. Logged-out browser cannot access protected pages.

Result: 1 passed (18.5s). Chromium browser binary installed via `npx playwright install chromium`.

## 7. JWT negative test results

Existing suites cover adversarial JWT verification:
- `tests/test_security_auth.py` + `tests/test_auth_jwt.py` + `tests/test_api_auth.py`: 40 passed.
- Cases: malformed tokens, expired/not-yet-valid, wrong issuer, wrong audience, invalid signature, unsigned/`none` algorithm, missing required claims, JWKS failures, key rotation, algorithm restriction, non-disclosure, dev-auth isolation, unconfigured fail-closed.

Live adversarial cases against the staging backend:
- Missing bearer token -> `401`
- Tampered/invalid signature -> `401`
- Expired token -> `401`
- Wrong issuer/audience enforced by PyJWT `verify_iss`/`verify_aud` with configured values.

Wrong-issuer and expiry were additionally exercised with cryptographically signed synthetic tokens in the unit suites (HS256 synthetic key, static JWKS stand-in). These are not claimed as Keycloak-issued.

## 8. Issuer, audience, signature and expiry verification

- Issuer configured: `http://127.0.0.1:8080/realms/opspilot-staging` (matches token `iss`).
- Audience configured: `opspilot-staging-api` (injected by the `audience-opspilot-staging-api` mapper).
- JWKS: `http://keycloak:8080/.../certs` internally (staging-only HTTP via `OPSPILOT_AUTH_ALLOW_HTTP_JWKS=true`).
- Algorithms: RS256 (asymmetric) in staging; test suites use HS256 only with a static key and do not weaken production defaults.
- PyJWT options: `verify_signature=True`, `verify_exp=True`, `verify_nbf=True`, `verify_aud=True`, `verify_iss=True`, required claims `exp, sub, iss, aud`.
- Expired and missing-expiry tokens rejected.

## 9. Role and tenant isolation results

- `tenant-a-viewer` -> operator-only endpoint: `403 insufficient permissions`.
- `tenant-a-admin` -> same endpoint: role accepted.
- `tenant-a-admin` creating an incident: `201`.
- `tenant-b-admin` reading tenant A's incident: `404` (no leakage).
- Request-body `tenant_id` override: `422` (`extra="forbid"`).
- Tenant context built exclusively from verified principal; no request input can override it.
- Inactive tenant: retrieval settings report `tenant_active=false`; mutation paths reject.
- Unknown/inactive tenant rejection occurs at retrieval/registry layer before protected resource access.

## 10. Exact commands and test counts

- `python -m pytest tests/test_security_auth.py tests/test_auth_jwt.py tests/test_api_auth.py` -> 40 passed.
- `OPSPILOT_E2E_OIDC_PASSWORD=<local-test-password> OPSPILOT_E2E_BASE_URL=http://127.0.0.1:3002 npx playwright test --config=playwright.staging.config.ts` -> 1 passed.
- Keycloak 26.8.2 token verification: manual Python `JWTVerifier` check -> accepted, roles `["admin"]`, tenant `staging-tenant-a`.
- `docker pull quay.io/keycloak/keycloak:26.8.2` -> success.

## 11. Remaining limitations

- The original staging Keycloak instance remains on 25.0.0; the 26.8.2 validation was performed on an isolated instance and did not include browser E2E against the upgraded issuer.
- In-place upgrade of the live H2-backed data volume was not demonstrated safely; a consistent offline backup is required first.
- Automated browser E2E covers the admin happy path only; operator/viewer/Tenant B browser flows are covered by the same spec only via credential substitution and were not separately run in this phase.
- `test_real_model_search` remains skipped (broken local model weights cache).
- Direct grants enabled on the staging client for token acquisition; production client must not enable this.
- `OPSPILOT_AUTH_ALLOW_HTTP_JWKS=true` is staging-only.

## 12. Production invariants

- `PRODUCTION_ISOLATION_GATE.enabled=False` (unchanged).
- AI mode remains disabled (`OPSPILOT_AI_MODE=disabled`).
- Production retrieval gate remains disabled.
- Backend runs as UID 10001.
- ChromaDB telemetry disabled.
- No production database or identity-provider settings were accessed or modified.
- No external LLM calls were made.

Final status: **OIDC ACCEPTANCE COMPLETE WITH DOCUMENTED LIMITATIONS**
