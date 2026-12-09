# OpsPilot Deployment

This document describes the Phase 14 container package for OpsPilot — two
production images (FastAPI backend, Next.js frontend), a single-host Docker
Compose stack, persistent storage, backup/restore — plus the Phase 15 AI
runtime that now runs inside it. See `docs/ai-runtime.md` for provider,
embedding, indexing and readiness details.

Everything below was exercised locally on Linux with Docker Engine 29.9 and
Docker Compose v5.6. No public cloud deployment, DNS change, or TLS
provisioning is included.

## 1. Deployment architecture

```
                    browser
                       │
        ┌──────────────┴───────────────┐
        │                              │
   http://localhost:3000         http://127.0.0.1:8000
        │                              │
┌───────▼────────┐            ┌────────▼────────┐
│   frontend     │            │    backend      │
│ Next.js 16     │            │ FastAPI/Uvicorn │
│ node, uid 1000 │            │ uid 10001       │
└────────────────┘            └────────┬────────┘
                                       │
                     ┌─────────────────┼──────────────────┐
                     │                 │                  │
              app SQLite        checkpoint SQLite    ChromaDB + HF cache
              (volume)            (volume)             (volumes)
```

- The browser talks **directly** to the API origin. It never uses Docker
  service names.
- One backend container, one Uvicorn worker. There is no worker queue and no
  background job process.
- The two SQLite databases stay separate by design. Never point
  `OPSPILOT_APP_DB` and `OPSPILOT_CHECKPOINT_DB` at the same file.

## 2. Runtime versions and image layout

| Component | Version | Base image |
| --- | --- | --- |
| Backend | Python 3.14.2 | `python:3.14.2-slim-bookworm` |
| Backup runtime | Python 3.13 | `python:3.13-slim-bookworm` |
| Frontend build/runtime | Node.js 24.22 | `node:24.22-bookworm-slim` |
| Next.js | 16.4.6 | — |

The API and frontend Dockerfiles are multi-stage; the backup image is a
single-stage runtime:

- **Backend** (`backend/Dockerfile`): a builder stage installs
  `requirements.txt`, CPU-only PyTorch from the PyTorch CPU wheel index, and
  `requirements-embeddings.txt` under `constraints-embeddings-cpu.txt` into
  `/opt/venv`; the runtime stage copies that venv, `backend/` and `scripts/`.
  It runs as `opspilot` (uid 10001), binds `0.0.0.0:8000`, logs to
  stdout/stderr, and ships a health check. The build imports
  `backend.app.main` so broken production imports fail the build. The
  embedding stack makes the image ≈2.73 GB (≈465 MB without it); no model
  weights are baked in.
- **Backup** (`backend/Dockerfile.backup`): Python 3.13 because the OCI SDK
declares support only through 3.13 (PyPI classifiers and Oracle's support
matrix; 3.14 is not advertised even though `pip install` succeeds there). It
installs `requirements-backup-cloud.txt` (`oci==2.194.0`,
`cryptography==50.0.2` and their pinned transitive closure) into `/opt/venv`
and `postgresql-client-16` from the PGDG repository, so
`pg_dump`/`pg_restore` match the `postgres:16` server. Build-time checks fail
the image if the SDK imports or the client major version is wrong. It runs as
uid/gid 10001 (matching the backend image so named-volume ownership is
consistent), publishes no ports, and has no `ENTRYPOINT` because the host
orchestrator supplies the subcommand. The public API image does not install
`oci`.
- **Frontend** (`frontend/Dockerfile`): `npm ci` from the committed lockfile,
  then `next build` with `NEXT_STANDALONE=1`, which enables
  `output: "standalone"` only for the image build (`next start` does not support
  standalone output, so local builds keep the normal output). The runtime stage
  contains only the standalone server and static assets and runs as `node`
  (uid 1000) on port 3000.

Build contexts: backend uses the repository root; frontend uses `./frontend`.
Matching `.dockerignore` files keep `.git`, `.venv`, `node_modules`, `.next`,
caches, local databases, Chroma data, model caches and secrets out of images.

## 3. Compose architecture

`compose.yaml` defines two services and five named volumes:

| Service | Image | Ports (loopback) | Depends on |
| --- | --- | --- | --- |
| `backend` | `opspilot-backend:local` | `127.0.0.1:8000` | — |
| `frontend` | `opspilot-frontend:local` | `127.0.0.1:3000` | backend healthy |

Both use `restart: unless-stopped`, `init: true`, `no-new-privileges`,
`cap_drop: ALL`, bounded `json-file` logging and image health checks. There are
no privileged containers, Docker socket mounts, published database ports, or
secret literals in the Compose file.

`backend` reads `.env.production` (optional in the file so `docker compose
config` works without secrets). If authentication configuration is missing, the
application fails closed at startup and the container exits/restarts — by
design.

## 4. Persistent storage

The application's defaults are relative paths (`data/…`, `<repo>/chroma`).
Containers override them explicitly; Compose declares the paths so they cannot
drift from the mounts:

| Data | Container path | Environment variable | Volume |
| --- | --- | --- | --- |
| Incidents, tickets, reports, approvals, events | `/var/lib/opspilot/app/opspilot_app.sqlite` | `OPSPILOT_APP_DB` | `opspilot-app-data` |
| LangGraph workflow checkpoints | `/var/lib/opspilot/checkpoints/opspilot_checkpoints.sqlite` | `OPSPILOT_CHECKPOINT_DB` | `opspilot-checkpoint-data` |
| ChromaDB index | `/var/lib/opspilot/chroma` | `OPSPILOT_CHROMA_DIR` | `opspilot-chroma-data` |
| Hugging Face / SentenceTransformers cache | `/var/lib/opspilot/models` | `HF_HOME`, `SENTENCE_TRANSFORMERS_HOME` | `opspilot-model-cache` |
| Backup staging | `/var/lib/opspilot/backups` | — | `opspilot-backups` |

`OPSPILOT_CHROMA_DIR` is an additive Phase 14 setting: when unset the store
still defaults to `<repo>/chroma`, so local workflows are unchanged.

WAL sidecars (`-wal`, `-shm`) live next to their database in the same volume.
Every volume is independent; no volume is nested inside another. No database or
Chroma data is placed in the frontend directory or image.

## 5. Environment variables

Backend variables are read from the process environment (the app does not load
`.env` itself; Compose injects them). See `.env.production.example`.

| Variable | Required in production | Purpose |
| --- | --- | --- |
| `OPSPILOT_AUTH_MODE` | yes (`production`) | Selects the auth mode |
| `OPSPILOT_DEV_AUTH_ENABLED` | must be `false`/unset | Explicit loopback dev bypass |
| `OPSPILOT_HOST` | yes (`0.0.0.0`) | Bind-host used by the dev-auth guard |
| `OPSPILOT_AUTH_ISSUER` | yes | Trusted OIDC issuer |
| `OPSPILOT_AUTH_AUDIENCE` | yes | Required token audience |
| `OPSPILOT_AUTH_JWKS_URL` | yes, HTTPS | Trusted JWKS endpoint |
| `OPSPILOT_AUTH_ROLES_CLAIM` | no (`roles`) | Role claim path |
| `OPSPILOT_AUTH_ALGORITHMS` | no | Allowed signing algorithms |
| `OPSPILOT_CORS_ORIGINS` | yes | Exact dashboard origins |
| `OPSPILOT_AI_MODE` | yes (`live` or `disabled`) | Selects the AI runtime; see `docs/ai-runtime.md` |
| `OPSPILOT_LLM_PROVIDER` | no (`gemini`) | `gemini`, `groq` or `openrouter`; OpenAI is not selectable |
| `OPSPILOT_LLM_MODEL` | yes when `live` | Explicit free-tier model ID; no default |
| `OPSPILOT_LLM_API_KEY` or `GEMINI_API_KEY` / `GROQ_API_KEY` / `OPENROUTER_API_KEY` | yes when `live` | Server-side provider key |
| `OPSPILOT_LLM_TIMEOUT/MAX_OUTPUT_TOKENS` | no | Bounded request limits |
| `OPSPILOT_LLM_BASE_URL` | no | HTTPS override for Groq/OpenRouter only |
| `OPSPILOT_APP_DB`, `OPSPILOT_CHECKPOINT_DB`, `OPSPILOT_CHROMA_DIR` | set by Compose | Storage paths |
| `OPSPILOT_ENABLE_API_DOCS` | no; keep unset or `false` | Opt-in interactive docs; production always answers 404 |

Frontend variables are **build-time**; they are compiled into the browser
bundle and cannot be changed by restarting the container. See
`frontend/.env.production.example`.

| Variable | Purpose |
| --- | --- |
| `NEXT_PUBLIC_OPSPILOT_API_URL` | Browser-visible API origin |
| `NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY` | OIDC authority |
| `NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID` | Public client ID |
| `NEXT_PUBLIC_OPSPILOT_OIDC_REDIRECT_URI` | Callback URL |
| `NEXT_PUBLIC_OPSPILOT_OIDC_SCOPE` | Requested scopes |
| `NEXT_PUBLIC_OPSPILOT_ROLES_CLAIM` | Display-only role claim |
| `NEXT_PUBLIC_OPSPILOT_DEV_AUTH` | Local dev bypass (must be false in production) |

There is no server-side runtime override for `NEXT_PUBLIC_*` values. Changing
the API URL or OIDC configuration requires rebuilding the frontend image.

### API documentation routes

`/docs`, `/redoc` and `/openapi.json` publish the complete API surface, so they
are opt-in and fail-closed:

- The three routes only exist when `OPSPILOT_ENABLE_API_DOCS` is set to a
  recognized truthy value (`true`, `1`, `yes`, `on`) **and** the process runs
  with `OPSPILOT_AUTH_MODE=development` on a loopback `OPSPILOT_HOST`. A
  production process never serves them, even when the flag is set, and neither
  does a development process bound to a public address.
- An unset value is disabled. So is any unrecognized value: a typo or a
  mangled shell expansion can never enable the routes.
- Local use: run in explicit development mode and set
  `OPSPILOT_ENABLE_API_DOCS=true`. Never set it on a public host.

## 6. Secrets

- Real credentials are never committed, baked into image layers, or exposed to
  the frontend.
- `.env.production` is passed only to the backend service at runtime and is
  git-ignored. Inject production values from your secret manager by templating
  that file (or a Compose `secrets:` setup) on the host.
- Only public, non-secret `NEXT_PUBLIC_*` values are build arguments.
- Startup validation messages name variables but never print values.
- Keep free-provider keys backend-only; they never appear in a
  `NEXT_PUBLIC_*` variable. `OPENAI_API_KEY` is not used by the AI runtime.

## 7. Frontend-to-backend networking and CORS

`NEXT_PUBLIC_OPSPILOT_API_URL` must be an origin the **user's browser** can
reach:

- Local Compose: `http://127.0.0.1:8000` (published on loopback).
- Reverse proxy: `https://api.example.com` (placeholder).
- Never `http://backend:8000`; that only resolves inside the Compose network.
- Never a development URL in a production build.

These values are build arguments. Compose takes them from the shell
environment (or a Compose `.env` file in the repository root, which is a
different file from the backend `.env.production`). There is no localhost
fallback for the API URL: a build missing the API URL, OIDC authority or client
ID renders the fail-closed configuration screen instead of silently shipping a
bundle that points at the user's own machine. Build it explicitly:

```bash
export NEXT_PUBLIC_OPSPILOT_API_URL=https://api.example.com
# No trailing slash: the authority becomes the OIDC `iss` value that the
# backend compares character for character.
export NEXT_PUBLIC_OPSPILOT_OIDC_AUTHORITY=https://auth.example.com/realms/opspilot
export NEXT_PUBLIC_OPSPILOT_OIDC_CLIENT_ID=opspilot-frontend
export NEXT_PUBLIC_OPSPILOT_OIDC_REDIRECT_URI=https://app.example.com/auth/callback
export NEXT_PUBLIC_OPSPILOT_ROLES_CLAIM=roles
docker compose build frontend
```

The client ID must match the Keycloak client created by
`keycloak/import-production/opspilot-realm.json` (default `opspilot-frontend`).
The authority must match `OPSPILOT_AUTH_ISSUER` exactly.

Set `OPSPILOT_CORS_ORIGINS` to the exact dashboard origin, for example
`http://localhost:3000` locally or `https://app.example.com` behind a proxy.
Do not combine `*` with credentialed CORS; the backend disables credentials
when a wildcard is configured, and that combination should not be used.

For a future reverse-proxy deployment, terminate TLS at the proxy, keep the
backend unpublished (or loopback-only), and route:

- `https://app.example.com` → `frontend:3000`
- `https://api.example.com` → `backend:8000`

Both hosts must be the same registrable site for the current CORS/session
model, or CORS must list the dashboard origin explicitly.

## 8. Production authentication

Production behavior is unchanged and fail-closed:

- `OPSPILOT_AUTH_MODE=production` requires issuer, audience and an HTTPS JWKS
  URL; otherwise startup raises and the container exits.
- Enabling `OPSPILOT_DEV_AUTH_ENABLED` in production is rejected.
- Development authentication requires all of: development mode, the explicit
  flag, and a loopback `OPSPILOT_HOST`. It is for local verification only.
- Tokens are verified against the JWKS key set with issuer, audience, expiry
  and algorithm checks. Roles come from the configured claim.
- The test harness in `tests/e2e_backend.py` is never copied into the image.

**Limitation:** no live OIDC provider has been exercised. The container tests
used explicit development authentication; production identity-provider
integration remains unverified against a real issuer.

### Keycloak administration access (private control plane)

Keycloak serves two different surfaces, and only one of them is public. The
administration console and the administration REST API are **not** reachable
through the public authentication hostname.

| Surface | Address | Listener | Exposure |
| --- | --- | --- | --- |
| OIDC: discovery, JWKS, authorize, token, login, account console | `https://auth.example.com` | Caddy `:443` -> `keycloak:8080` | public |
| Administration console and admin REST API | `https://admin-auth.example.com:8444` | Caddy `:8444` -> `keycloak:8080` | host loopback only, SSH tunnel |

Configuration:

- `KC_HOSTNAME=https://auth.example.com` — unchanged public issuer base.
  `OPSPILOT_AUTH_ISSUER` stays `https://auth.example.com/realms/opspilot`.
- `KC_HOSTNAME_ADMIN=https://admin-auth.example.com:8444` — full URL; its host
  must equal `OPSPILOT_AUTH_ADMIN_HOST` and its port must equal the published
  port.
- `KC_PROXY_HEADERS=xforwarded` — the admin listener forwards
  `X-Forwarded-Host`/`-Proto`, so Keycloak builds the console URLs on
  `https://admin-auth.example.com:8444`.
- `compose.production.yaml` publishes the admin listener as
  `127.0.0.1:8444:8444`. Never publish it as `8444:8444` or
  `0.0.0.0:8444:8444`.
- Keycloak's HTTP port 8080 and its management port are not published at all,
  and neither listener proxies them.

**`KC_HOSTNAME_ADMIN` is not an access control.** Keycloak's hostname
documentation states that it does not restrict the administration REST API on
the frontend hostname; it only changes the URLs the console uses. The
restriction is enforced in `deploy/Caddyfile`: the public listener answers
`/admin`, `/admin/*`, `/realms/master`, `/realms/master/*`,
`/resources/master` and `/resources/master/*` with a deliberate `404`, and then
forwards only an allowlist (`/realms/*`, `/.well-known/*`, `/resources/*`,
`/robots.txt`). Everything else is answered at the edge and never reaches
Keycloak. Path matching runs on the decoded, dot-segment-cleaned, slash-merged
path, so encoded separators, `..` traversal and doubled slashes normalise to a
denied path before the matcher is evaluated.

**Why not a `remote_ip` rule.** The host publishes 80/443 through Docker's
published-port NAT, so the peer address Caddy observes is the Docker bridge
gateway, not the client. A loopback allowlist on the shared listener matches
nothing (the defect in the previous template) and can never be the boundary.
The boundary is the loopback *bind* plus the separate listener.

#### Administrator procedure

1. Open the tunnel from the administrator workstation:

```bash
ssh -N -L 8444:127.0.0.1:8444 <admin-user>@<server-address>
```

2. Map the admin hostname to the tunnel on the workstation. The name must not
   resolve to a public address that serves administration content:

```text
# Linux / macOS: /etc/hosts
127.0.0.1 admin-auth.example.com

# Windows: C:\Windows\System32\drivers\etc\hosts (edit as Administrator)
127.0.0.1 admin-auth.example.com
```

Chrome resolves the hosts file before DNS; if a browser profile uses a custom
resolver, start it with
`--host-resolver-rules="MAP admin-auth.example.com 127.0.0.1"` instead.

3. Browse `https://admin-auth.example.com:8444/admin/`.

Closing the tunnel closes the access path. Because the port is bound to the
server's loopback only, there is no direct public alternative — connecting to
the public IP on 8444 is refused. That is the intended behaviour.

#### Certificates

ACME cannot be used for `admin-auth.example.com:8444`: HTTP-01 needs a public
`:80` route for that host and TLS-ALPN needs a public `:443`, and publishing
either would defeat the private listener. `deploy/Caddyfile` therefore sets
`tls internal`, and Caddy issues from its own local CA.

Trust that CA once, on the administrator workstation:

```bash
docker compose -f compose.production.yaml cp \
  caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-local-root.crt
```

Import `caddy-local-root.crt` into the workstation trust store (Windows:
`certmgr.msc` -> Trusted Root Certification Authorities; macOS: Keychain ->
System; Linux: `/usr/local/share/ca-certificates` plus
`update-ca-certificates`). Without the import the browser warns about the
certificate on a hostname that is only reachable through the tunnel. A publicly
trusted certificate obtained with a DNS-01 challenge is a valid alternative,
but it needs a Caddy build with a DNS provider plugin and a DNS token, and it
has not been set up here. Public DNS alone does not make the admin service
reachable.

Residual notes:

- Caddy still answers the automatic HTTP->HTTPS redirect for the admin hostname
  on `:80`, pointing at the non-published `8444`. It redirects; it never serves
  console content.
- The admin hostname is not a `:443` site. A request for it on the public TLS
  port matches no route, receives Caddy's empty default response, and is never
  proxied to Keycloak.
- Requests to the private listener with any other `Host` likewise match no
  route and never reach Keycloak.
- The local CA leaf certificate is short-lived and renewed automatically in the
  `caddy-data` volume; the imported root CA does not change.

#### Validation status

Validated locally: `caddy validate` passes, the adapted configuration shows
`:443` for api/auth and a separate `:8444` listener with an internal
certificate issuer, and `tests/test_keycloak_admin_surface.py` drives the real
`deploy/Caddyfile` in the pinned `caddy:2` image against a mock upstream.

Not validated: a real Keycloak on an OCI host, the console loading through the
tunnel, browser trust of the local CA, the tunnel itself, and certificate
renewal. These need the VM and are listed in §15.

## 9. Health checks, lifecycle and logs

- Backend: `GET /health` (no auth, no external calls, no database work, no
  filesystem detail) returns `{"status":"ok"}`. It is used by the image and
  Compose health checks.
- Frontend: the container fetches `/` (a redirect to `/dashboard`) and checks
  for an OK status.
- Compose starts the frontend only after the backend is healthy.
- `stop_grace_period` allows Uvicorn to finish and the application to close its
  checkpointer/database handles on SIGTERM.
- Logs go to stdout/stderr: `docker compose logs -f backend`.
- `restart: unless-stopped` restarts crashed or unhealthy-restarted services
  while respecting an intentional `docker compose stop`.
- Do not scale the backend: `--scale backend=2` would put two writers on the
  same SQLite files.

### Local verification auth note

`OPSPILOT_HOST` is the value the **dev-auth guard validates**; it is not the
Uvicorn bind address. The container command always binds `0.0.0.0:8000` inside
the container, and the Compose port mapping is what limits reachability. When
using development authentication, keep the published port loopback-bound
(`127.0.0.1:8000:8000`, as in `compose.yaml`). Never publish the backend port
on a public interface while dev auth is enabled, and never use dev auth in a
real deployment.

## 10. Backup and restore

`scripts/compose-backup.sh` is the host orchestrator for a short
maintenance-window backup. It never touches volume paths directly: the data
lives in Docker named volumes, so every data-touching stage runs in the one-shot
`backup` Compose service, which mounts the same volumes as the backend and
reaches PostgreSQL over the internal network. That service uses the dedicated
`backend/Dockerfile.backup` image (Python 3.13, pinned OCI SDK, PostgreSQL 16
client tools); it does not reuse the API image.

1. Acquire the host single-run guard (`flock`) — a second run exits `3`.
2. Preflight: measure real source bytes, size staging + verification space, apply
   the 70% warning / 85% critical thresholds, check the encryption key.
3. Refuse to start if the `postgres` service is not running (the Keycloak dump
   is mandatory) or if the backend is not running (post-restart health could not
   be confirmed).
4. Stop **only** the backend so ChromaDB is quiescent.
5. Capture both SQLite databases, per-tenant checkpoint databases and Chroma with
   `PRAGMA integrity_check` and a SHA-256 manifest, dump Keycloak PostgreSQL and
   validate it with `pg_restore --list`, then create the AES-256-GCM archive.
6. Verify the generation from its manifest.
7. Restart the backend and wait for its health check (an `EXIT` trap restarts it
   on every failure path).
8. Upload the encrypted archive, verify remote metadata and perform a full
   read-back hash, then write a sanitized status record.

Retention never runs as a side effect of a backup.

Commands:

```bash
./scripts/compose-backup.sh backup          # full documented pipeline
./scripts/compose-backup.sh preflight
./scripts/compose-backup.sh status          # freshness + alerts, exit 1 if stale
./scripts/compose-backup.sh plan-retention  # dry-run only
./scripts/compose-backup.sh verify   /var/lib/opspilot/backups/generations/<stamp>
./scripts/compose-backup.sh restore  /var/lib/opspilot/backups/generations/<stamp> [--force]
```

Restore behavior:

- A backup is verified before any write.
- Without `--force`, restore refuses to overwrite existing databases or Chroma
  data.
- With `--force`, previous databases are preserved beside the target as
  `*.pre-restore-<stamp>`; previous Chroma data is preserved inside the Chroma
  volume under `.pre-restore-<stamp>/`.
- SQLite WAL/SHM files are never copied blindly while the app is running; the
  offline window and the backup API make the snapshot consistent.
- Restore keeps application and checkpoint databases separate.
- Per-tenant LangGraph checkpoint databases (`<sha256(tenant_id)>*.sqlite` under
  the checkpoint root) are captured with the SQLite backup API and recorded in
  the manifest. Restoring them into a live deployment has not been rehearsed.
- The Keycloak PostgreSQL dump is part of the production backup and is validated
  before the run can succeed. A Keycloak **restore** path exists in the CLI but
  has not been exercised against a real PostgreSQL instance.
- Off-host upload, encryption, retention planning and scheduling are implemented
  in code and covered by offline tests, but have **not** run against real OCI,
  Vault or a real timer. See `docs/backup-operations.md` and
  `docs/oci-offsite-storage.md`. The system is **not** disaster-recovery ready:
  no real off-site copy exists yet.

Set `COMPOSE="docker compose -p <project>"` to operate on an isolated stack.
The wrapper only touches the selected Compose project and never removes volumes.

The original offline-window script was verified against an isolated Compose
project: backup succeeded, `verify` reported `integrity_check=ok` for both
databases and 5 Chroma files, restore without `--force` was refused without
modifying data, and restore with `--force` removed a post-backup incident while
preserving the completed investigation, its approval record, the checkpoint
database and the Chroma record (read back with ChromaDB after restore).

Phase 29M.2.3.4 changed the orchestration and path model, so that historical
result does **not** certify the scheduled pipeline. The new pipeline has been
exercised only with fake Compose commands, temporary paths and mocked remote
clients — no real scheduled backup has been run. See
`docs/backup-operations.md` for the unit names, schedule (02:00 UTC), single-run
lock, thresholds, alerts and the explicit list of unvalidated steps.

## 11. Local commands

```bash
# 1. Configure (backend runtime values; git-ignored)
cp .env.production.example .env.production
# edit .env.production: OIDC issuer/audience/JWKS, CORS origin, OpenAI key

# 2. Build (see §7 for the frontend build variables)
docker compose build

# 3. One-time knowledge-base indexing into the persistent Chroma volume
docker compose run --rm \
  -v "$PWD/data/knowledge_base:/knowledge:ro" \
  backend python -m backend.app.indexing --knowledge-base /knowledge

# 4. Start
docker compose up -d

# 5. Status, health, logs
docker compose ps
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/ai
curl -fsS http://127.0.0.1:8000/health/ai | grep -q '"ready": true'
docker compose logs -f backend

# 6. Stop
docker compose down          # keeps volumes and data
docker compose down -v       # DESTROYS data; use only for throwaway stacks
```

For local verification only (never a real deployment), use explicit
development authentication. Compose binds both ports to loopback; set
`OPSPILOT_HOST=127.0.0.1` in `.env.production` so the dev-auth guard accepts it,
build the frontend with `NEXT_PUBLIC_OPSPILOT_DEV_AUTH=true` and
`NEXT_PUBLIC_OPSPILOT_API_URL=http://127.0.0.1:8000`, and keep
`OPSPILOT_CORS_ORIGINS=http://localhost:3000`. The guard only checks
`OPSPILOT_HOST`; do not publish port 8000 beyond loopback in this mode.

## 12. CI

`.github/workflows/ci.yml` runs:

- Backend: dependency install, Ruff, full pytest, `pip check`.
- Frontend: `npm ci`, ESLint, TypeScript, unit tests, OpenAPI drift check,
  production build.
- Containers: `docker compose config --quiet`, then backend and frontend image
  builds.

CI requires no production secrets, pushes no images and deploys nothing.
Playwright is not part of CI; browser tests remain a local/verification step.

## 13. Single-instance limitations

This deployment is deliberately:

- one backend instance and **one Uvicorn worker**;
- SQLite for application records and for LangGraph checkpoints;
- a local persistent ChromaDB directory;
- synchronous investigation execution inside the starting request.

It does **not** provide horizontal scaling, high availability, or
multi-writer safety. Do not run multiple backend replicas or multiple workers
against these volumes. PostgreSQL, an external vector store and distributed job
execution are possible future migrations, but are out of scope.

The embedding stack is part of the backend image, and `OPSPILOT_AI_MODE=live`
assembles the OpenAI provider, pinned embedding model, persistent ChromaDB,
BM25/RRF hybrid retrieval and RAG service at startup. `disabled` keeps the
management API available but returns `503 ai_unavailable` for new
investigations. An empty knowledge collection is reported by `/health/ai` and
refuses investigations until `python -m backend.app.indexing` has run.

The first live startup (or indexing run) needs the pinned model in
`HF_HOME`; it is downloaded once into `opspilot-model-cache` when the host can
reach Hugging Face. See `docs/ai-runtime.md` for the full runtime contract.

## 14. Verification record

Run on Linux, Docker Engine 29.9.2, Compose v5.6.1, isolated Compose project
`opspilotp14` with its own named volumes:

| Check | Result |
| --- | --- |
| Backend image build | pass (imports `backend.app.main` in the build) |
| Frontend image build | pass (`NEXT_STANDALONE=1`, standalone server verified on port 3000) |
| Non-root runtime | backend uid 10001, frontend uid 1000 |
| Compose startup | both services healthy |
| Production fail-closed | missing OIDC values exit the container; dev auth on a public bind is rejected |
| Browser to API | headless Chromium loaded the dashboard and called `/api/v1/incidents`, `/api/v1/dashboard/stats`, `/api/v1/investigations` (all 200, no failed requests) |
| Real workflow | incident created, investigation paused at the real `interrupt()` with `202 awaiting_approval` |
| Persistence | report, diagnostic evidence and pending approval persisted in the app DB; checkpoint rows in `/var/lib/opspilot/checkpoints` |
| Backend container recreation | pending approval survived; the original LangGraph thread resumed and completed (`approved`) |
| Full stack recreation | incident, checkpoint database and Chroma record survived (`docker compose down` without `-v`) |
| Backup / restore | verified as described in §10 |

Phase 15 (same host, isolated Docker volumes `p15-chroma`, `p15-models`,
`p15-app`):

| Check | Result |
| --- | --- |
| Embedding-enabled image build | pass; 2.73 GB vs 465 MB baseline; no model weights in the image |
| CPU-only PyTorch | `2.15.0+cpu`, `torch.version.cuda is None` |
| Container indexing | 8 documents, 156 parent chunks, 203 token chunks, 203 records |
| Idempotent re-index | 203 upserted again, collection count stayed 203 |
| Live startup | assembles the selected provider + 203-chunk hybrid retrieval; `/health/ai` ready (Gemini rechecked with a dummy key; no request sent) |
| Invalid provider key | `generation_status=provider_error`, explicit insufficient-evidence report, generic client message (no key fragment) |
| Disabled mode | `/health/ai` disabled; investigation start returns `503 ai_unavailable` |
| Missing key/model in live mode | startup aborts naming the provider key or `OPSPILOT_LLM_MODEL` |
| OpenRouter paid model | startup aborts before any request; `:free` is mandatory |
| Documented Compose flow | `compose build` → `compose run` indexing (203 records) → `up`; backend and frontend healthy, `/health/ai` ready |
| Recreation recovery | pending investigation survived backend container recreation and resumed its original thread to `completed` |
| Backup / restore with populated vectors | backup, verify and `--force` restore OK; 1 incident, 1 completed investigation and 203 Chroma vectors restored |

These are container builds and local Docker runs. Nothing was deployed to a
public host. No successful live LLM call was made: no free-tier provider key
was configured, so provider behavior is covered only by mocked tests.

## 15. Production deployment package (reviewed, not deployed)

A single-host production template is checked in alongside the local Compose
package:

- `compose.production.yaml` — Caddy edge, Keycloak (PostgreSQL), PostgreSQL and
  one backend container. The Next.js frontend is **not** part of this stack; it
  is hosted separately and reaches `api.<domain>` through Caddy.
- `deploy/Caddyfile` — TLS termination for the API and the public Keycloak OIDC
  surface, plus the loopback-published administration listener on port 8444
  (see the administration-access subsection in §8).
- `deploy/.env.keycloak.example` — Keycloak/PostgreSQL credentials template.
  Only those two services read the resulting file; the backend never does.
- `.env.production.example` — backend configuration plus the non-secret public
  hostnames used by Compose interpolation.
- `keycloak/import-production/opspilot-realm.json` — realm template with
  `${...}` placeholders, no users and no secrets.

**None of this has been provisioned, deployed or validated on real
infrastructure.** It is a reviewed template only.

Known open blockers (do not treat as working features):

1. **Keycloak administration access.** The template now keeps the
   administration surface entirely off the public hostname (default-deny
   allowlist plus an explicit `404` for `/admin*`, `/realms/master*` and
   `/resources/master*`) and serves it from a separate listener published only
   as `127.0.0.1:8444:8444`. Enforced by the reverse proxy, not by
   `KC_HOSTNAME_ADMIN`. Still open: no end-to-end run against a real Keycloak
   on the OCI host, no browser validation of the SSH tunnel, and no decision
   recorded yet on trusting Caddy's local CA versus a DNS-01 certificate. The
   public `/admin` denial is covered by routing tests against a mock upstream,
   not by a live console test.
2. **Backup and disaster recovery.** See §10 and `docs/backup-operations.md`.
   Per-tenant checkpoints and the Keycloak PostgreSQL dump are now captured by
   the scheduled pipeline, and the host/container path mismatch is resolved by
   running data stages in a dedicated one-shot `backup` service. Still open: no
   real off-site upload, no Vault/IAM validation, no version-aware retention
   against a bucket, and no timer has been enabled or run on a real host. The
   backup runtime image is now defined and dependency-validated offline, but it
   has not been built or pushed. The system is **not** disaster-recovery ready.
3. **ARM64 host build.** The images referenced by `compose.production.yaml`
   publish arm64 manifests, but this stack has not been built or run on an
   aarch64 host.
4. **Live OIDC against the production realm.** No production Keycloak instance
   has been reached; issuer/audience/JWKS behavior is covered only by
   synthetic-token tests.

## 16. What this phase does not include

No public cloud deployment, DNS or certificate provisioning, OCI resource
creation, image publication, Kubernetes, Redis, Celery, PostgreSQL migration of
application data, new auth providers, new agent/RAG features, frontend
redesign, or payment integration.
