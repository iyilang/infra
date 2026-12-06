#!/usr/bin/env bash
set +x
set -euo pipefail
export -n IYI_TRY_COMPAT_TOKEN IYI_TRY_PROOF_TOKEN IYI_GUIDES_PROOF_TOKEN
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"

service=${1:-}
[[ $# == 1 && ( "$service" == iyi-try-runner || "$service" == iyi-try || "$service" == iyi-guides ) ]] || {
  echo 'Usage: try-live-smoke.sh iyi-try-runner|iyi-try|iyi-guides' >&2; exit 2;
}
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Promotion smoke requires the main apply job.' >&2; exit 1; }
try_proof_init
budget=${TF_VAR_try_daily_runner_seconds:-}
if ! [[ "$budget" =~ ^[1-9][0-9]{0,9}$ ]] || (( budget > 2147483647 )); then
  echo 'Invalid or missing runner budget.' >&2; exit 1
fi

describe_url() {
  gcloud run services describe "$1" --project=iyi-lang --region=us-central1 --format='value(status.url)'
}
# A supplied but empty or noncanonical URL is an error, never a fallback.
if [[ ${IYI_TRY_DIRECT_URL+x} ]]; then
  front=$IYI_TRY_DIRECT_URL
elif [[ ${IYI_GUIDES_API_URL+x} ]]; then
  front=$IYI_GUIDES_API_URL
else
  front=$(describe_url iyi-try) || { echo 'Try service URL unavailable.' >&2; exit 1; }
fi
if [[ ${IYI_GUIDES_API_URL+x} && "$IYI_GUIDES_API_URL" != "$front" ]]; then
  echo 'Try direct and Guides API URLs disagree.' >&2; exit 1
fi
if [[ ${IYI_TRY_RUNNER_URL+x} ]]; then
  runner=$IYI_TRY_RUNNER_URL
else
  runner=$(describe_url iyi-try-runner) || { echo 'Runner service URL unavailable.' >&2; exit 1; }
fi
try_valid_run_url "$front" iyi-try service || { echo 'Invalid Try service URL.' >&2; exit 1; }
try_valid_run_url "$runner" iyi-try-runner service || { echo 'Invalid runner service URL.' >&2; exit 1; }
if [[ ${IYI_GUIDES_DIRECT_URL+x} ]]; then
  guides=$IYI_GUIDES_DIRECT_URL
  try_valid_run_url "$guides" iyi-guides service || { echo 'Invalid Guides service URL.' >&2; exit 1; }
elif [[ "$service" == iyi-guides ]]; then
  guides=$(describe_url iyi-guides) || { echo 'Guides service URL unavailable.' >&2; exit 1; }
  try_valid_run_url "$guides" iyi-guides service || { echo 'Invalid Guides service URL.' >&2; exit 1; }
fi
if [[ "$service" == iyi-guides ]]; then
  guides_commit=$(try_fixture_commit guides) || { echo 'Invalid Guides image pin.' >&2; exit 1; }
fi

tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/iyi-live-smoke.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
body="$tmp/body"
if [[ "$service" == iyi-try ]]; then
  # The service template is available to the deploy identity; revisions are not.
  gcloud run services describe iyi-try --project=iyi-lang --region=us-central1 --format=json >"$tmp/service.json"
  jq -e --arg runner "$runner" '
    (.spec.template.spec.containers // .template.containers) as $containers |
    [$containers[]?.env[]? | select(.name == "RUNNER_URL") | .value] == [$runner]
  ' "$tmp/service.json" >/dev/null || { echo 'Promoted Try front does not use the canonical runner URL.' >&2; exit 1; }
fi

try_request public POST "$runner/execute" 403 "$body"
try_request public GET "$front/health" 200 "$body"
jq -e '.status == "ok"' "$body" >/dev/null
try_request public GET "$front/api/v1/versions" 200 "$body"
jq -e '.versions[0].version == "0.22.0"' "$body" >/dev/null

if [[ "$service" == iyi-try ]]; then
  try_request public GET "$front/openapi.json" 200 "$body"
  jq -e '.openapi | type == "string"' "$body" >/dev/null
  try_request public GET "$front/api/v1/limits" 200 "$body"
  jq -e --arg budget "$budget" '.client.ip == "unknown" and .client.source == "shared" and
    (.global.daily_runner_seconds | tostring) == $budget and .global.runner_slots == 1' "$body" >/dev/null
  try_request public GET "$front/api/v1/limits" 200 "$body" \
    -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  jq -e --arg budget "$budget" '.client.ip == "unknown" and .client.source == "shared" and
    (.global.daily_runner_seconds | tostring) == $budget and .global.runner_slots == 1' "$body" >/dev/null
fi
if [[ "$service" == iyi-guides ]]; then
  try_request public GET "$guides/health" 200 "$body"
  [[ "$(<"$body")" == ok ]] || { echo 'Guides health failed.' >&2; exit 1; }
  try_request public GET "$guides/" 200 "$body"
  [[ -s "$body" ]] || { echo 'Guides home is empty.' >&2; exit 1; }
  try_request public GET "$guides/guides.json" 200 "$body" -H 'Cache-Control: no-cache'
  jq -e --arg commit "$guides_commit" '.commit == $commit' "$body" >/dev/null || {
    echo 'Guides content does not match the image pin.' >&2; exit 1;
  }
fi
# The Guides API is the live Try service, never the Guides Cloud Run origin.
try_request public POST "$front/api/v1/run" 200 "$body" -H 'Content-Type: application/json' \
  --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}'
jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$body" >/dev/null || {
  echo 'Try example execution failed.' >&2; exit 1;
}
echo "Promotion smoke passed for $service."
