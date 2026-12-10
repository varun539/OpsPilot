#!/usr/bin/env bash
# Publication-state and deployment-readiness tests for the OCIR publishing
# workflow.
#
# The two code paths under test are extracted from
# .github/workflows/publish-ocir.yml itself (not copied), so these tests fail
# if the workflow drifts from the behaviour asserted here:
#
#   * write_publication_record()  -> per-image publication_state in
#                                    release-manifest/partial-publication.json
#   * the release-manifest generator -> published / remote_verified /
#                                    deployable / deployment_readiness.state
#
# No registry is contacted, no credentials are read and no Docker daemon or
# image is used: the generator only consumes a facts file and the partial
# publication record.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKFLOW="${ROOT}/.github/workflows/publish-ocir.yml"
WORKDIR="$(mktemp -d)"
FAILURES=0
CHECKS=0

cleanup() {
  rm -rf "${WORKDIR}"
}
trap cleanup EXIT

if [ ! -f "${WORKFLOW}" ]; then
  echo "ERROR: workflow not found: ${WORKFLOW}" >&2
  exit 1
fi

pass() {
  CHECKS=$((CHECKS + 1))
  printf 'PASS: %s\n' "$1"
}

fail() {
  CHECKS=$((CHECKS + 1))
  FAILURES=$((FAILURES + 1))
  printf 'FAIL: %s\n' "$1" >&2
}

# --- extract the code under test from the workflow ------------------------
# Run blocks are indented by 10 spaces; strip exactly that much.

# write_publication_record() contains a Python heredoc whose dict literals also
# close with a 10-space-indented '}'. The real end of the shell function is the
# '}' immediately after the heredoc terminator 'PY'.
extract_write_publication_record() {
  awk '
    /^          write_publication_record\(\) \{/ { inside = 1 }
    inside {
      print
      if ($0 ~ /^          \}$/ && prev ~ /^          PY$/) exit
      prev = $0
    }
  ' "${WORKFLOW}" | sed 's/^          //'
}

# write_publication_summary() closes with a single 10-space-indented '}'.
extract_publication_summary() {
  awk '
    /^          write_publication_summary\(\) \{/ { inside = 1 }
    inside {
      print
      if ($0 ~ /^          \}$/) exit
    }
  ' "${WORKFLOW}" | sed 's/^          //'
}

# The manifest generator starts at its heredoc invocation and ends at 'PY'.
extract_manifest_generator() {
  awk '
    /python3 - <<.PY.$/ { if ($0 ~ /BUILD_TIMESTAMP=/) { inside = 1; next } }
    inside && /^          PY$/ { exit }
    inside { print }
  ' "${WORKFLOW}" | sed 's/^          //'
}

extract_optional_publish_guard() {
  sed -n '/^          skip_publish_without_configuration() {/,/^          }$/p' "${WORKFLOW}" \
    | sed 's/^          //'
}

write_record_src="$(extract_write_publication_record)"
manifest_src="$(extract_manifest_generator)"
summary_src="$(extract_publication_summary)"
publish_guard_src="$(extract_optional_publish_guard)"

if [ -z "${write_record_src}" ] || [ -z "${manifest_src}" ] || [ -z "${summary_src}" ] || [ -z "${publish_guard_src}" ]; then
  echo "ERROR: could not extract helpers from ${WORKFLOW}" >&2
  exit 1
fi

if grep -Fq "          BUILD_TIMESTAMP=\"\${build_timestamp}\" python3 - <<'PY'" "${WORKFLOW}"; then
  pass "manifest generator uses a quoted heredoc"
else
  fail "manifest generator must use a quoted heredoc to prevent shell expansion"
fi

MANIFEST_GENERATOR="${WORKDIR}/manifest_generator.py"
printf '%s\n' "${manifest_src}" > "${MANIFEST_GENERATOR}"
python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' \
  "${MANIFEST_GENERATOR}" || {
  echo "ERROR: extracted manifest generator is not valid Python" >&2
  exit 1
}

eval "${write_record_src}"
if ! declare -F write_publication_record >/dev/null; then
  echo "ERROR: extracted helper did not define write_publication_record" >&2
  exit 1
fi
eval "${summary_src}"
if ! declare -F write_publication_summary >/dev/null; then
  echo "ERROR: extracted helper did not define write_publication_summary" >&2
  exit 1
fi
eval "${publish_guard_src}"
if ! declare -F skip_publish_without_configuration >/dev/null; then
  echo "ERROR: extracted helper did not define skip_publish_without_configuration" >&2
  exit 1
fi

SHA="0123456789abcdef0123456789abcdef01234567"
TAG="sha-${SHA}"
TS="2026-01-01T00:00:00Z"
BACKEND_REPO="ocir.example.invalid/ns/opspilot/backend"
BACKUP_REPO="ocir.example.invalid/ns/opspilot/backup"
BACKEND_DIGEST="sha256:1111111111111111111111111111111111111111111111111111111111111111"
BACKUP_DIGEST="sha256:2222222222222222222222222222222222222222222222222222222222222222"

prepare_case() {
  local dir="$1"
  mkdir -p "${dir}/release-manifest"
  : > "${dir}/ocir-pipeline-facts.env"
  echo "build_timestamp=${TS}" >> "${dir}/ocir-pipeline-facts.env"
}

add_facts() {
  local dir="$1"
  shift
  printf '%s\n' "$@" >> "${dir}/ocir-pipeline-facts.env"
}

# Write the partial-publication record using the extracted workflow helper.
make_record() {
  local dir="$1"
  local status="$2"
  local failed_image="$3"
  (
    export FACTS_FILE="${dir}/ocir-pipeline-facts.env"
    export PUBLICATION_FILE="${dir}/release-manifest/partial-publication.json"
    export COMMIT_TAG="${TAG}"
    export COMMIT_SHA="${SHA}"
    export BACKEND_REPO BACKUP_REPO
    export build_timestamp="${TS}"
    write_publication_record "${status}" "${failed_image}" >/dev/null
  )
}

# Generate the release manifest from the recorded facts/partial record.
make_manifest() {
  local dir="$1"
  local publish="$2"
  (
    cd "${dir}"
    export RUNNER_TEMP="${dir}"
    export MODE
    MODE=$([ "${publish}" = "true" ] && echo "publish" || echo "validate-only")
    export PUBLISH="${publish}"
    export COMMIT_SHA="${SHA}"
    export COMMIT_TAG="${TAG}"
    export BACKEND_REPO BACKUP_REPO
    export BUILD_TIMESTAMP="${TS}"
    python3 "${MANIFEST_GENERATOR}" >/dev/null
  )
}

# fact() mirrors the workflow's facts lookup so the extracted summary function
# can be executed against fixture facts files without Docker or a registry.
fact() {
  local value
  value="$(grep "^$1=" "${FACTS_FILE}" 2>/dev/null | tail -n1 | cut -d= -f2- || true)"
  if [ -z "${value}" ]; then value="$2"; fi
  printf '%s' "${value}"
}

assert_contains() {
  local file="$1"
  local needle="$2"
  local label="$3"
  if grep -qF -- "${needle}" "${file}"; then
    pass "${label}"
  else
    fail "${label}: expected to find '${needle}'"
  fi
}

assert_not_contains() {
  local file="$1"
  local needle="$2"
  local label="$3"
  if grep -qF -- "${needle}" "${file}"; then
    fail "${label}: must not contain '${needle}'"
  else
    pass "${label}"
  fi
}

# Run the workflow's summary section exactly as the job does: the readiness
# values and per-image publication states are read back from the generated
# manifest, not supplied by the caller.
render_summary() {
  local dir="$1"
  local manifest="$2"
  local backend_state backup_state remote deployable state
  {
    read -r state
    read -r remote
    read -r deployable
    read -r backend_state
    read -r backup_state
  } <<< "$(python3 -c '
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
print(m["deployment_readiness"]["state"])
print(str(bool(m.get("remote_verified"))).lower())
print(str(bool(m.get("deployable"))).lower())
print(m["images"]["backend"]["publication_state"])
print(m["images"]["backup"]["publication_state"])
' "${manifest}")"
  FACTS_FILE="${dir}/ocir-pipeline-facts.env"
  COMMIT_TAG="${TAG}"
  BACKEND_REPO="${BACKEND_REPO}"
  BACKUP_REPO="${BACKUP_REPO}"
  write_publication_summary \
    "${backend_state}" "${backup_state}" "${remote}" "${deployable}" "failed"
}

# assert_manifest <manifest> <python expression over `m`> <expected> <label>
assert_manifest() {
  local manifest="$1"
  local expr="$2"
  local expected="$3"
  local label="$4"
  local actual
  actual="$(python3 -c "import json, sys; m = json.load(open(sys.argv[1], encoding='utf-8')); print(${expr})" "${manifest}")"
  if [ "${actual}" = "${expected}" ]; then
    pass "${label}"
  else
    fail "${label}: expected '${expected}', got '${actual}'"
  fi
}

# --- optional publish configuration guard ----------------------------------

echo "== optional publishing: missing configuration falls back to validation =="
GITHUB_OUTPUT="${WORKDIR}/publish-output.env"
export GITHUB_OUTPUT
OCIR_REGISTRY_PRESENT=true
OCIR_NAMESPACE_PRESENT=true
OCIR_USERNAME_PRESENT=true
OCIR_AUTH_TOKEN_PRESENT=false
if skip_publish_without_configuration; then
  pass "missing credentials skip publishing without failing validation"
else
  fail "missing credentials did not skip publishing"
fi
assert_contains "${GITHUB_OUTPUT}" "publish=false" "missing credentials disable publishing"
assert_contains "${GITHUB_OUTPUT}" "mode=validate-only" "missing credentials select validation-only mode"
assert_contains "${GITHUB_OUTPUT}" "publish_skipped=true" "missing credentials are marked as a skipped publish"

: > "${GITHUB_OUTPUT}"
OCIR_AUTH_TOKEN_PRESENT=true
if skip_publish_without_configuration; then
  fail "complete configuration unexpectedly skipped publishing"
else
  pass "complete configuration continues to publishing preflight"
fi
if [ ! -s "${GITHUB_OUTPUT}" ]; then
  pass "complete configuration does not write skip outputs"
else
  fail "complete configuration wrote skip outputs"
fi

# --- write_publication_record ---------------------------------------------

echo "== per-image publication state: complete publication =="
CASE="${WORKDIR}/complete"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published"
make_record "${CASE}" "complete" ""
RECORD="${CASE}/release-manifest/partial-publication.json"
assert_manifest "${RECORD}" 'm["images"]["backend"]["publication_state"]' "published" "complete: backend is published"
assert_manifest "${RECORD}" 'm["images"]["backup"]["publication_state"]' "published" "complete: backup is published"
assert_manifest "${RECORD}" 'm["images"]["backend"]["published"]' "True" "complete: backend published flag is true"

echo "== per-image publication state: missing/malformed digest is unknown =="
CASE="${WORKDIR}/digest-unknown"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed-digest-unknown" "backend"
RECORD="${CASE}/release-manifest/partial-publication.json"
assert_manifest "${RECORD}" 'm["images"]["backend"]["publication_state"]' "unknown" "missing digest: backend is unknown, not unpublished"
assert_manifest "${RECORD}" 'm["images"]["backend"]["published"]' "False" "missing digest: backend published flag is false"
assert_manifest "${RECORD}" 'm["images"]["backend"]["digest"]' "" "missing digest: backend has no digest"
assert_manifest "${RECORD}" 'm["images"]["backup"]["publication_state"]' "not_attempted" "missing digest: backup is not_attempted"
assert_manifest "${RECORD}" 'm["reconciliation_required"]' "True" "missing digest: reconciliation is required"

echo "== per-image publication state: failed/ambiguous push is unknown =="
CASE="${WORKDIR}/push-failed"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed" "backend"
RECORD="${CASE}/release-manifest/partial-publication.json"
assert_manifest "${RECORD}" 'm["images"]["backend"]["publication_state"]' "unknown" "failed push: backend is unknown, not unpublished"
assert_manifest "${RECORD}" 'm["status"]' "failed" "failed push: record status is failed"

echo "== per-image publication state: partial publication =="
CASE="${WORKDIR}/partial"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_publication=unknown"
make_record "${CASE}" "failed" "backup"
RECORD="${CASE}/release-manifest/partial-publication.json"
assert_manifest "${RECORD}" 'm["images"]["backend"]["publication_state"]' "published" "partial: backend stays published"
assert_manifest "${RECORD}" 'm["images"]["backup"]["publication_state"]' "unknown" "partial: backup is unknown, not unpublished"
assert_manifest "${RECORD}" 'm["images"]["backend"]["published"]' "True" "partial: backend published flag is true"
assert_manifest "${RECORD}" 'm["images"]["backup"]["published"]' "False" "partial: backup published flag is false"

# --- release manifest: publication vs deployment readiness -----------------

echo "== manifest: validate-only run =="
CASE="${WORKDIR}/validate-only"
prepare_case "${CASE}"
add_facts "${CASE}" "runner_arch=aarch64" "arch_validation=passed"
make_manifest "${CASE}" "false"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "False" "validate-only: not published"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "False" "validate-only: not remotely verified"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "validate-only: not deployable"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["state"]' "not-attempted" "validate-only: state is not-attempted"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "not_attempted" "validate-only: backend not attempted"

echo "== manifest: both pushes succeeded with digest capture =="
CASE="${WORKDIR}/published"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "True" "published: both images published"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["digest"]' "${BACKEND_DIGEST}" "published: backend digest recorded"
assert_manifest "${MANIFEST}" 'm["images"]["backup"]["reference"]' "${BACKUP_REPO}@${BACKUP_DIGEST}" "published: backup reference recorded"

echo "== manifest: both pushes succeeded but remote verification missing =="
CASE="${WORKDIR}/not-verified"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "True" "not-verified: images are published"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "False" "not-verified: remote_verified is false"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "not-verified: deployable is false"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["state"]' "published-not-verified" "not-verified: state is published-not-verified"
assert_manifest "${MANIFEST}" 'len(m["deployment_readiness"]["blockers"]) > 0' "True" "not-verified: blockers are recorded"

echo "== manifest: both pushes succeeded and remote verification passed =="
CASE="${WORKDIR}/verified"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published" \
  "remote_digest_verify=passed" \
  "remote_metadata_verify=passed" \
  "remote_smoke=passed" \
  "remote_verify=passed"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "True" "verified: images are published"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "True" "verified: remote_verified is true"
assert_manifest "${MANIFEST}" 'm["deployable"]' "True" "verified: deployable is true"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["state"]' "deployable" "verified: state is deployable"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["blockers"]' "[]" "verified: no blockers"

echo "== manifest: remote digest passed but metadata/smoke failed =="
CASE="${WORKDIR}/metadata-failed"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published" \
  "remote_digest_verify=passed"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "True" "metadata-failed: still published"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "False" "metadata-failed: not remotely verified"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "metadata-failed: not deployable"

echo "== manifest: successful push with missing/malformed digest =="
CASE="${WORKDIR}/manifest-digest-unknown"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed-digest-unknown" "backend"
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "False" "digest-unknown: published is false"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "unknown" "digest-unknown: backend state is unknown"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["reference"]' "" "digest-unknown: no reference is emitted"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "digest-unknown: not deployable"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["state"]' "publication-incomplete" "digest-unknown: state is publication-incomplete"

echo "== manifest: failed/ambiguous push =="
CASE="${WORKDIR}/manifest-push-failed"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed" "backend"
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "False" "push-failed: published is false"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "unknown" "push-failed: backend state is unknown"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "False" "push-failed: remote_verified is false"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "push-failed: deployable is false"

echo "== manifest: partial publication (one known, one unknown) =="
CASE="${WORKDIR}/manifest-partial"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_publication=unknown"
make_record "${CASE}" "failed" "backup"
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["published"]' "False" "partial: published is false"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "published" "partial: backend published"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["digest"]' "${BACKEND_DIGEST}" "partial: backend digest retained"
assert_manifest "${MANIFEST}" 'm["images"]["backup"]["publication_state"]' "unknown" "partial: backup unknown"
assert_manifest "${MANIFEST}" 'm["images"]["backup"]["digest"]' "" "partial: backup has no digest"
assert_manifest "${MANIFEST}" 'm["remote_verified"]' "False" "partial: remote_verified is false"
assert_manifest "${MANIFEST}" 'm["deployable"]' "False" "partial: deployable is false"
assert_manifest "${MANIFEST}" 'm["deployment_readiness"]["state"]' "publication-incomplete" "partial: state is publication-incomplete"

# --- workflow summary ------------------------------------------------------
# The summary reads the per-image publication_state (plus
# published/remote_verified/deployable) back from the generated manifest, so
# the values above are exactly what it prints.
echo "== summary: backend push fails with non-zero exit and no digest =="
CASE="${WORKDIR}/summary-push-failed"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed" "backend"
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "unknown" "failed push: manifest records backend publication_state=unknown"
assert_manifest "${MANIFEST}" 'm["published"]' "False" "failed push: manifest does not claim published"
render_summary "${CASE}" "${MANIFEST}" > "${CASE}/summary.txt"
SUMMARY="${CASE}/summary.txt"
assert_contains "${SUMMARY}" "PUBLICATION STATE UNKNOWN — DO NOT ASSUME UNPUBLISHED" "failed push: summary shows the unknown-publication warning"
assert_contains "${SUMMARY}" "A push was attempted in this run" "failed push: summary states a push was attempted"
assert_contains "${SUMMARY}" "may exist in OCIR" "failed push: summary warns the image may exist"
assert_contains "${SUMMARY}" "prove the image is absent" "failed push: summary does not assume the image is absent"
assert_contains "${SUMMARY}" "Reconcile against the registry" "failed push: summary requires reconciliation"
assert_contains "${SUMMARY}" "final registry state unknown" "failed push: summary labels the image state unknown"
assert_not_contains "${SUMMARY}" "Nothing was published" "failed push: summary never claims nothing was published"
assert_not_contains "${SUMMARY}" "No publication was attempted" "failed push: summary never claims publication was not attempted"
assert_not_contains "${SUMMARY}" "authoritative — remote verification passed" "failed push: summary makes no authoritative claim"

echo "== summary: backend push reports success but no valid digest =="
CASE="${WORKDIR}/summary-digest-unknown"
prepare_case "${CASE}"
add_facts "${CASE}" "backend_publication=unknown"
make_record "${CASE}" "failed-digest-unknown" "backend"
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["publication_state"]' "unknown" "digest-unknown: manifest records backend publication_state=unknown"
assert_manifest "${MANIFEST}" 'm["images"]["backend"]["digest"]' "" "digest-unknown: manifest records no digest"
render_summary "${CASE}" "${MANIFEST}" > "${CASE}/summary.txt"
SUMMARY="${CASE}/summary.txt"
assert_contains "${SUMMARY}" "PUBLICATION STATE UNKNOWN — DO NOT ASSUME UNPUBLISHED" "digest-unknown: summary shows the unknown-publication warning"
assert_contains "${SUMMARY}" "may exist in OCIR" "digest-unknown: summary warns the image may exist"
assert_contains "${SUMMARY}" "Reconcile against the registry" "digest-unknown: summary requires reconciliation"
assert_not_contains "${SUMMARY}" "Nothing was published" "digest-unknown: summary never claims nothing was published"
assert_not_contains "${SUMMARY}" "No publication was attempted" "digest-unknown: summary never claims publication was not attempted"
assert_not_contains "${SUMMARY}" "authoritative — remote verification passed" "digest-unknown: summary makes no authoritative claim"
assert_not_contains "${SUMMARY}" "${BACKEND_REPO}@sha256:" "digest-unknown: summary invents no digest reference"

echo "== summary: no surprise banners when both images are not_attempted =="
CASE="${WORKDIR}/summary-not-attempted"
prepare_case "${CASE}"
make_manifest "${CASE}" "false"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
render_summary "${CASE}" "${MANIFEST}" > "${CASE}/summary.txt"
SUMMARY="${CASE}/summary.txt"
assert_contains "${SUMMARY}" "No publication was attempted in this run" "not-attempted: summary states no publication was attempted"
assert_not_contains "${SUMMARY}" "PUBLICATION STATE UNKNOWN" "not-attempted: summary shows no unknown warning"
assert_not_contains "${SUMMARY}" "authoritative" "not-attempted: summary claims no authoritative reference"

echo "== summary: both published but not remotely verified =="
CASE="${WORKDIR}/summary-not-verified"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
render_summary "${CASE}" "${MANIFEST}" > "${CASE}/summary.txt"
SUMMARY="${CASE}/summary.txt"
assert_contains "${SUMMARY}" "PUBLISHED — NOT VERIFIED — DO NOT DEPLOY" "not-verified: summary shows the do-not-deploy banner"
assert_contains "${SUMMARY}" "${BACKEND_REPO}@${BACKEND_DIGEST}" "not-verified: summary lists the captured digest"
assert_not_contains "${SUMMARY}" "authoritative — remote verification passed" "not-verified: digest references are not called authoritative"
assert_not_contains "${SUMMARY}" "Nothing was published" "not-verified: summary never claims nothing was published"

echo "== summary: both published and remotely verified =="
CASE="${WORKDIR}/summary-verified"
prepare_case "${CASE}"
add_facts "${CASE}" \
  "backend_digest=${BACKEND_DIGEST}" \
  "backend_publication=published" \
  "backup_digest=${BACKUP_DIGEST}" \
  "backup_publication=published" \
  "remote_digest_verify=passed" \
  "remote_metadata_verify=passed" \
  "remote_smoke=passed"
make_record "${CASE}" "complete" ""
make_manifest "${CASE}" "true"
MANIFEST="${CASE}/release-manifest/release-manifest.json"
render_summary "${CASE}" "${MANIFEST}" > "${CASE}/summary.txt"
SUMMARY="${CASE}/summary.txt"
assert_contains "${SUMMARY}" "authoritative — remote verification passed" "verified: references are authoritative only after remote verification"
assert_contains "${SUMMARY}" "${BACKUP_REPO}@${BACKUP_DIGEST}" "verified: summary lists both digests"
assert_not_contains "${SUMMARY}" "PUBLISHED — NOT VERIFIED" "verified: no do-not-deploy banner"
assert_not_contains "${SUMMARY}" "Nothing was published" "verified: summary never claims nothing was published"

echo "== workflow summary gating =="
if grep -q 'PUBLISHED — NOT VERIFIED — DO NOT DEPLOY' "${WORKFLOW}"; then
  pass "summary shows PUBLISHED — NOT VERIFIED — DO NOT DEPLOY when applicable"
else
  fail "summary is missing the PUBLISHED — NOT VERIFIED — DO NOT DEPLOY banner"
fi

if grep -q 'authoritative — remote verification passed' "${WORKFLOW}"; then
  pass "summary only calls references authoritative after remote verification"
else
  fail "summary does not gate 'authoritative' on remote verification"
fi

if grep -q 'Published digest references (authoritative)' "${WORKFLOW}"; then
  fail "summary still labels digest references unconditionally authoritative"
else
  pass "summary no longer labels digest references unconditionally authoritative"
fi

if grep -q 'deployment_readiness' "${WORKFLOW}" && grep -q 'readiness_deployable' "${WORKFLOW}"; then
  pass "summary derives readiness values from the manifest"
else
  fail "summary does not derive readiness values from the manifest"
fi

echo
if [ "${FAILURES}" -ne 0 ]; then
  echo "RESULT: ${FAILURES} of ${CHECKS} checks failed" >&2
  exit 1
fi
echo "RESULT: all ${CHECKS} checks passed"
