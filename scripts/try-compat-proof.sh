#!/usr/bin/env bash
set +x
set -euo pipefail
# No proof credential is inherited by child processes.
export -n IYI_TRY_COMPAT_TOKEN IYI_TRY_PROOF_TOKEN IYI_GUIDES_PROOF_TOKEN
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"

[[ $# == 0 ]] || { echo 'Usage: try-compat-proof.sh' >&2; exit 2; }
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Compatibility proof requires the main apply job.' >&2; exit 1; }
: "${IYI_TRY_COMPAT_TOKEN:?missing compatibility proof identity}"
: "${IYI_TRY_PROOF_SERVICE_URL:?missing compatibility proof service URL}"
: "${IYI_TRY_RUNNER_TAG_URL:?missing runner tag URL}"
[[ "$IYI_TRY_COMPAT_TOKEN" =~ ^[A-Za-z0-9._~+/-]+=*$ ]] || { echo 'Invalid compatibility proof identity.' >&2; exit 1; }
try_valid_run_url "$IYI_TRY_PROOF_SERVICE_URL" iyi-try-proof service || { echo 'Invalid compatibility proof service URL.' >&2; exit 1; }
try_valid_run_url "$IYI_TRY_RUNNER_TAG_URL" iyi-try-runner tag || { echo 'Invalid runner tag URL.' >&2; exit 1; }
budget=${TF_VAR_try_daily_runner_seconds:-}
if ! [[ "$budget" =~ ^[1-9][0-9]{0,9}$ ]] || (( budget > 2147483647 )); then
  echo 'Invalid or missing runner budget.' >&2; exit 1
fi
pin=$(try_fixture_commit try-runner) || { echo 'Invalid runner fixture pin.' >&2; exit 1; }
try_proof_init

tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/iyi-compat-proof.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
body="$tmp/body"
proof=$IYI_TRY_PROOF_SERVICE_URL

# Refuse the tag anonymously, and verify the retained proof service is private.
try_request public POST "$IYI_TRY_RUNNER_TAG_URL/execute" 403 "$body"
try_request public GET "$proof/health" 403 "$body"
try_request compat GET "$proof/health" 200 "$body"
jq -e '.status == "ok"' "$body" >/dev/null
try_request compat GET "$proof/api/v1/versions" 200 "$body"
jq -e '.versions[0].version == "0.22.0"' "$body" >/dev/null
try_request compat GET "$proof/api/v1/limits" 200 "$body"
jq -e --arg budget "$budget" '.client.ip == "unknown" and .client.source == "shared" and
  (.global.daily_runner_seconds | tostring) == $budget and .global.runner_slots == 1' "$body" >/dev/null
try_request compat POST "$proof/api/v1/run" 200 "$body" -H 'Content-Type: application/json' \
  --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}'
jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$body" >/dev/null

fixtures="https://raw.githubusercontent.com/iyilang/try/$pin/runner/fixtures"
try_request public GET "$fixtures/hostile.iyi" 200 "$tmp/hostile.iyi"
try_request public GET "$fixtures/expect-confined.txt" 200 "$tmp/expect-confined.txt"
jq -n --rawfile source "$tmp/hostile.iyi" '{source: $source, fresh: true}' >"$tmp/hostile-request.json"
try_request compat POST "$proof/api/v1/run" 200 "$body" -H 'Content-Type: application/json' \
  --data-binary @"$tmp/hostile-request.json"
python3 "$(dirname -- "${BASH_SOURCE[0]}")/check-try-probes.py" "$tmp/expect-confined.txt" "$body"
echo 'Compatibility proof passed.'
