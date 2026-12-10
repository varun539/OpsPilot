#!/usr/bin/env bash
# Shell-level tests for the OCIR publishing helpers in
# .github/workflows/publish-ocir.yml.
#
# The helpers are extracted from the workflow itself (not copied) so these
# tests fail if the workflow and its expected behaviour drift apart.
#
# No registry is contacted: `docker` is replaced by a fake executable on PATH.
#
# Covered:
#   * successful backend push   -> exactly one valid sha256 digest on stdout
#   * successful backup push     -> same, with progress text only on stderr
#   * docker push failure        -> helper fails, stdout empty
#   * push without a digest      -> helper fails, stdout empty
#   * malformed digest           -> helper fails, stdout empty
#   * pre-publish tag existence  -> only a clearly identified missing-manifest
#                                  response counts as "absent"; a generic/
#                                  bare 404, NAME_UNKNOWN (missing repository),
#                                  auth, 5xx, network and unrecognised failures
#                                  abort publishing.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKFLOW="${ROOT}/.github/workflows/publish-ocir.yml"
WORKDIR="$(mktemp -d)"
FAKE_BIN="${WORKDIR}/bin"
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

# --- fake docker -----------------------------------------------------------
mkdir -p "${FAKE_BIN}"
cat > "${FAKE_BIN}/docker" <<'FAKE_DOCKER'
#!/usr/bin/env bash
# Fake docker driven by FAKE_DOCKER_MODE. Real `docker push` writes progress
# to stderr and the digest line to stdout; the fake does the same so the
# helper is tested against realistic interleaving.
mode="${FAKE_DOCKER_MODE:-push-success}"

case "${1:-}" in
  push)
    ref="${2:-}"
    printf 'The push refers to repository [%s]\n' "${ref}" >&2
    printf '3f4e1a: Pushing [======>          ]  12.3MB/40.1MB\n' >&2
    printf '7a1c9b: Pushed\n' >&2
    case "${mode}" in
      push-success)
        printf 'sha-0123456789abcdef: digest: sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef size: 1234\n'
        exit 0
        ;;
      push-fail)
        printf 'denied: requested access to the resource is denied\n' >&2
        exit 1
        ;;
      push-missing-digest)
        printf 'sha-0123456789abcdef: Pushed\n'
        exit 0
        ;;
      push-malformed-digest)
        printf 'sha-0123456789abcdef: digest: sha256:not-a-real-digest size: 1234\n'
        exit 0
        ;;
      push-truncated-digest)
        printf 'sha-0123456789abcdef: digest: sha256:0123456789abcdef size: 1234\n'
        exit 0
        ;;
      push-two-digests)
        printf 'layer: digest: sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff\n'
        printf 'sha-0123456789abcdef: digest: sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef size: 1234\n'
        exit 0
        ;;
      *)
        printf 'unknown fake push mode: %s\n' "${mode}" >&2
        exit 99
        ;;
    esac
    ;;
  manifest)
    if [ "${2:-}" != "inspect" ]; then
      printf 'fake docker: unsupported manifest subcommand %s\n' "${2:-}" >&2
      exit 99
    fi
    ref="${3:-}"
    case "${mode}" in
      manifest-existing)
        printf '{"schemaVersion": 2, "manifests": []}\n'
        exit 0
        ;;
      manifest-absent)
        printf 'no such manifest: %s\n' "${ref}" >&2
        exit 1
        ;;
      manifest-absent-404)
        printf 'Error response from daemon: manifest for %s not found: manifest unknown\n' "${ref}" >&2
        exit 1
        ;;
      manifest-unauthorized)
        printf 'unauthorized: authentication required\n' >&2
        exit 1
        ;;
      manifest-forbidden)
        printf 'denied: requested access to the resource is denied\n' >&2
        exit 1
        ;;
      manifest-no-credentials)
        printf 'no basic auth credentials\n' >&2
        exit 1
        ;;
      manifest-server-error)
        printf 'received unexpected HTTP status: 500 Internal Server Error\n' >&2
        exit 1
        ;;
      manifest-timeout)
        printf 'Get "https://ocir.example.invalid/v2/opspilot/backend/manifests/sha-abc": net/http: request canceled (Client.Timeout exceeded while awaiting headers)\n' >&2
        exit 1
        ;;
      manifest-unrecognised)
        printf 'something entirely unexpected happened\n' >&2
        exit 1
        ;;
      manifest-generic-404)
        printf 'Error response from daemon: 404 Not Found\n' >&2
        exit 1
        ;;
      manifest-bare-404)
        printf '404\n' >&2
        exit 1
        ;;
      manifest-name-unknown)
        printf '{"errors":[{"code":"NAME_UNKNOWN","message":"repository name not known to registry"}]}\n' >&2
        exit 1
        ;;
      manifest-plain-not-found)
        printf 'manifest for %s not found\n' "${ref}" >&2
        exit 1
        ;;
      *)
        printf 'unknown fake manifest mode: %s\n' "${mode}" >&2
        exit 99
        ;;
    esac
    ;;
  *)
    printf 'fake docker: unsupported command %s\n' "${1:-}" >&2
    exit 99
    ;;
esac
FAKE_DOCKER
chmod +x "${FAKE_BIN}/docker"
export PATH="${FAKE_BIN}:${PATH}"

# --- extract the helpers from the workflow --------------------------------
# The run blocks in the YAML are indented by 10 spaces; strip exactly that
# much so the extracted shell is valid.
extract_function() {
  local name="$1"
  sed -n "/^          ${name}() {/,/^          }\$/p" "${WORKFLOW}" \
    | sed 's/^          //'
}

push_with_digest_src="$(extract_function push_with_digest)"
tag_state_src="$(extract_function tag_state)"

if [ -z "${push_with_digest_src}" ] || [ -z "${tag_state_src}" ]; then
  echo "ERROR: could not extract helper functions from ${WORKFLOW}" >&2
  exit 1
fi
eval "${push_with_digest_src}"
eval "${tag_state_src}"

if ! declare -F push_with_digest >/dev/null || ! declare -F tag_state >/dev/null; then
  echo "ERROR: extracted helpers did not define the expected functions" >&2
  exit 1
fi

COMMIT_TAG="sha-0123456789abcdef0123456789abcdef01234567"
export COMMIT_TAG

DIGEST_RE='^sha256:[a-f0-9]{64}$'
EXPECTED_DIGEST="sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

# --- push_with_digest ------------------------------------------------------
run_push() {
  # usage: run_push <mode> <label>
  # Sets PUSH_STDOUT, PUSH_STDERR, PUSH_STATUS.
  local mode="$1"
  local log_file="${WORKDIR}/$2-push.log"

  PUSH_STDOUT=""
  PUSH_STDERR=""
  PUSH_STATUS=0
  PUSH_STDOUT="$(FAKE_DOCKER_MODE="${mode}" push_with_digest "ocir.example/ns/opspilot/$2" "${log_file}" 2>"${WORKDIR}/$2.stderr")" \
    || PUSH_STATUS=$?
  PUSH_STDERR="$(cat "${WORKDIR}/$2.stderr")"
  PUSH_LOG="$(cat "${log_file}" 2>/dev/null || true)"
}

echo "== push_with_digest: successful backend push =="
run_push push-success backend
if [ "${PUSH_STATUS}" -eq 0 ]; then
  pass "successful push exits 0"
else
  fail "successful push exited ${PUSH_STATUS}"
fi
if [[ "${PUSH_STDOUT}" =~ ${DIGEST_RE} ]] && [ "${PUSH_STDOUT}" = "${EXPECTED_DIGEST}" ]; then
  pass "stdout is exactly the validated digest"
else
  fail "stdout was not the expected digest: '${PUSH_STDOUT}'"
fi
if [ "$(printf '%s' "${PUSH_STDOUT}" | wc -l | tr -d ' ')" -eq 0 ]; then
  pass "stdout is a single line with no trailing progress text"
else
  fail "stdout contains newlines or progress text"
fi
case "${PUSH_STDOUT}" in
  *Pushing*|*Pushed*|*repository*) fail "stdout contains push progress text: '${PUSH_STDOUT}'" ;;
  *) pass "stdout contains no push progress text" ;;
esac
case "${PUSH_STDERR}" in
  *Pushing*|*Pushed*) pass "push progress was replayed on stderr" ;;
  *) fail "push progress was not replayed on stderr" ;;
esac

echo "== push_with_digest: successful backup push =="
run_push push-success backup
if [ "${PUSH_STATUS}" -eq 0 ] && [ "${PUSH_STDOUT}" = "${EXPECTED_DIGEST}" ]; then
  pass "second (backup) push returns only its digest"
else
  fail "backup push returned status ${PUSH_STATUS} / stdout '${PUSH_STDOUT}'"
fi

echo "== push_with_digest: failing cases =="
run_push push-fail backend
if [ "${PUSH_STATUS}" -eq 1 ]; then
  pass "push failure returns exit code 1"
else
  fail "push failure returned ${PUSH_STATUS}, expected 1"
fi
if [ -z "${PUSH_STDOUT}" ]; then
  pass "push failure emits nothing on stdout"
else
  fail "push failure emitted '${PUSH_STDOUT}' on stdout"
fi
case "${PUSH_STDERR}" in
  *denied*) pass "push failure log was emitted on stderr" ;;
  *) fail "push failure log was not emitted on stderr" ;;
esac

run_push push-missing-digest backend
if [ "${PUSH_STATUS}" -eq 2 ] && [ -z "${PUSH_STDOUT}" ]; then
  pass "missing digest fails (exit 2) with empty stdout"
else
  fail "missing digest returned ${PUSH_STATUS} / stdout '${PUSH_STDOUT}'"
fi

run_push push-malformed-digest backend
if [ "${PUSH_STATUS}" -eq 2 ] && [ -z "${PUSH_STDOUT}" ]; then
  pass "malformed digest fails (exit 2) with empty stdout"
else
  fail "malformed digest returned ${PUSH_STATUS} / stdout '${PUSH_STDOUT}'"
fi

run_push push-truncated-digest backend
if [ "${PUSH_STATUS}" -eq 2 ] && [ -z "${PUSH_STDOUT}" ]; then
  pass "truncated (non-64-hex) digest fails (exit 2)"
else
  fail "truncated digest returned ${PUSH_STATUS} / stdout '${PUSH_STDOUT}'"
fi

run_push push-two-digests backend
if [ "${PUSH_STATUS}" -eq 0 ] && [ "${PUSH_STDOUT}" = "${EXPECTED_DIGEST}" ]; then
  pass "the last digest line is selected (no concatenation)"
else
  fail "multi-digest output returned ${PUSH_STATUS} / stdout '${PUSH_STDOUT}'"
fi

# --- tag_state -------------------------------------------------------------
run_tag_state() {
  # usage: run_tag_state <mode>; sets STATE_STDOUT/STATE_STATUS
  local mode="$1"
  STATE_STDOUT=""
  STATE_STATUS=0
  STATE_STDOUT="$(FAKE_DOCKER_MODE="${mode}" tag_state "ocir.example/ns/opspilot/backend" 2>"${WORKDIR}/tag_state.stderr")" \
    || STATE_STATUS=$?
  STATE_STDERR="$(cat "${WORKDIR}/tag_state.stderr")"
}

echo "== tag_state: fail-closed existence check =="
run_tag_state manifest-absent
if [ "${STATE_STATUS}" -eq 0 ] && [ "${STATE_STDOUT}" = "absent" ]; then
  pass "explicit 'no such manifest' means the tag is available"
else
  fail "manifest-absent returned ${STATE_STATUS} / '${STATE_STDOUT}'"
fi

run_tag_state manifest-absent-404
if [ "${STATE_STATUS}" -eq 0 ] && [ "${STATE_STDOUT}" = "absent" ]; then
  pass "explicit 404 / manifest unknown means the tag is available"
else
  fail "manifest-absent-404 returned ${STATE_STATUS} / '${STATE_STDOUT}'"
fi

run_tag_state manifest-existing
if [ "${STATE_STATUS}" -eq 0 ] && [ "${STATE_STDOUT}" = "existing" ]; then
  pass "an existing manifest is reported so publication is refused"
else
  fail "manifest-existing returned ${STATE_STATUS} / '${STATE_STDOUT}'"
fi

for mode in manifest-unauthorized manifest-forbidden manifest-no-credentials; do
  run_tag_state "${mode}"
  if [ "${STATE_STATUS}" -eq 2 ] && [ -z "${STATE_STDOUT}" ]; then
    pass "${mode} fails closed (exit 2) instead of meaning 'absent'"
  else
    fail "${mode} returned ${STATE_STATUS} / '${STATE_STDOUT}'"
  fi
done

for mode in manifest-server-error manifest-timeout manifest-unrecognised manifest-generic-404 manifest-bare-404; do
  run_tag_state "${mode}"
  if [ "${STATE_STATUS}" -eq 3 ] && [ -z "${STATE_STDOUT}" ]; then
    pass "${mode} fails closed (exit 3) instead of meaning 'absent'"
  else
    fail "${mode} returned ${STATE_STATUS} / '${STATE_STDOUT}'"
  fi
done

# A missing repository (NAME_UNKNOWN) is not a missing tag.
run_tag_state manifest-name-unknown
if [ "${STATE_STATUS}" -eq 4 ] && [ -z "${STATE_STDOUT}" ]; then
  pass "manifest-name-unknown fails closed (exit 4) instead of meaning 'absent'"
else
  fail "manifest-name-unknown returned ${STATE_STATUS} / '${STATE_STDOUT}'"
fi

# A manifest-specific 'not found' is still a clearly identified absence.
run_tag_state manifest-plain-not-found
if [ "${STATE_STATUS}" -eq 0 ] && [ "${STATE_STDOUT}" = "absent" ]; then
  pass "'manifest for <ref> not found' means the tag is available"
else
  fail "manifest-plain-not-found returned ${STATE_STATUS} / '${STATE_STDOUT}'"
fi

# The classifier must never accept a bare 404 as proof of absence.
if grep -qE '\*"404"\*' "${WORKFLOW}"; then
  fail "tag_state still matches a bare 404 substring"
else
  pass "tag_state does not treat a bare 404 as absence"
fi

echo
if [ "${FAILURES}" -ne 0 ]; then
  echo "RESULT: ${FAILURES} of ${CHECKS} checks failed" >&2
  exit 1
fi
echo "RESULT: all ${CHECKS} checks passed"
