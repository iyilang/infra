#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"

[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Compatibility proof requires the main apply job.' >&2; exit 1; }
kind=${1:-}
[[ $# == 1 && ( "$kind" == old || "$kind" == new ) ]] || { echo 'Usage: try-compat-proof.sh old|new' >&2; exit 2; }
: "${IYI_TRY_COMPAT_TOKEN:?missing compatibility proof identity}"
stage="${RUNNER_TEMP:?missing runner temp}/iyi-try-stage.json"
url=$(jq -er --arg kind "$kind" '.proof[$kind + "_url"] | strings' "$stage")
if [[ "$kind" == old ]]; then suffix=o; else suffix=n; fi
[[ "$url" =~ ^https://t[0-9a-f]{24}${suffix}---iyi-try-proof-[a-z0-9.-]+\.run\.app$ ]] || {
  echo 'Invalid compatibility proof URL.' >&2; exit 1;
}
pin=$(jq -er '.fixtures_commit | select(test("^[0-9a-f]{40}$"))' "$stage")
expected_pin=$(jq -er '."try-runner".commit | select(test("^[0-9a-f]{40}$"))' deploy/images.json)
[[ "$pin" == "$expected_pin" ]] || { echo 'Compatibility fixture pin differs from the release.' >&2; exit 1; }
deadline=${IYI_TRY_PROOF_DEADLINE:-$(( $(date +%s) + 300 ))}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

request() {
  local method=$1 endpoint=$2 rc status remaining max_time
  shift 2
  remaining=$((deadline - $(date +%s)))
  (( remaining > 0 )) || { echo 'Compatibility proof deadline expired.' >&2; return 1; }
  max_time=30
  (( remaining < max_time )) && max_time=$remaining
  rc=0
  status=$(printf 'header = "Authorization: Bearer %s"\n' "$IYI_TRY_COMPAT_TOKEN" |
    command curl --silent --show-error --connect-timeout 5 --max-time "$max_time" --config - \
      --output "$tmp/body" --write-out '%{http_code}' --request "$method" "$@" "$url$endpoint") || rc=$?
  if (( rc != 0 )) || [[ "$status" != 200 ]]; then
    echo "Compatibility proof request failed (HTTP ${status:-000})." >&2
    return 1
  fi
}

request GET /health
jq -e '.status == "ok"' "$tmp/body" >/dev/null
request GET /api/v1/versions
jq -e '.versions[0].version == "0.22.0"' "$tmp/body" >/dev/null
request GET /api/v1/limits
jq -e --argjson budget "${TF_VAR_try_daily_runner_seconds:-36000}" '.client.ip == "unknown" and
  .client.source == "shared" and .global.daily_runner_seconds == $budget and .global.runner_slots == 1' "$tmp/body" >/dev/null
request POST /api/v1/run -H 'Content-Type: application/json' \
  --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}'
jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$tmp/body" >/dev/null
fixtures="https://raw.githubusercontent.com/iyilang/try/$pin/runner/fixtures"
export IYI_TRY_PROOF_DEADLINE=$deadline
curl --fail --silent --show-error "$fixtures/hostile.iyi" >"$tmp/hostile.iyi"
curl --fail --silent --show-error "$fixtures/expect-confined.txt" >"$tmp/expect-confined.txt"
jq -n --rawfile source "$tmp/hostile.iyi" '{source: $source, fresh: true}' >"$tmp/hostile-request.json"
request POST /api/v1/run -H 'Content-Type: application/json' --data-binary @"$tmp/hostile-request.json"
python3 scripts/check-try-probes.py "$tmp/expect-confined.txt" "$tmp/body"
record_proof_evidence "compat-$kind"
echo "Compatibility proof $kind passed."
