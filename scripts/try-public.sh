#!/usr/bin/env bash
# Opens Try and Guides to anonymous callers and verifies their public paths.
# A failed or interrupted open attempts to quarantine both services.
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

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=scripts/try-proof-lib.sh
source "$script_dir/try-proof-lib.sh"
bases=$(bash "$script_dir/public-bases.sh") || exit 1
read -r public_mode guides_base try_base <<<"$bases"
mode=${1:-}
region=us-central1
# IAM changes can take a short time to reach anonymous requests. Each smoke
# check retries until this budget ends.
budget=${IYI_TRY_PUBLIC_WAIT:-180}
daily_budget=${TF_VAR_try_daily_runner_seconds:-36000}
tmp=$(mktemp -d)
contain=false
cleanup() {
  local result=$?
  trap - EXIT
  trap '' HUP INT TERM
  if [[ "$contain" == true && "$result" != 0 ]]; then
    echo 'Open failed or was interrupted; quarantining Try and Guides.' >&2
    if ! bash "$script_dir/try-quarantine.sh"; then
      echo 'Try and Guides quarantine failed; independent recovery is required.' >&2
    fi
  fi
  rm -rf "$tmp"
  return "$result"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

service_url() {
  gcloud run services describe "$1" --project=iyi-lang --region="$region" --format='value(status.url)'
}

# Require exactly the intended service-level principal and an unconditional
# invoker binding. A failed or malformed read cannot prove runner privacy.
runner_public() {
  local policy
  policy=$(gcloud run services get-iam-policy iyi-try-runner --project=iyi-lang --region="$region" --format=json) || return 1
  jq -er --arg expected 'serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com' '
    if type != "object" or (has("bindings") and (.bindings | type != "array")) or
       any((.bindings // [])[]; type != "object" or (.role | type != "string") or
           (.members | type != "array") or any(.members[]; type != "string"))
    then error("invalid runner IAM policy")
    elif any((.bindings // [])[]; any(.members[]; . != $expected)) then "yes"
    elif any((.bindings // [])[];
      .role == "roles/run.invoker" and .condition == null and (.members | index($expected) != null))
    then "no" else "yes" end' <<<"$policy"
}

runner_iam_check_enabled() {
  local service
  service=$(gcloud run services describe iyi-try-runner --project=iyi-lang --region="$region" --format=json) || return 1
  jq -e '
    if type != "object" or .apiVersion != "serving.knative.dev/v1" or .kind != "Service" or
       (.metadata | type != "object") or .metadata.name != "iyi-try-runner" then false
    elif (.metadata | has("annotations") | not) then true
    elif (.metadata.annotations | type != "object") then false
    elif (.metadata.annotations | has("run.googleapis.com/invoker-iam-disabled") | not) then true
    else .metadata.annotations["run.googleapis.com/invoker-iam-disabled"] == "false"
    end' <<<"$service" >/dev/null
}

runner_private() {
  local public runner_url
  public=$(runner_public) || return 1
  [[ "$public" == no ]] && runner_iam_check_enabled || return 1
  runner_url=$(service_url iyi-try-runner) || return 1
  [[ "$runner_url" == https://*.run.app ]] && check_runner_refused "$runner_url"
}

open() {
  local service policy
  for service in iyi-try iyi-guides; do
    runner_private || { echo 'Cannot confirm runner privacy and IAM enforcement; refusing to open Try.' >&2; exit 1; }
    bash "$script_dir/main-tip.sh" --require "${GITHUB_SHA:-}"
    contain=true
    gcloud run services add-iam-policy-binding "$service" --project=iyi-lang --region="$region" \
      --member=allUsers --role=roles/run.invoker --condition=None --quiet >/dev/null
  done
  for service in iyi-try iyi-guides; do
    policy=$(gcloud run services get-iam-policy "$service" --project=iyi-lang --region="$region" --format=json)
    if ! jq -e 'any(.bindings[]?; .role == "roles/run.invoker" and .condition == null and
        (.members | type == "array" and index("allUsers") != null))' <<<"$policy" >/dev/null; then
      echo "$service has no allUsers invoker binding after the open step." >&2
      exit 1
    fi
  done
  runner_private || { echo 'Cannot confirm runner privacy and IAM enforcement after opening.' >&2; exit 1; }
  smoke
  bash "$script_dir/main-tip.sh" --require "${GITHUB_SHA:-}"
  contain=false
  echo 'Try and Guides are open to anonymous callers; iyi-try-runner remains private.'
}

# fetch NAME URL [curl options]: sets status. The body and headers are written
# under $tmp as NAME.body and NAME.headers.
fetch() {
  local name=$1 url=$2
  shift 2
  : >"$tmp/$name.body"
  : >"$tmp/$name.headers"
  status=$(curl --disable --silent --show-error --connect-timeout 5 --max-time 20 \
    --dump-header "$tmp/$name.headers" --output "$tmp/$name.body" --write-out '%{http_code}' "$@" "$url") || status=000
}


check_runner_refused() {
  local code runner_url=${1:-$runner}
  code=$(curl --silent --show-error --connect-timeout 5 --max-time 20 -o /dev/null -w '%{http_code}' \
    -X POST "$runner_url/execute") || code=000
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
  fetch guides-health "${1:-https://iyi-guides.web.app/health}" && [[ "$status" == 200 ]] &&
    [[ "$(<"$tmp/guides-health.body")" == ok ]]
}

check_guides_home() {
  fetch guides-home "${1:-https://iyi-guides.web.app/}" && [[ "$status" == 200 ]] &&
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/guides-home.headers"
}

check_guides_versions() {
  fetch guides-versions "${1:-https://iyi-guides.web.app/api/v1/versions}" && [[ "$status" == 200 ]] &&
    jq -e '.versions[0].version == "0.22.0"' "$tmp/guides-versions.body" >/dev/null
}

home_probe_serial=0
fresh_headers() {
  awk '
    {
      line = $0
      sub(/\r$/, "", line)
      separator = index(line, ":")
      if (!separator) next
      name = tolower(substr(line, 1, separator - 1))
      value = tolower(substr(line, separator + 1))
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
      if (name == "age") {
        if (value !~ /^[0-9]+$/) bad = 1
        else { sub(/^0+/, "", value); if (value != "") bad = 1 }
      } else if (name == "via" || name == "cache-status" || name == "cf-cache-status" ||
                 name == "x-proxy-cache" || name ~ /^x-cache/) {
        if (value ~ /(^|[^[:alnum:]])hit([^[:alnum:]]|$)/) bad = 1
        if (name == "x-cache-hits") {
          count = split(value, hits, ",")
          for (i = 1; i <= count; i++) {
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", hits[i])
            if (hits[i] !~ /^[0-9]+$/) bad = 1
            else { sub(/^0+/, "", hits[i]); if (hits[i] != "") bad = 1 }
          }
        }
      }
    }
    END { exit bad }
  ' "$1"
}

check_try_home() {
  local nonce
  home_probe_serial=$((home_probe_serial + 1))
  nonce="$(date +%s)-$$-$RANDOM-$home_probe_serial"
  fetch try-home "${1:-https://iyi-try.web.app/}" --header 'Cache-Control: no-cache' \
    --get --data-urlencode "_iyi_try_home_$nonce=1" && [[ "$status" == 200 ]] &&
    fresh_headers "$tmp/try-home.headers" && try_home_ok "$tmp/try-home.headers" "$tmp/try-home.body" &&
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/try-home.headers"
}

check_try_hosting_health() {
  fetch try-health "${1:-https://iyi-try.web.app/health}" && [[ "$status" == 200 ]] &&
    jq -e '.status == "ok"' "$tmp/try-health.body" >/dev/null
}

check_try_openapi() {
  fetch try-openapi "${1:-https://iyi-try.web.app/openapi.json}" && [[ "$status" == 200 ]] &&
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

smoke_direct() {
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
  run_check identity-direct-forged check_identity identity-direct-forged "$front/api/v1/limits" \
    -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  echo 'Public Try direct smoke passed.'
}

smoke_hosting() {
  run_check guides-health check_guides_hosting_health
  run_check guides-home check_guides_home
  run_check guides-versions check_guides_versions
  run_check try-home check_try_home
  run_check try-health check_try_hosting_health
  run_check try-openapi check_try_openapi
  if [[ "$public_mode" == custom ]]; then
    run_check permanent-try-home check_try_home "$try_base/"
    run_check permanent-try-health check_try_hosting_health "$try_base/health"
    run_check permanent-try-openapi check_try_openapi "$try_base/openapi.json"
    run_check permanent-guides-health check_guides_hosting_health "$guides_base/health"
    run_check permanent-guides-home check_guides_home "$guides_base/"
    run_check permanent-guides-versions check_guides_versions "$guides_base/api/v1/versions"
    run_check identity-permanent-normal check_identity identity-permanent-normal "$guides_base/api/v1/limits"
    run_check identity-permanent-forged check_identity identity-permanent-forged "$guides_base/api/v1/limits" \
      -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  else
    echo 'Permanent hosts are not configured; checking the Hosting origins.'
  fi
  run_check identity-hosting-normal check_identity identity-hosting-normal "https://iyi-guides.web.app/api/v1/limits"
  run_check identity-hosting-forged check_identity identity-hosting-forged "https://iyi-guides.web.app/api/v1/limits" \
    -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7'
  echo 'Public Try Hosting smoke passed.'
}

smoke() {
  smoke_direct
  smoke_hosting
  echo 'Public Try smoke passed: the runner refuses anonymous callers, both fronts answer, and the shared identity holds for normal and forged-header requests.'
}

case "$mode" in
  open) open ;;
  smoke) smoke ;;
  smoke-direct) smoke_direct ;;
  smoke-hosting) smoke_hosting ;;
  *)
    echo 'usage: try-public.sh open|smoke|smoke-direct|smoke-hosting' >&2
    exit 2
    ;;
esac
