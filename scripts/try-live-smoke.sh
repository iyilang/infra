#!/usr/bin/env bash
set -euo pipefail

[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try promotion smoke requires the main apply job.' >&2; exit 1; }
service=${1:-}
[[ $# == 1 && ( "$service" == iyi-try-runner || "$service" == iyi-try || "$service" == iyi-guides ) ]] || {
  echo 'Usage: try-live-smoke.sh iyi-try-runner|iyi-try|iyi-guides' >&2; exit 2;
}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
deadline=$(( $(date +%s) + 180 ))
daily_budget=${TF_VAR_try_daily_runner_seconds:-36000}

cloud_describe() {
  local remaining max_time
  remaining=$((deadline - $(date +%s)))
  (( remaining > 0 )) || { echo 'Promotion smoke deadline expired.' >&2; return 1; }
  max_time=20
  (( remaining < max_time )) && max_time=$remaining
  timeout "${max_time}s" gcloud run services describe "$1" --project=iyi-lang --region=us-central1 "$2"
}
service_url() {
  local url
  url=$(cloud_describe "$1" '--format=value(status.url)') || return 1
  [[ "$url" =~ ^https://[a-z0-9.-]+\.run\.app$ ]] || return 1
  printf '%s' "$url"
}
front=$(service_url iyi-try)
runner=$(service_url iyi-try-runner)
guides=$(service_url iyi-guides)

# A 5xx or transport error is the only reason to repeat a POST. Validation
# failures and other HTTP statuses terminate the check without another run.
request() {
  local method=$1 url=$2 expected=$3 rc status remaining max_time retry
  shift 3
  while :; do
    remaining=$((deadline - $(date +%s)))
    (( remaining > 0 )) || { echo 'Promotion smoke deadline expired.' >&2; return 1; }
    max_time=20
    (( remaining < max_time )) && max_time=$remaining
    rc=0
    status=$(command curl --silent --show-error --connect-timeout 5 --max-time "$max_time" \
      --output "$tmp/body" --write-out '%{http_code}' --request "$method" "$@" "$url") || rc=$?
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    if (( rc == 0 )) && [[ "$status" == "$expected" ]]; then return 0; fi
    case "$rc" in
      5|6|7|18|28|52|55|56) retry=true ;;
      *) retry=false ;;
    esac
    if [[ "$retry" == true || "$status" == 5[0-9][0-9] ]]; then
      (( $(date +%s) + 5 < deadline )) || break
      sleep 5
    else
      break
    fi
  done
  echo "Promotion smoke request failed (HTTP $status)." >&2
  return 1
}

hello() {
  request POST "$front/api/v1/run" 200 -H 'Content-Type: application/json' \
    --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}'
  jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$tmp/body" >/dev/null
}
identity() {
  request GET "$front/api/v1/limits" 200 "$@"
  jq -e --argjson budget "$daily_budget" '.client.ip == "unknown" and .client.source == "shared" and
    .global.daily_runner_seconds == $budget and .global.runner_slots == 1' "$tmp/body" >/dev/null
}

case "$service" in
  iyi-try-runner)
    request POST "$runner/execute" 403
    hello
    ;;
  iyi-try)
    # The production front must retain the canonical audience, not the proof tag.
    cloud_describe iyi-try --format=json >"$tmp/service.json"
    jq -e --arg runner "$runner" '
      (.spec.template.spec.containers // .template.containers) as $containers |
      [$containers[]?.env[]? | select(.name == "RUNNER_URL") | .value] == [$runner]
    ' "$tmp/service.json" >/dev/null || { echo 'Promoted front does not use the canonical runner URL.' >&2; exit 1; }
    request GET "$front/health" 200
    jq -e '.status == "ok"' "$tmp/body" >/dev/null
    request GET "$front/openapi.json" 200
    jq -e '.openapi | type == "string"' "$tmp/body" >/dev/null
    identity
    identity -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
    hello
    ;;
  iyi-guides)
    commit=$(jq -er '.guides.commit | select(test("^[0-9a-f]{40}$"))' deploy/images.json)
    request GET "$guides/health" 200
    [[ "$(<"$tmp/body")" == ok ]]
    request GET "$guides/" 200
    while :; do
      request GET "$guides/guides.json?promotion=$(date +%s)" 200
      if jq -e --arg commit "$commit" '.commit == $commit' "$tmp/body" >/dev/null; then break; fi
      (( $(date +%s) + 5 < deadline )) || { echo 'Guides commit did not converge.' >&2; exit 1; }
      sleep 5
    done
    ;;
esac
echo "Promotion smoke passed for $service."
