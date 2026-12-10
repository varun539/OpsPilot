# OCIR Immutable Image Publishing

## Status: PIPELINE PREPARED — NOTHING PUBLISHED YET

Phase 29M.3.3.3.1 adds the publishing workflow
[`.github/workflows/publish-ocir.yml`](../.github/workflows/publish-ocir.yml).
No image has been published to OCIR, no OCI resource has been created or
modified, and `compose.production.yaml` is unchanged. A real publication
happens only when a maintainer:

1. merges this pipeline to `main`,
2. configures the GitHub repository variables/secrets below and the OCI
   repository/permissions below, and
3. manually dispatches **Publish to OCIR** against `main` with
   `publish=true`.

Production Object Storage/Vault access at runtime continues to use the OCI
instance principal on the compute host
(see [`oci-offsite-storage.md`](oci-offsite-storage.md)). That authentication
is separate from, and must never be reused as, GitHub's registry-publishing
authentication.

## 1. What the workflow does

| Step | Behaviour |
|---|---|
| Trigger | `workflow_dispatch` only. There is no push, pull-request, schedule or tag trigger, so neither push-to-main nor PR validation can ever publish. |
| Decision | `publish=false` (the default) is a full validation run that publishes nothing. Publishing requires `publish=true`, a dispatch against `main` whose commit is still the current tip of `origin/main`, and complete OCIR configuration. If OCIR variables or secrets are missing, the workflow warns, downgrades to validation-only, and skips publishing; malformed configured values still fail closed. |
| Runner | Native `ubuntu-24.04-arm` (no QEMU/binfmt); the workflow asserts `aarch64` for the runner, Docker daemon, BuildKit and the running containers. |
| Builds | The real `backend/Dockerfile` and `backend/Dockerfile.backup` for `linux/arm64`, with `org.opencontainers.image.revision=<full commit SHA>` labels. |
| Pre-publish validation | Image OS/architecture, unprivileged UID 10001 inside each container, backend boot + `GET /health` (development-auth smoke mode, throwaway databases, loopback port only), backup Python 3.13/OCI SDK imports, `pip check`, `pg_dump`/`pg_restore` 16, `backup_restore.py --help`. |
| Publish | Only after validation, only on a `publish=true` run against `main`. Tags are `sha-<full-git-sha>`; `latest` is never created or pushed. `docker push` progress is captured to a log file and replayed on stderr, and the validated `sha256:<64 hex>` digest is the only thing written to stdout, so the captured digest can never contain progress text. Each successful digest is persisted immediately (run facts, step outputs, partial-publication record). A failed push, a missing digest or a malformed digest fails the run immediately and records the affected image as `unknown` (never as unpublished). |
| Overwrite guard (fail-closed) | Before pushing, `docker manifest inspect` checks both commit tags remotely. Only a clearly identified missing-manifest response (`no such manifest`, `manifest unknown`, `manifest not found`, `manifest for <ref> not found`) is accepted as "the tag is free". An existing manifest refuses publication, and a bare/generic `404`, `NAME_UNKNOWN`/missing repository, 401/403, authentication failures, timeouts, network errors, registry 5xx or any unrecognised response abort the run — an inconclusive check is never treated as proof that a tag does not exist. If a tag already exists, verify its digest/labels against the original release manifest instead of re-publishing. |
| Post-publish verify (fail-closed) | For **both** images: captures the pushed manifest digest, requires `repository@sha256:<digest>` to resolve remotely, requires the commit tag to resolve to that same digest (an unparseable tag digest fails the run instead of being skipped), requires `org.opencontainers.image.revision` to equal the source commit, then pulls **by digest** and re-runs the ARM64 runtime smoke tests (backend `/health`; backup Python 3.13/OCI SDK imports, `pip check`, `pg_dump`/`pg_restore` 16, `--help`). Any failed or unparseable comparison fails the step. Each phase records its own fact (`remote_digest_verify`, `remote_metadata_verify`, `remote_smoke`); `remote_verify=passed` is only written after all three succeed. |
| Release manifest | `release-manifest.json` (source commit, repositories, digests, digest references, platform, build timestamp, provenance, validation results, `published`, `remote_verified`, `deployable`, `deployment_readiness`, `publication.status`/`reconciliation_required`) plus, on publish runs, `partial-publication.json` (per-image `publication_state`, failed image, digests) are uploaded together as a 90-day workflow artifact and summarized in the step summary. `published` is the publication result only: true when **both** images were pushed with a valid captured digest. It says nothing about whether the images are safe to deploy — see the next section. |
| Concurrency | A single repository-wide concurrency group with `cancel-in-progress: false` serializes runs; a queued publish is never cancelled mid-flight. |
| Permissions | `contents: read` only. No other GitHub permissions are requested. |

### Publication vs deployment readiness

The manifest and the step summary report three separate things. They are not
interchangeable:

| Field | Meaning |
|---|---|
| `published` | The publication result. True only when **both** images were pushed and a valid `sha256:<64 hex>` digest was captured for each. A run that pushed both images but failed remote verification is still `published: true`. |
| `remote_verified` | True only when the remote digest/tag checks **and** the remote ARM64 metadata (architecture + revision label) checks **and** the remote runtime smoke tests all passed against the registry copies. |
| `deployable` | True only when the images are published with valid digests **and** `remote_verified` is true. Nothing else sets it. |

`deployment_readiness.state` combines them: `not-attempted` (validation-only
run), `publication-incomplete` (at least one image is not confirmed published),
`published-not-verified` (both images published, remote verification did not
pass) and `deployable` (ready for production pinning).

Per-image publication state is explicit and never inferred from a missing
digest alone:

| State | Meaning |
|---|---|
| `published` | The push succeeded and a valid digest was captured. |
| `not_attempted` | This workflow never tried to push that image. |
| `unknown` | A push was attempted but the final registry state cannot be confirmed (push exited non-zero, or it reported success without a valid digest). |

A successful `docker push` whose digest output is missing or malformed is
`unknown`, not unpublished. A push that exits non-zero is also `unknown`: it
may have written a manifest before failing, and this workflow does not assume
otherwise without positively establishing absence.

If both pushes succeed but remote verification fails, the manifest says the
images were published but are **not** verified for deployment. The summary
prints `PUBLISHED — NOT VERIFIED — DO NOT DEPLOY`, does not call the digest
references authoritative, and tells the operator not to pin them. Only a run
whose manifest reports `remote_verified: true` and `deployable: true` may
produce references that are authoritative and ready for production pinning.

The summary derives its publication outcome from the manifest's per-image
`publication_state`, not from whether a digest string happens to be present:

| Per-image states | Summary says |
|---|---|
| both `not_attempted` | `No publication was attempted in this run.` and how to publish |
| either `unknown` | `PUBLICATION STATE UNKNOWN — DO NOT ASSUME UNPUBLISHED`: a push was attempted, the final registry state is unknown, the image may exist, and the registry must be reconciled before any retry |
| at least one `published`, remote verification not passed | `PUBLISHED — NOT VERIFIED — DO NOT DEPLOY` |
| both `published` and remote verification passed | authoritative `repository@sha256:<digest>` deployment references |

An attempted push is therefore never reported as "nothing was published" and
never as a confirmed absence. A missing digest is not evidence that the image
was not pushed.

### Provenance, SBOM and signing — what is and is not generated

The publish flow deliberately uses `docker buildx build --load` followed by
`docker push` of the already-validated local images, so the smoke-tested
bytes are exactly what is pushed and the pushed digest is captured
unambiguously from push output. Consequences, stated plainly:

- **BuildKit provenance attestations: not generated.**
- **SBOM attestations: not generated.**
- **Image signing: not implemented.** Nothing in this pipeline signs images
  or verifies signatures, and no such claim should be made for images it
  publishes.

The provenance that *is* recorded: source commit SHA, immutable commit tag,
the `org.opencontainers.image.revision` /
`org.opencontainers.image.source` labels baked into both images, pushed
manifest digests, platform, build timestamp, runner facts and validation
results in the release manifest.

A future attestation-enabled variant would publish via
`docker/build-push-action` with `provenance: true` / `sbom: true` and then
verify the pushed digest by re-resolving it remotely (and re-running the
digest smoke tests). That changes the push mechanics and should be done as
its own reviewed phase, not by silently toggling flags here.

## 2. OCIR layout and required GitHub configuration

Repository names and path format (Oracle's
`<registry-domain>/<tenancy-namespace>/<repo-name>`):

```
<OCIR_REGISTRY>/<OCIR_NAMESPACE>/opspilot/backend
<OCIR_REGISTRY>/<OCIR_NAMESPACE>/opspilot/backup
```

`OCIR_REGISTRY` is the regional OCIR endpoint. Use the correct endpoint for
the region where the images will be consumed — do not assume a region. Valid
forms per Oracle Container Registry documentation are:

- `ocir.<region-identifier>.oci.oraclecloud.com` (recommended), or
- `<region-key>.ocir.io` / `<region-identifier>.ocir.io` (OC1 realms only).

`OCIR_NAMESPACE` is the tenancy's Object Storage namespace string (shown on
the tenancy's General Information page), not the tenancy name and not a
compartment name.

Configure these on the GitHub repository (Settings → Secrets and variables →
Actions). **Do not paste these values into chat, tickets or source files.**

Repository variables (not secret):

| Variable | Value |
|---|---|
| `OCIR_REGISTRY` | Regional endpoint host only, e.g. `ocir.<region-id>.oci.oraclecloud.com` or `<region-key>.ocir.io`. No scheme, path, port or digest. |
| `OCIR_NAMESPACE` | Tenancy Object Storage namespace. |

Repository secrets:

| Secret | Value |
|---|---|
| `OCIR_USERNAME` | `<tenancy-namespace>/<oci-username>` for a dedicated OCI user (see §3). Injected only into the OCIR login/preflight step; the config-check step sees a presence boolean, not the value. |
| `OCIR_AUTH_TOKEN` | That user's OCI auth token. Injected only into the login step and used only via `docker login --password-stdin`; never printed, logged, written to artifacts or echoed in summaries. |

Neither credential is defined at job level, so build, smoke and manifest
steps never receive them.

Fail-closed behaviour: a `publish=true` run with any of the four values
missing is downgraded to validation-only, with an explicit warning; no login
or push is attempted. A configured registry value that is not an OCIR-shaped
host, or other malformed configuration, still fails before login or push.
Validation-only runs (`publish=false`) need none of these values.

## 3. Required OCI configuration (documented, not applied by this phase)

This phase creates **no** OCI users, groups, policies, repositories, buckets
or keys. An OCI administrator must apply the following before the first
publish. References: Oracle's
[Policies to Control Repository Access](https://docs.oracle.com/en-us/iaas/Content/Registry/Concepts/registrypolicyrepoaccess.htm)
and [Pushing Images Using the Docker CLI](https://docs.oracle.com/iaas/Content/Registry/Tasks/registrypushingimagesusingthedockercli.htm).

1. **Repositories.** Create two *private* repositories in the target region:
   - `<tenancy-namespace>/opspilot/backend`
   - `<tenancy-namespace>/opspilot/backup`

   Pre-creating them is the usual flow and keeps the publishing identity
   from needing any create permission. (Pushing to a non-existent repository
   in the root compartment can auto-create it, but that requires broader
   permissions and is not the recommended path here.)

2. **Dedicated publishing user.** Create a dedicated OCI user for CI
   publishing (not a personal admin account), enable API-key/auth-token
   sign-in for it, and create an auth token for use as `OCIR_AUTH_TOKEN`.
   The auth token can be revoked/rotated independently of the production
   instance principal.

3. **Group and least-privilege policy.** Put that user in a dedicated group
   (e.g. `opspilot-ocir-publishers`) and grant only what pushing/pushing-
   verification needs. Oracle notes users always require `REPOSITORY_READ`
   and `REPOSITORY_UPDATE` to push images, and `REPOSITORY_INSPECT` to list/
   inspect repositories and images (used by the pre-publish existence check —
   `docker manifest inspect` resolves the manifest through the repository
   read path). Oracle's documented restricted alternative to `manage` is:

   ```
   Allow group opspilot-ocir-publishers to manage repos in tenancy
     where ANY {request.permission = 'REPOSITORY_READ',
                request.permission = 'REPOSITORY_UPDATE',
                request.permission = 'REPOSITORY_CREATE'}
   ```

   Recommended least-privilege shape for this pipeline (replace the example
   group name; keep policies in the **tenancy root compartment**, since
   Container Registry repositories are tenancy-level resources):

   ```
   Allow group opspilot-ocir-publishers to inspect repos in tenancy
   Allow group opspilot-ocir-publishers to manage repos in tenancy
     where ANY {request.permission = 'REPOSITORY_READ',
                request.permission = 'REPOSITORY_UPDATE'}
   ```

   Notes and non-goals:

   - Do **not** grant `REPOSITORY_MANAGE` or `REPOSITORY_DELETE` to the
     publishing identity: it must be unable to delete repositories or flip
     them public/private. The blunt `manage repos in tenancy` statement
     includes those permissions and is documented by Oracle only as the
     permissive option.
   - `REPOSITORY_CREATE` is included in Oracle's example because it covers
     push-to-new-repository; with the repositories pre-created (§3.1) it is
     not required. Add it only if the operator deliberately chooses
     create-on-first-push, understanding it applies in the root compartment.
   - For even tighter scoping, Oracle documents repository-path conditions
     of the form `where all { target.repo.name = /opspilot/\*/ }` for read
     access. If applied to the push statement as well, verify in a staging
     tenancy that push + manifest-inspect still succeed for both
     `opspilot/backend` and `opspilot/backup` before relying on it — a
     mis-scoped condition fails closed (which is safe) but blocks publishing.
   - Do **not** add the publishing user to the tenancy `Administrators`
     group.

4. **Runtime pull access (separate, later phase).** The production host will
   eventually need to *pull* the digest-pinned images. That identity (the
   instance principal / dynamic group for the compute host, or a dedicated
   pull-only user) needs only read access, e.g. Oracle's documented:

   ```
   Allow dynamic-group <host-dynamic-group> to read repos in tenancy
   ```

   …scoped with `target.repo.name = /opspilot/\*/` where practical. This is
   deliberately **not** the publishing identity and is set up when Compose
   pinning lands (phase 29M.3.3.3.2), not now.

5. **Separation from backup credentials.** Object Storage bucket access and
   Vault/KMS key access for backups remain governed by the instance
   principal policies in [`oci-offsite-storage.md`](oci-offsite-storage.md).
   The GitHub publishing token must never be used on the production host,
   and the instance principal must never be given registry-push rights.

## 4. Production image audit (at the time of this phase)

`compose.production.yaml` on `main` at pipeline creation
(`68d64189ae053984b5a30711ac35c867d3117cdd`) contains six `image:` references.
**None is digest-pinned.**

| Service | Reference | Kind | Pinning today | Notes |
|---|---|---|---|---|
| `backend` | `opspilot-backend:production` (+ local `build:`) | App-owned | Floating local tag | Built on the host today. Becomes the OCIR `opspilot/backend` digest reference after first publication. |
| `backup` | `opspilot-backup:production` (+ local `build:`, `backup` profile) | App-owned | Floating local tag | Becomes the OCIR `opspilot/backup` digest reference after first publication. |
| `caddy` | `caddy:2` | Third-party | Floating major tag | Needs a verified `linux/arm64` manifest digest; pin to an exact version first (e.g. `caddy:2.x.y`) to make the digest reviewable. |
| `keycloak` | `quay.io/keycloak/keycloak:26.8.2` | Third-party | Exact version tag (still mutable) | Exact tags can be re-pushed; needs its `linux/arm64` manifest digest. Note the ARM64 rehearsal workflow currently exercises `26.8.2-3` — reconcile which exact build production intends before pinning. |
| `postgres` | `postgres:16` | Third-party | Floating major tag | Needs a verified `linux/arm64` manifest digest; pin to an exact `16.x` version first. The backup image's `pg_dump`/`pg_restore` 16 client must keep matching this server major. |
| `checkpoint-permissions-init` | `alpine:3` | Third-party | Floating major tag | Needs a verified `linux/arm64` manifest digest; pin to an exact `3.x` version first. |

Base images inside the app-owned Dockerfiles are likewise tag references
today (not digest-pinned): `python:3.14.2-slim-bookworm` (backend builder +
runtime) and `python:3.13-slim-bookworm` (backup). They are build inputs,
recorded here for the audit; pinning them is a separate supply-chain decision
from pinning the published app images.

ARM64 availability: the production Compose header already states every image
in the stack publishes an `arm64` manifest, and the native ARM64 rehearsal /
backup-image workflows prove the app-owned images build and run on ARM64.
Per-image `linux/arm64` manifest digests for the third-party references were
**not** captured in this phase (no registry credentials and no local Docker
builds by design); §5 lists exactly what must be captured and verified
before any pin is written. No digest in this document is guessed or copied
from memory.

Development `compose.yaml` is intentionally separate (local build tags
`opspilot-backend:local` / `opspilot-frontend:local`, loopback-published
ports, frontend included) and is not changed by OCIR publishing. The
frontend stays on Netlify and is never part of the production stack.

## 5. Next phase: production digest pinning (29M.3.3.3.2, not done here)

After a real successful publication produces a release manifest, pin
production by digest — never by tag alone:

```yaml
# backend service (illustrative shape only; real digest from the manifest)
image: <OCIR_REGISTRY>/<OCIR_NAMESPACE>/opspilot/backend@sha256:<digest-from-release-manifest>
# backup service (illustrative shape only; real digest from the manifest)
image: <OCIR_REGISTRY>/<OCIR_NAMESPACE>/opspilot/backup@sha256:<digest-from-release-manifest>
```

That phase must:

1. Use the **backend and backup digests from the release-manifest artifact**
   of the verified publish run (the same values summarized in the workflow
   summary). Confirm each by pulling `repository@sha256:<digest>` on ARM64
   and checking `org.opencontainers.image.revision` equals the source commit.
2. Remove the local `build:` from the pinned `backend`/`backup` services (or
   keep a documented override); production must run the published bytes, not
   rebuild on the host.
3. Capture and verify `linux/arm64` manifest digests for every third-party
   reference in §4 — `caddy:2`, `quay.io/keycloak/keycloak:26.8.2`,
   `postgres:16`, `alpine:3` — via the registry manifest/inspect APIs
   (`docker manifest inspect`, `docker buildx imagetools inspect`), first
   narrowing floating tags (`caddy:2`, `postgres:16`, `alpine:3`) to exact
   reviewed versions. Record the resolved digests in that phase's PR; do not
   paste digests from this document (none are recorded here).
4. Document how the production host authenticates pulls (runtime pull-only
   identity, §3.4) and keep publishing credentials off the host entirely.
5. Re-run the ARM64 rehearsal against the pinned Compose references.

Until that phase lands, `compose.production.yaml` keeps its current
references unchanged — inserting placeholder or guessed digests now would
break cold starts and create false confidence.

## 6. Operating the pipeline

- **Validate without publishing:** Actions → *Publish to OCIR* → Run workflow
  on this branch or `main`, leave `publish` unchecked. The run builds and
  smoke-tests both images natively on ARM64, publishes nothing, and uploads
  a manifest with `"published": false`, `"remote_verified": false`,
  `"deployable": false` and empty digests.
- **Publish:** merge to `main`, confirm §2/§3 configuration exists, then Run
  workflow from `main` with `publish=true`. Record the two
  `repository@sha256:<digest>` references from the step summary / manifest
  artifact **only if** the manifest reports `remote_verified: true` and
  `deployable: true`; those are the only authoritative deployment references.
  A `published: true` / `deployable: false` manifest means the images exist
  but are not verified — do not deploy them.
- **Re-running the same commit:** if the commit tag already exists, the run
  refuses to overwrite it (see "Partial publication" below for the case
  where only one of the two images was published). Retrieve the original
  release-manifest artifact, verify the existing image's digest and revision
  label remotely, and treat any mismatch as an incident to investigate —
  never as a reason to force a re-push.
- **Local checks for the publish helpers:**
  `bash tests/test_publish_ocir_digest_capture.sh` extracts the digest-capture
  and tag-existence helpers from this workflow and runs them against a fake
  `docker` (no registry, no credentials, no images). It asserts that stdout
  carries exactly one valid digest with no progress text, that push failure /
  missing digest / malformed digest fail, and that a generic or bare 404,
  `NAME_UNKNOWN` (missing repository), auth, 5xx, timeout and unrecognised
  `docker manifest inspect` responses fail closed instead of being read as
  "tag absent".
  `bash tests/test_publish_ocir_publication_state.sh` extracts
  `write_publication_record()` and the release-manifest generator from the
  same workflow and asserts the per-image `published` / `unknown` /
  `not_attempted` states plus `published`, `remote_verified`, `deployable` and
  `deployment_readiness.state` for every case above. Neither suite contacts a
  registry or needs credentials; CI runs both on pull requests and pushes to
  `main`.

### Partial publication (one image pushed, the other failed)

Backend and backup are pushed sequentially, so a run can end with the backend
`sha-<commit>` tag published and no backup image.

What the workflow does in that case:

1. Persists the backend digest to the run facts, step outputs and
   `release-manifest/partial-publication.json` **before** attempting the
   backup push.
2. Rewrites the record after each push: `partial` (one image up), `complete`
   (both up), or `failed` / `failed-digest-unknown` with `failed_image`,
   per-image `publication_state` (`published` / `unknown` / `not_attempted`),
   the matching `published` flag and `reconciliation_required: true`. A failed
   or digest-less push is recorded as `unknown`; it is never claimed as
   unpublished when a manifest may exist.
3. Still uploads the manifest artifact (`if: always()`), prints a
   **PARTIAL PUBLICATION — reconciliation required** block in the step
   summary, and fails the job.
4. Never deletes, retags, force-pushes or overwrites the image that *was*
   published. The immutable tag is the record of what happened.

Reconciliation procedure (deliberate, operator-driven, no force):

1. Download the `ocir-release-manifest-<sha>` artifact and read
   `partial-publication.json`; note which image is published and its exact
   digest.
2. Confirm the published tag still resolves to that digest
   (`docker manifest inspect <repo>:sha-<commit>`,
   `docker buildx imagetools inspect <repo>:sha-<commit>`) and that
   `org.opencontainers.image.revision` equals the source commit.
3. Fix the cause of the failed push (credentials, IAM policy, network,
   repository quota). Do not "fix" it by pointing the same tag at different
   bytes.
4. A plain re-dispatch will be refused by the overwrite guard while the
   published tag exists. That is intentional: there is no per-image retry
   input, so completing a partial publication is either a reviewed change
   that adds one, or a documented operator action recorded in the incident
   report. Deleting the published image to unblock the guard is forbidden.
5. If the published image itself is wrong, do not reuse its tag: land a new
   commit (new `sha-<commit>` tag) and publish that instead.
6. Pin nothing into production from a partial run. `compose.production.yaml`
   gets digests only from a run whose two images are `complete` and whose
   remote digest verification passed.
- **Rotation:** rotate `OCIR_AUTH_TOKEN` by issuing a new OCI auth token,
  updating the GitHub secret, and revoking the old token in OCI. Rotation
  does not affect the production instance principal.
