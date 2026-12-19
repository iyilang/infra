#!/usr/bin/env bash
set -euo pipefail
# Do not let the dirname or deadline subprocess inherit direct-mode credentials.
if [[ "${IYI_TRY_PROOF_MODE:-false}" == direct ]]; then
  export -n IYI_TRY_COMPAT_TOKEN
  [[ -z "${IYI_TRY_PROOF_TOKEN:-}" && -z "${IYI_GUIDES_PROOF_TOKEN:-}" ]] ||
    { echo 'Direct proof cannot use preview tokens.' >&2; exit 1; }
fi
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"
if [[ "${IYI_TRY_PROOF_MODE:-false}" == direct ]]; then
  try_proof_init
  IYI_TRY_PROOF_DEADLINE=$TRY_PROOF_DEADLINE
fi
curl() {
  local arg url='' remaining max_time connect_time meta status rc
  for arg in "$@"; do
    [[ "$arg" == https://* ]] && url=$arg
  done
  if [[ "${IYI_TRY_PROOF_MODE:-false}" == direct ]]; then
    remaining=$((IYI_TRY_PROOF_DEADLINE - $(date +%s)))
    (( remaining > 0 )) || { echo "Proof deadline expired before $url." >&2; return 1; }
    max_time=30
    connect_time=5
    (( remaining < max_time )) && max_time=$remaining
    (( remaining < connect_time )) && connect_time=$remaining
    meta=$(mktemp)
    rc=0
    command curl --disable --connect-timeout "$connect_time" --max-time "$max_time" "$@" \
      --write-out "%output{$meta}%{http_code}" || rc=$?
    status=$(<"$meta")
    rm -f "$meta"
    if (( rc != 0 )) || ! [[ "$status" =~ ^[0-9]{3}$ ]] || [[ "$status" == 3* ]]; then
      echo "curl failed: $url (HTTP ${status:-000})" >&2
      return 1
    fi
  elif [[ -n "${IYI_TRY_PROOF_DEADLINE:-}" ]]; then
    remaining=$((IYI_TRY_PROOF_DEADLINE - $(date +%s)))
    if (( remaining <= 0 )); then
      echo "Proof deadline expired before $url." >&2
      return 1
    fi
    max_time=30
    if (( remaining < max_time )); then max_time=$remaining; fi
    command curl --connect-timeout 5 --max-time "$max_time" "$@" || { echo "curl failed: $url" >&2; return 1; }
  else
    command curl "$@" || { echo "curl failed: $url" >&2; return 1; }
  fi
}
proof_curl() {
  local token=$1 arg url='' meta attempt=1 result status now remaining max_time rc retryable=true
  shift
  if [[ -z "${IYI_TRY_PROOF_DEADLINE:-}" ]]; then
    printf 'header = "Authorization: Bearer %s"\n' "$token" | curl --config - "$@"
    return
  fi
  for arg in "$@"; do
    [[ "$arg" == https://* ]] && url=$arg
    case "$arg" in
      --data*|-d*|--json|-F*|--form*|-T*|--upload-file*|-X*|--request*) retryable=false ;;
    esac
  done
  meta=$(mktemp)
  while :; do
    : >"$meta"
    now=$(date +%s)
    remaining=$((IYI_TRY_PROOF_DEADLINE - now))
    if (( remaining <= 0 )); then
      rm -f "$meta"
      echo "Proof deadline expired before $url." >&2
      return 1
    fi
    if [[ "$retryable" == true ]]; then max_time=15; else max_time=30; fi
    if (( remaining < max_time )); then max_time=$remaining; fi
    rc=0
    printf 'header = "Authorization: Bearer %s"\n' "$token" |
      command curl --config - "$@" --connect-timeout 5 --max-time "$max_time" \
        --write-out "%output{$meta}%{http_code} server=%header{server} cache-control=%header{cache-control} age=%header{age} x-cache=%header{x-cache} x-served-by=%header{x-served-by}" || rc=$?
    result=$(<"$meta")
    status=${result%% *}
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    echo "Proof $url attempt $attempt: HTTP ${result:-000}" >&2
    if (( rc == 0 )); then
      rm -f "$meta"
      return 0
    fi
    if [[ "$retryable" == true && ( "$status" == 404 || "$status" == 502 || "$status" == 503 ) ]]; then
      now=$(date +%s)
      if (( now + IYI_TRY_PROOF_INTERVAL < IYI_TRY_PROOF_DEADLINE )); then
        sleep "$IYI_TRY_PROOF_INTERVAL"
        attempt=$((attempt + 1))
        continue
      fi
    fi
    rm -f "$meta"
    echo "curl failed: $url" >&2
    return 1
  done
}
try_curl() {
  if [[ -n "${IYI_TRY_PROOF_TOKEN:-}" ]]; then
    proof_curl "$IYI_TRY_PROOF_TOKEN" "$@"
  else
    curl "$@"
  fi
}
guides_curl() {
  if [[ -n "${IYI_GUIDES_PROOF_TOKEN:-}" ]]; then
    proof_curl "$IYI_GUIDES_PROOF_TOKEN" "$@"
  else
    curl "$@"
  fi
}
cache_policy_has() {
  local file=$1 policy token
  shift
  policy=$(awk '
    /^HTTP\/[0-9.]+[[:space:]]/ { value = ""; count = 0; next }
    tolower($1) == "cache-control:" { sub(/^[^:]*:[[:space:]]*/, ""); value = tolower($0); count++ }
    END { if (count != 1) exit 1; print value }
  ' "$file" | tr -d '[:space:]') || return 1
  for token in "$@"; do
    [[ ",$policy," == *",$token,"* ]] || return 1
  done
  [[ ",$policy," != *",private,"* && ",$policy," != *",no-cache,"* && ",$policy," != *",no-store,"* ]]
}
proof_mode=${IYI_TRY_PROOF_MODE:-false}
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
if [[ "$proof_mode" == direct ]]; then
  [[ "${TF_VAR_try_accounts_ready:-false}" == true ]] ||
    { echo 'Direct proof requires ready Try accounts.' >&2; exit 1; }
  budget=${TF_VAR_try_daily_runner_seconds:-}
  if ! [[ "$budget" =~ ^[1-9][0-9]{0,9}$ ]] || (( budget > 2147483647 )); then
    echo 'Direct proof requires the configured runner budget.' >&2; exit 1
  fi
  case "${IYI_TRY_SMOKE_SECTIONS:-}" in
    try)
      section_service=iyi-try
      # The Try candidate is a tagged revision. The runner is refused at its canonical URL or at its tag.
      try_valid_run_url "${IYI_TRY_PROOF_URL:-}" iyi-try tag ||
        { echo 'Direct Try proof requires a tagged iyi-try candidate run.app URL.' >&2; exit 1; }
      [[ "${IYI_TRY_PROOF_URL:-}" == "${IYI_TRY_DIRECT_URL:-}" ]] ||
        { echo 'Direct Try proof requires the same candidate run.app URL for both front URLs.' >&2; exit 1; }
      runner_urls=${IYI_TRY_RUNNER_REFUSE_URLS:-}
      [[ "$runner_urls" =~ [^[:space:]] ]] || { echo 'Direct Try proof requires runner refusal URLs.' >&2; exit 1; }
      read -r -a runner_targets <<<"${runner_urls//$'\n'/ }"
      for runner_url in "${runner_targets[@]}"; do
        try_valid_run_url "$runner_url" iyi-try-runner service ||
          try_valid_run_url "$runner_url" iyi-try-runner tag ||
          { echo 'Invalid runner refusal URL.' >&2; exit 1; }
      done
      ;;
    guides)
      section_service=iyi-guides
      # The Guides candidate is a tagged revision, and it calls the canonical, untagged live Try API.
      try_valid_run_url "${IYI_GUIDES_PROOF_URL:-}" iyi-guides tag ||
        { echo 'Direct Guides proof requires a tagged iyi-guides candidate run.app URL.' >&2; exit 1; }
      try_valid_run_url "${IYI_GUIDES_API_URL:-}" iyi-try service ||
        { echo 'Direct Guides proof requires the canonical live iyi-try run.app URL.' >&2; exit 1; }
      ;;
    *) echo 'Direct proof requires exactly one section: try or guides.' >&2; exit 1 ;;
  esac
  jq -e --arg service "$section_service" 'has($service)' <<<"$images" >/dev/null ||
    { echo "Direct proof has no image for $section_service." >&2; exit 1; }
  images=$(jq -c --arg service "$section_service" '{($service): .[$service]}' <<<"$images")
elif [[ -n "${IYI_TRY_SMOKE_SECTIONS:-}" ]]; then
  echo 'Smoke sections require direct proof mode.' >&2
  exit 1
elif [[ "$proof_mode" == true ]]; then
  images=$(jq -c 'with_entries(select(.key == "iyi-try" or .key == "iyi-guides"))' <<<"$images")
fi
if jq -e 'has("iyi-probe-public")' <<<"$images" >/dev/null; then
  result=$(curl --fail --silent --show-error https://iyi-probe.web.app/public/_probe/health)
  [[ "$result" == ok ]] || { echo 'Probe health did not return ok.' >&2; exit 1; }
  echo 'Probe health: ok'
fi
if jq -e 'has("iyi-packs")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    packs_base=${IYI_PACKS_SMOKE_URL:-https://iyi-packs.web.app}
    curl --fail --silent --show-error "$packs_base/health" >"$tmp/health"
    printf ok | cmp -s - "$tmp/health" || { echo 'Packs health did not return ok.' >&2; exit 1; }
    catalog_status=$(curl --silent --show-error --output "$tmp/catalog-health" --write-out '%{http_code}' "$packs_base/health/catalog")
    jq -e 'type == "object" and (.refreshed_at | type == "string" and length > 0) and
      (.stale | type == "boolean") and (.age_seconds | type == "number" and . >= 0)' "$tmp/catalog-health" >/dev/null ||
      { echo 'Packs catalog health is invalid or missing its refresh time.' >&2; exit 1; }
    if jq -e '.stale == true' "$tmp/catalog-health" >/dev/null; then
      [[ "$catalog_status" == 503 ]] || { echo "Stale catalog returned HTTP $catalog_status." >&2; exit 1; }
      echo '::warning::Packs catalog is stale.'
    else
      [[ "$catalog_status" == 200 ]] || { echo "Packs catalog health returned HTTP $catalog_status." >&2; exit 1; }
    fi
    status=$(curl --silent --show-error --output "$tmp/body" --dump-header "$tmp/headers" --write-out '%{http_code}' "$packs_base/")
    [[ "$status" == 200 ]] || { echo "Packs returned HTTP $status." >&2; exit 1; }
    grep -iqE '^x-robots-tag:[[:space:]]*.*noindex' "$tmp/headers" || { echo 'Packs noindex header missing.' >&2; exit 1; }
    grep -Eq '<link rel="canonical" href="https://(iyi-packs\.web\.app|packs\.iyi\.dev)/">' "$tmp/body" || { echo 'Packs canonical link missing.' >&2; exit 1; }
    curl --fail --silent --show-error "$packs_base/packages.json" >"$tmp/packages.json"
    python3 scripts/catalog_guard.py --json "$tmp/packages.json"
    status=$(curl --silent --show-error --output "$tmp/db" --write-out '%{http_code}' "$packs_base/github.com/iyilang/db")
    [[ "$status" == 200 ]] || { echo "Packs db returned HTTP $status." >&2; exit 1; }
    grep -Fq '<h1 class="iyi-h1">db</h1>' "$tmp/db" || { echo 'Packs db heading is missing or has an accent span.' >&2; exit 1; }
    grep -Fq '<div class="readme iyi-card iyi-prose">' "$tmp/db" || { echo 'Packs db README section missing.' >&2; exit 1; }
    status=$(curl --silent --show-error --output /dev/null --dump-header "$tmp/headers" --write-out '%{http_code}' "$packs_base/packages/db")
    if [[ "$status" != 301 ]] || ! grep -iqE '^location:[[:space:]]*/github\.com/iyilang/db[[:space:]]*$' "$tmp/headers"; then
      echo 'Packs db legacy redirect is wrong.' >&2; exit 1
    fi
    curl --fail --silent --show-error --dump-header "$tmp/headers" "$packs_base/github.com/iyilang/db/-/index.md" >"$tmp/db.md"
    if ! grep -iqE '^content-type:[[:space:]]*text/markdown' "$tmp/headers" || ! grep -Fq 'github.com/iyilang/db' "$tmp/db.md"; then
      echo 'Packs db Markdown copy is invalid.' >&2; exit 1
    fi
    curl --fail --silent --show-error --dump-header "$tmp/headers" "$packs_base/github.com/iyilang/db/-/module.json" >"$tmp/db.json"
    if ! grep -iqE '^content-type:[[:space:]]*application/json' "$tmp/headers" || ! jq -e '.module == "github.com/iyilang/db"' "$tmp/db.json" >/dev/null; then
      echo 'Packs db JSON copy is invalid.' >&2; exit 1
    fi
    curl --fail --silent --show-error "$packs_base/search?q=db" >"$tmp/search"
    grep -Fq 'github.com/iyilang/db' "$tmp/search" || { echo 'Packs search did not find db.' >&2; exit 1; }
    curl --fail --silent --show-error "$packs_base/sitemap.xml" >"$tmp/sitemap"
    grep -Eq 'https://(iyi-packs\.web\.app|packs\.iyi\.dev)/github\.com/iyilang/db' "$tmp/sitemap" || { echo 'Packs sitemap is missing db.' >&2; exit 1; }
    python3 scripts/check-docs.py "$packs_base" github.com/iyilang/db v0.5.0 db
    curl --fail --silent --show-error "$packs_base/github.com/iyilang/db@v0.5.0/-/exports.json" >"$tmp/exports.json"
    jq -e '.package == "github.com/iyilang/db"' "$tmp/exports.json" >/dev/null || { echo 'Packs db exports JSON names another package.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/slang" --write-out '%{http_code}' "$packs_base/github.com/domify/slang")
    [[ "$status" == 200 ]] || { echo "Packs slang returned HTTP $status, not 200." >&2; exit 1; }
    grep -Fq 'Docs are not built for slang' "$tmp/slang" || { echo 'Packs slang page does not say docs are not built.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/pg" --write-out '%{http_code}' "$packs_base/github.com/iyilang/pg@v0.6.0/pg")
    [[ "$status" == 404 ]] || { echo "Packs pg v0.6.0 docs returned HTTP $status, not 404." >&2; exit 1; }
    grep -Fq 'takes a block it does not describe' "$tmp/pg" || { echo 'Packs pg v0.6.0 page does not show the recorded reason.' >&2; exit 1; }
    echo 'Packs health and homepage: ok'
  )
fi
if jq -e 'has("iyi-proxy") and has("iyi-sum")' <<<"$images" >/dev/null; then
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  proxy=https://iyi-proxy.web.app
  sum=https://iyi-sum.web.app
  zip="$proxy/github.com/iyilang/db/@v/v0.5.0.zip"
  curl --fail --silent --show-error --head "$zip" > "$tmp/headers"
  grep -Eiq '^cache-control:.*immutable' "$tmp/headers"
  grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers"
  length=$(awk 'BEGIN { IGNORECASE = 1 } tolower($1) == "content-length:" { gsub("\r", "", $2); print $2 }' "$tmp/headers")
  [[ "$length" =~ ^[0-9]+$ ]] || { echo 'Archive Content-Length missing.' >&2; exit 1; }
  curl --fail --silent --show-error "$zip" -o "$tmp/archive"
  [[ $(wc -c < "$tmp/archive" | tr -d ' ') == "$length" ]] || { echo 'Archive length mismatch.' >&2; exit 1; }
  printf '%s\n' v0.1.0 v0.1.1 v0.2.0 v0.3.0 v0.4.0 v0.5.0 v0.6.0 > "$tmp/expected"
  curl --fail --silent --show-error "$proxy/github.com/iyilang/db/@v/list" > "$tmp/list"
  diff -u "$tmp/expected" "$tmp/list"
  # All kilim versions were refused because their module paths do not match.
  kilim="$proxy/github.com/!tuntii/kilim/@v/list"
  status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$kilim")
  [[ "$status" == 404 ]] || { echo "$kilim returned $status, not 404." >&2; exit 1; }
  printf '%s\n' v0.2.0 v0.2.1 v0.3.0 v0.3.1 v0.4.0 v0.5.0 v0.6.0 > "$tmp/expected"
  curl --fail --silent --show-error "$proxy/github.com/iyilang/pg/@v/list" > "$tmp/list"
  diff -u "$tmp/expected" "$tmp/list"
  printf '%s\n' v0.2.0 v0.3.0 v0.3.1 v0.4.0 v0.5.0 v0.6.0 > "$tmp/expected"
  curl --fail --silent --show-error "$proxy/github.com/iyilang/sqlite/@v/list" > "$tmp/list"
  diff -u "$tmp/expected" "$tmp/list"
  status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$proxy/github.com/iyilang/nope/@v/list")
  [[ "$status" == 404 ]] || { echo "Unknown module returned $status, not 404." >&2; exit 1; }
  curl --fail --silent --show-error "$sum/latest" > "$tmp/latest"
  grep -qx 'sum-staging.iyi.dev' "$tmp/latest"
  grep -q '^— sum-staging.iyi.dev ' "$tmp/latest"
  curl --fail --silent --show-error "$proxy/sumdb/sum-staging.iyi.dev/supported" > /dev/null
  echo 'Proxy and staging sum smoke checks passed; signature verification requires a trusted key.'
fi
if jq -e 'has("iyi-newsletter")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=https://iyi-newsletter.web.app
    curl --fail --silent --show-error "$base/health" > "$tmp/health"
    [[ $(cat "$tmp/health") == ok ]] || { echo 'Newsletter health did not return ok.' >&2; exit 1; }
    status=$(curl --silent --show-error -D "$tmp/headers" -o "$tmp/home" -w '%{http_code}' "$base/")
    [[ "$status" == 200 ]] || { echo "Newsletter home returned $status." >&2; exit 1; }
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers"
    # The page shows the shared kit's links to its sibling properties; any other absolute URL is refused.
    if grep -Eio "https?://[^\"' <>)]+" "$tmp/home" | grep -Eqv '^https://(iyi\.dev|[a-z0-9-]+\.iyi\.dev|iyi-newsletter\.web\.app|github\.com/iyilang/iyi|discord\.gg/hKYtbSNTx2|www\.reddit\.com/r/iyilang|x\.com/iyi_lang)(/|$)'; then
      echo 'Newsletter home contains an absolute URL outside the iyi properties.' >&2; exit 1
    fi
    curl --fail --silent --show-error "$base/archive" > "$tmp/archive"
    grep -Fq 'No issues have been sent yet.' "$tmp/archive"
    status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$base/chrome/fonts/mona-sans-latin-wdth-normal.woff2")
    [[ "$status" == 200 ]] || { echo "Newsletter font returned $status." >&2; exit 1; }
    echo 'Newsletter smoke checks passed.'
  )
fi

if [[ "${TF_VAR_try_accounts_ready:-false}" == true && ( "$proof_mode" == true || "$proof_mode" == direct ) ]] && jq -e 'has("iyi-try")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=${IYI_TRY_PROOF_URL:?missing Try preview URL}
    try_curl --fail --silent --show-error "$base/health" | jq -e '.status == "ok"' >/dev/null
    try_curl --fail --silent --show-error --dump-header "$tmp/headers" "$base/" -o "$tmp/home"
    if [[ "$proof_mode" != direct ]]; then
      grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers" || { echo 'Try noindex header missing.' >&2; exit 1; }
    else
      try_home_ok "$tmp/headers" "$tmp/home" ||
        { echo 'Direct Try homepage must be HTTP 200 text/html with the Try app script and controls.' >&2; exit 1; }
    fi
    try_curl --fail --silent --show-error "$base/api/v1/versions" | jq -e '.versions[0].version == "0.22.0"' >/dev/null

    if [[ "$proof_mode" != direct ]]; then
      runner_url=$(gcloud run services describe iyi-try-runner --project=iyi-lang --region=us-central1 --format='value(status.url)')
      [[ "$runner_url" == https://*.run.app ]] || { echo 'Runner URL is unavailable.' >&2; exit 1; }
      runner_targets=("$runner_url")
    fi
    for runner_url in "${runner_targets[@]}"; do
      if [[ "$proof_mode" == direct ]]; then
        try_request public POST "$runner_url/execute" 403 "$tmp/runner" ||
          { echo 'Anonymous runner request returned a status that is not 403.' >&2; exit 1; }
      else
        status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' -X POST "$runner_url/execute")
        [[ "$status" == 403 ]] || { echo "Anonymous runner request returned HTTP $status, not 403." >&2; exit 1; }
      fi
    done

    try_curl --fail --silent --show-error -H 'Content-Type: application/json' \
      --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}' \
      "$base/api/v1/run" >"$tmp/hello.json"
    jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$tmp/hello.json" >/dev/null || {
      echo 'Try hello failed through the front.' >&2; exit 1;
    }

    runner_pin=$(jq -er '."try-runner".commit | select(test("^[0-9a-f]{40}$"))' deploy/images.json)
    fixtures="https://raw.githubusercontent.com/iyilang/try/$runner_pin/runner/fixtures"
    curl --fail --silent --show-error "$fixtures/hostile.iyi" >"$tmp/hostile.iyi"
    curl --fail --silent --show-error "$fixtures/expect-confined.txt" >"$tmp/expect-confined.txt"
    jq -n --rawfile source "$tmp/hostile.iyi" '{source: $source, fresh: true}' >"$tmp/hostile-request.json"
    try_curl --fail --silent --show-error -H 'Content-Type: application/json' \
      --data-binary @"$tmp/hostile-request.json" "$base/api/v1/run" >"$tmp/hostile-result.json"
    python3 scripts/check-try-probes.py "$tmp/expect-confined.txt" "$tmp/hostile-result.json"
    echo 'Try deployed hostile probe: passed against the pinned runner expectations.'

    # Every path shares the same identity, even with forged address headers.
    if [[ "$proof_mode" == direct ]]; then
      front_url=$IYI_TRY_DIRECT_URL
    else
      front_url=$(gcloud run services describe iyi-try --project=iyi-lang --region=us-central1 --format='value(status.url)')
      [[ "$front_url" == https://*.run.app ]] || { echo 'Front URL is unavailable.' >&2; exit 1; }
    fi
    try_curl --ipv4 --fail --silent --show-error "$base/api/v1/limits" >"$tmp/ip-normal.json"
    try_curl --ipv4 --fail --silent --show-error -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7' \
      "$base/api/v1/limits" >"$tmp/ip-hosting-forged.json"
    try_curl --ipv4 --fail --silent --show-error -H 'Fastly-Client-IP: 192.0.2.1' -H 'X-Forwarded-For: 198.51.100.7' \
      "$front_url/api/v1/limits" >"$tmp/ip-direct-forged.json"
    for ip_result in "$tmp/ip-normal.json" "$tmp/ip-hosting-forged.json" "$tmp/ip-direct-forged.json"; do
      jq -e '.client.ip == "unknown" and .client.source == "shared"' "$ip_result" >/dev/null || {
        echo 'TRY-IP-001 failed: every path must report the shared identity.' >&2; exit 1;
      }
    done
    jq -e --argjson budget "${TF_VAR_try_daily_runner_seconds:-36000}" \
      '.global.daily_runner_seconds == $budget and .global.runner_slots == 1' "$tmp/ip-normal.json" >/dev/null
    surface=Hosting
    if [[ "$proof_mode" == direct ]]; then surface=Candidate; fi
    printf 'TRY-IP-001 %s normal: ' "$surface"; jq -c '.client | {ip, source}' "$tmp/ip-normal.json"
    printf 'TRY-IP-001 %s forged headers: ' "$surface"; jq -c '.client | {ip, source}' "$tmp/ip-hosting-forged.json"
    printf 'TRY-IP-001 direct run.app forged headers: '; jq -c '.client | {ip, source}' "$tmp/ip-direct-forged.json"
    echo 'TRY-IP-001 checks shared identity over IPv4; raw forwarded headers and IPv6 remain unverified.'
  )
fi

if [[ "${TF_VAR_try_accounts_ready:-false}" == true && ( "$proof_mode" == true || "$proof_mode" == direct ) ]] && jq -e 'has("iyi-guides")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=${IYI_GUIDES_PROOF_URL:?missing Guides preview URL}
    health=$(guides_curl --fail --silent --show-error "$base/health")
    [[ "$health" == ok ]] || { echo 'Guides health did not return ok.' >&2; exit 1; }
    guides_curl --fail --silent --show-error --dump-header "$tmp/headers" "$base/installing" -o "$tmp/installing"
    if [[ "$proof_mode" != direct ]]; then
      grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers" || { echo 'Guides noindex header missing.' >&2; exit 1; }
    fi
    cache_policy_has "$tmp/headers" public max-age=300 s-maxage=600 ||
      { echo 'Guides HTML cache policy differs from the public cache contract.' >&2; exit 1; }
    asset=$(python3 -c 'import re,sys; m=re.search(r"/assets/site\.[0-9a-f]+\.css", open(sys.argv[1], encoding="utf-8").read()); print(m.group(0) if m else "")' "$tmp/installing")
    [[ -n "$asset" ]] || { echo 'Guides HTML has no versioned site CSS.' >&2; exit 1; }
    guides_curl --fail --silent --show-error --dump-header "$tmp/asset-headers" "$base$asset" -o "$tmp/asset"
    cache_policy_has "$tmp/asset-headers" public max-age=31536000 immutable ||
      { echo 'Guides asset cache policy differs from the immutable cache contract.' >&2; exit 1; }
    echo 'Guides HTML and asset cache policies match the public cache contract.'
    guides_curl --fail --silent --show-error -H 'Accept: text/markdown' "$base/installing" >"$tmp/negotiated"
    guides_curl --fail --silent --show-error "$base/installing.md" >"$tmp/twin"
    cmp -s "$tmp/negotiated" "$tmp/twin" || { echo 'Guides Markdown negotiation differs from its twin.' >&2; exit 1; }
    guides_curl --fail --silent --show-error "$base/guides.json" |
      jq -e '[.parts[].chapters[].slug] | index("installing") != null' >/dev/null
    # An explicit method keeps this check to one request in proof_curl.
    guides_curl --request GET --fail --silent --show-error -H 'Accept: application/json;q=0' \
      --dump-header "$tmp/search-headers" -o "$tmp/search-body" "$base/search?q=install"
    IFS= read -r doctype < "$tmp/search-body" || doctype=
    if ! awk '
      /^HTTP\/[0-9.]+[[:space:]]/ {
        code = $2
        sub(/\r$/, "", code)
        content_type = ""
        count = 0
        next
      }
      {
        line = $0
        sub(/\r$/, "", line)
        if (tolower(line) ~ /^content-type:[[:space:]]*/) {
          sub(/^[^:]*:[[:space:]]*/, "", line)
          content_type = tolower(line)
          count++
        }
      }
      END {
        if (code != "200" || count != 1 || content_type !~ /^text\/html([;[:space:]]|$)/) exit 1
      }
    ' "$tmp/search-headers" ||
       [[ "$doctype" != '<!doctype html>' ]] ||
       ! grep -Fq '<title>Search: install ' "$tmp/search-body"; then
      echo 'Guides search q=0 failed: expected HTTP 200 with the HTML search page.' >&2; exit 1
    fi
    echo 'Guides search q=0: HTTP 200 text/html.'
    if [[ "$proof_mode" == direct ]]; then
      curl --fail --silent --show-error "$IYI_GUIDES_API_URL/api/v1/versions" |
        jq -e '.versions[0].version == "0.22.0"' >/dev/null
      echo 'Guides candidate and live Try API: passed.'
    else
      try_curl --fail --silent --show-error "$base/api/v1/versions" |
        jq -e '.versions[0].version == "0.22.0"' >/dev/null
      echo 'Guides health, noindex, Markdown, content and same-origin API: passed.'
    fi
  )
fi
