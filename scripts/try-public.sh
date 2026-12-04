#!/usr/bin/env bash
# Opens Try and Guides to anonymous callers, then checks what anonymous callers
# see. Only the main apply job runs this, and only when deploy/try-guides.json
# says public. It runs after the private proofs, the Hosting deploy and the
# smoke checks, so anonymous access begins at the open step. The containment
# step closes both services again after any later failure or cancellation.
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_REPOSITORY:-}" != iyilang/infra ||
      "${GITHUB_EVENT_NAME:-}" != push || "${GITHUB_REF:-}" != refs/heads/main ||
      "${IYI_PROJECT_ID:-}" != iyi-lang ]]; then
  echo 'Public Try is restricted to the main apply job in iyilang/infra.' >&2
  exit 1
fi
if [[ "${TF_VAR_try_accounts_ready:-false}" != true || "${IYI_TRY_PUBLIC:-false}" != true ]]; then
  echo 'Public Try requires ready Try accounts and the committed public gate.' >&2
  exit 1
fi

mode=${1:?usage: try-public.sh open|smoke}
region=us-central1
# IAM changes can take a short time to reach anonymous requests. Each smoke
# check retries until this budget ends.
budget=${IYI_TRY_PUBLIC_WAIT:-180}
daily_budget=${TF_VAR_try_daily_runner_seconds:-36000}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

service_url() {
  gcloud run services describe "$1" --project=iyi-lang --region="$region" --format='value(status.url)'
}

# Prints yes or no. A failed read exits this subshell, so the caller sees no
# answer and refuses.
runner_public() {
  local policy
  policy=$(gcloud run services get-iam-policy iyi-try-runner --project=iyi-lang --region="$region" --format=json) || exit 1
  if jq -e 'any(.bindings[]?; (.members // []) | any(. == "allUsers" or . == "allAuthenticatedUsers"))' <<<"$policy" >/dev/null; then
    echo yes
  else
    echo no
  fi
}

open() {
  local service policy
  [[ "$(runner_public)" == no ]] || { echo 'iyi-try-runner has a public member; refusing to open Try.' >&2; exit 1; }
  for service in iyi-try iyi-guides; do
    gcloud run services add-iam-policy-binding "$service" --project=iyi-lang --region="$region" \
      --member=allUsers --role=roles/run.invoker --quiet >/dev/null
  done
  for service in iyi-try iyi-guides; do
    policy=$(gcloud run services get-iam-policy "$service" --project=iyi-lang --region="$region" --format=json)
    if ! jq -e 'any(.bindings[]?; .role == "roles/run.invoker" and ((.members // []) | index("allUsers") != null))' \
        <<<"$policy" >/dev/null; then
      echo "$service has no allUsers invoker binding after the open step." >&2
      exit 1
    fi
  done
  [[ "$(runner_public)" == no ]] || { echo 'iyi-try-runner became public during the open step.' >&2; exit 1; }
  echo 'Try and Guides are open to anonymous callers; iyi-try-runner remains private.'
}

# fetch NAME URL [curl options]: sets status. The body and headers are written
# under $tmp as NAME.body and NAME.headers.
fetch() {
  local name=$1 url=$2
  shift 2
  : >"$tmp/$name.body"
  : >"$tmp/$name.headers"
  status=$(curl --silent --show-error --connect-timeout 5 --max-time 20 \
    --dump-header "$tmp/$name.headers" --output "$tmp/$name.body" --write-out '%{http_code}' "$@" "$url") || status=000
}

redirect_target() {
  awk 'tolower($1) == "location:" { gsub("\r", "", $2); value = $2 } END { print value }' "$tmp/$1.headers"
}

check_runner_refused() {
  local code
  code=$(curl --silent --show-error --connect-timeout 5 --max-time 20 -o /dev/null -w '%{http_code}' \
    -X POST "$runner/execute") || code=000
  [[ "$code" == 403 ]]
}

check_front_health() {
  fetch front-health "$front/health" && [[ "$status" == 200 ]] &&
    jq -e '.status == "ok"' "$tmp/front-health.body" >/dev/null
}

check_guides_run_health() {
  fetch guides-run-health "$guides_run/health" && [[ "$status" == 200 ]] &&
    [[ "$(<"$tmp/guides-run-health.body")" == ok ]]
}

check_guides_hosting_health() {
  fetch guides-health "https://iyi-guides.web.app/health" && [[ "$status" == 200 ]] &&
    [[ "$(<"$tmp/guides-health.body")" == ok ]]
}

check_guides_home() {
  fetch guides-home "https://iyi-guides.web.app/" && [[ "$status" == 200 ]] &&
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/guides-home.headers"
}

check_guides_versions() {
  fetch guides-versions "https://iyi-guides.web.app/api/v1/versions" && [[ "$status" == 200 ]] &&
    jq -e '.versions[0].version == "0.22.0"' "$tmp/guides-versions.body" >/dev/null
}

check_try_root_redirect() {
  fetch try-root "https://iyi-try.web.app/" && [[ "$status" == 302 ]] &&
    [[ "$(redirect_target try-root)" == https://guides.iyi.dev/ ]] &&
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/try-root.headers"
}

check_try_hosting_health() {
  fetch try-health "https://iyi-try.web.app/health" && [[ "$status" == 200 ]] &&
    jq -e '.status == "ok"' "$tmp/try-health.body" >/dev/null
}

check_try_openapi() {
  fetch try-openapi "https://iyi-try.web.app/openapi.json" && [[ "$status" == 200 ]] &&
    jq -e '.openapi | type == "string"' "$tmp/try-openapi.body" >/dev/null
}

# check_identity NAME URL [curl options]: the response must report the shared
# identity, whatever address headers the caller sends. No run is started, so no daily
# budget is spent.
check_identity() {
  local name=$1 url=$2
  shift 2
  fetch "$name" "$url" "$@" && [[ "$status" == 200 ]] &&
    jq -e --argjson budget "$daily_budget" '
      .client.ip == "unknown" and .client.source == "shared" and
      .global.daily_runner_seconds == $budget and .global.runner_slots == 1' "$tmp/$name.body" >/dev/null
}

# run_check NAME FUNCTION [ARGS...]: retries until the budget ends.
run_check() {
  local name=$1 deadline
  shift
  deadline=$(( $(date +%s) + budget ))
  while ! "$@"; do
    if (( $(date +%s) + 5 >= deadline )); then
      echo "Public check $name failed." >&2
      exit 1
    fi
    sleep 5
  done
  echo "Public check $name passed."
}

smoke() {
  front=$(service_url iyi-try)
  guides_run=$(service_url iyi-guides)
  runner=$(service_url iyi-try-runner)
  if [[ "$front" != https://*.run.app || "$guides_run" != https://*.run.app || "$runner" != https://*.run.app ]]; then
    echo 'Invalid public Try service URLs.' >&2
    exit 1
  fi
  run_check runner-refused check_runner_refused
  run_check front-health check_front_health
  run_check guides-run-health check_guides_run_health
  run_check guides-health check_guides_hosting_health
  run_check guides-home check_guides_home
  run_check guides-versions check_guides_versions
  run_check try-root-redirect check_try_root_redirect
  run_check try-health check_try_hosting_health
  run_check try-openapi check_try_openapi
  run_check identity-hosting-normal check_identity identity-hosting-normal "https://iyi-guides.web.app/api/v1/limits"
  run_check identity-hosting-forged check_identity identity-hosting-forged "https://iyi-guides.web.app/api/v1/limits" \
    -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  run_check identity-direct-forged check_identity identity-direct-forged "$front/api/v1/limits" \
    -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  echo 'Public Try smoke passed: the runner refuses anonymous callers, both fronts answer, and the shared identity holds for normal and forged-header requests.'
}

case "$mode" in
  open) open ;;
  smoke) smoke ;;
  *)
    echo 'usage: try-public.sh open|smoke' >&2
    exit 2
    ;;
esac
