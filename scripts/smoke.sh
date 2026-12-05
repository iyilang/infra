#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"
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
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
if [[ "${IYI_TRY_PROOF_MODE:-false}" == true ]]; then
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
    curl --fail --silent --show-error https://iyi-packs.web.app/health >"$tmp/health"
    printf ok | cmp -s - "$tmp/health" || { echo 'Packs health did not return ok.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/body" --dump-header "$tmp/headers" --write-out '%{http_code}' https://iyi-packs.web.app/)
    [[ "$status" == 200 ]] || { echo "Packs returned HTTP $status." >&2; exit 1; }
    grep -iqE '^x-robots-tag:[[:space:]]*.*noindex' "$tmp/headers" || { echo 'Packs noindex header missing.' >&2; exit 1; }
    grep -Fq '<link rel="canonical" href="https://iyi-packs.web.app/">' "$tmp/body" || { echo 'Packs canonical link missing.' >&2; exit 1; }
    curl --fail --silent --show-error https://iyi-packs.web.app/packages.json >"$tmp/packages.json"
    python3 scripts/catalog_guard.py --json "$tmp/packages.json"
    curl --fail --silent --show-error https://iyi-packs.web.app/packages/db >"$tmp/db"
    grep -Fq '<div class="readme">' "$tmp/db" || { echo 'Packs db README section missing.' >&2; exit 1; }
    python3 scripts/check-docs.py https://iyi-packs.web.app github.com/iyilang/db v0.5.0 db
    curl --fail --silent --show-error https://iyi-packs.web.app/github.com/iyilang/db@v0.5.0/-/exports.json >"$tmp/exports.json"
    jq -e '.package == "github.com/iyilang/db"' "$tmp/exports.json" >/dev/null || { echo 'Packs db exports JSON names another package.' >&2; exit 1; }
    status=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' https://iyi-packs.web.app/github.com/domify/slang)
    [[ "$status" == 404 ]] || { echo "Packs slang docs returned HTTP $status, not 404." >&2; exit 1; }
    curl --fail --silent --show-error https://iyi-packs.web.app/packages/slang >"$tmp/slang"
    grep -Fq 'Docs are not built for slang' "$tmp/slang" || { echo 'Packs slang page does not say docs are not built.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/pg" --write-out '%{http_code}' https://iyi-packs.web.app/github.com/iyilang/pg@v0.6.0/pg)
    [[ "$status" == 404 ]] || { echo "Packs pg v0.6.0 docs returned HTTP $status, not 404." >&2; exit 1; }
    grep -Fq 'takes a block it does not describe' "$tmp/pg" || { echo 'Packs pg v0.6.0 page does not show the recorded reason.' >&2; exit 1; }
    status=$(curl --silent --show-error --output "$tmp/deque" --write-out '%{http_code}' https://iyi-packs.web.app/packages/deque)
    [[ "$status" == 200 ]] || { echo "Deque returned HTTP $status." >&2; exit 1; }
    grep -Fq '<h1>Deque</h1>' "$tmp/deque" || { echo 'Deque heading is missing or has an accent span.' >&2; exit 1; }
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
    if grep -Eiq 'https?://' "$tmp/home"; then
      echo 'Newsletter home contains an absolute HTTP URL.' >&2; exit 1
    fi
    curl --fail --silent --show-error "$base/archive" > "$tmp/archive"
    grep -Fq 'No issues have been sent yet.' "$tmp/archive"
    status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$base/fonts/courier-prime-latin-400-normal.woff2")
    [[ "$status" == 200 ]] || { echo "Newsletter font returned $status." >&2; exit 1; }
    echo 'Newsletter smoke checks passed.'
  )
fi

if [[ "${TF_VAR_try_accounts_ready:-false}" == true && "${IYI_TRY_PROOF_MODE:-false}" == true ]] && jq -e 'has("iyi-try")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=${IYI_TRY_PROOF_URL:?missing Try preview URL}
    try_curl --fail --silent --show-error "$base/health" | jq -e '.status == "ok"' >/dev/null
    try_curl --fail --silent --show-error --dump-header "$tmp/headers" "$base/" -o "$tmp/home"
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers" || { echo 'Try noindex header missing.' >&2; exit 1; }
    try_curl --fail --silent --show-error "$base/api/v1/versions" | jq -e '.versions[0].version == "0.22.0"' >/dev/null

    runner_urls=${IYI_TRY_RUNNER_REFUSE_URLS:-}
    if [[ -z "$runner_urls" ]]; then
      runner_urls=$(gcloud run services describe iyi-try-runner --project=iyi-lang --region=us-central1 --format='value(status.url)')
    fi
    read -r -a runner_targets <<<"$runner_urls"
    (( ${#runner_targets[@]} > 0 )) || { echo 'Runner URL is unavailable.' >&2; exit 1; }
    for runner_url in "${runner_targets[@]}"; do
      [[ "$runner_url" =~ ^https://[a-z0-9.-]+\.run\.app$ ]] || { echo 'Invalid runner URL.' >&2; exit 1; }
      status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' -X POST "$runner_url/execute")
      [[ "$status" == 403 ]] || { echo "Anonymous runner request returned HTTP $status, not 403." >&2; exit 1; }
    done

    try_curl --fail --silent --show-error -H 'Content-Type: application/json' \
      --data-binary '{"source":"puts \"hello, iyi\"\n","fresh":true}' \
      "$base/api/v1/run" >"$tmp/hello.json"
    jq -e '.phase == "run" and .exit_code == 0 and .stdout == "hello, iyi\n"' "$tmp/hello.json" >/dev/null || {
      echo 'Try hello failed through the front.' >&2; exit 1;
    }

    case "${IYI_TRY_HOSTILE:-preview}" in
      preview)
        runner_pin=$(jq -er '."try-runner".commit | select(test("^[0-9a-f]{40}$"))' deploy/images.json)
        fixtures="https://raw.githubusercontent.com/iyilang/try/$runner_pin/runner/fixtures"
        curl --fail --silent --show-error "$fixtures/hostile.iyi" >"$tmp/hostile.iyi"
        curl --fail --silent --show-error "$fixtures/expect-confined.txt" >"$tmp/expect-confined.txt"
        jq -n --rawfile source "$tmp/hostile.iyi" '{source: $source, fresh: true}' >"$tmp/hostile-request.json"
        try_curl --fail --silent --show-error -H 'Content-Type: application/json' \
          --data-binary @"$tmp/hostile-request.json" "$base/api/v1/run" >"$tmp/hostile-result.json"
        python3 scripts/check-try-probes.py "$tmp/expect-confined.txt" "$tmp/hostile-result.json"
        echo 'Try deployed hostile probe: passed against the pinned runner expectations.'
        ;;
      compat)
        stage="${RUNNER_TEMP:?missing runner temp}/iyi-try-stage.json"
        evidence="$RUNNER_TEMP/iyi-try-evidence.jsonl"
        jq -e --slurpfile stage "$stage" '
          $stage[0] as $s | ($s.mode == "zero-downtime" and $s.runner.candidate == true) and
          any(.[]; .phase == "compat-new" and .status == "passed" and .tx == $s.tx) and
          (($s.proof.old_url == null) or any(.[]; .phase == "compat-old" and .status == "passed" and .tx == $s.tx))
        ' -s "$evidence" >/dev/null || { echo 'Hostile proof requires the compatibility checks.' >&2; exit 1; }
        ;;
      *) echo 'Invalid hostile proof target.' >&2; exit 1 ;;
    esac

    # Every path shares the same identity, even with forged address headers.
    front_url=${IYI_TRY_DIRECT_URL:-}
    if [[ -z "$front_url" ]]; then
      front_url=$(gcloud run services describe iyi-try --project=iyi-lang --region=us-central1 --format='value(status.url)')
    fi
    [[ "$front_url" =~ ^https://[a-z0-9.-]+\.run\.app$ ]] || { echo 'Front URL is unavailable.' >&2; exit 1; }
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
    printf 'TRY-IP-001 Hosting normal: '; jq -c '.client | {ip, source}' "$tmp/ip-normal.json"
    printf 'TRY-IP-001 Hosting forged headers: '; jq -c '.client | {ip, source}' "$tmp/ip-hosting-forged.json"
    printf 'TRY-IP-001 direct run.app forged headers: '; jq -c '.client | {ip, source}' "$tmp/ip-direct-forged.json"
    echo 'TRY-IP-001 checks shared identity over IPv4; raw forwarded headers and IPv6 remain unverified.'
  )
fi

if [[ "${TF_VAR_try_accounts_ready:-false}" == true && "${IYI_TRY_PROOF_MODE:-false}" == true ]] && jq -e 'has("iyi-guides")' <<<"$images" >/dev/null; then
  (
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=${IYI_GUIDES_PROOF_URL:?missing Guides preview URL}
    health=$(guides_curl --fail --silent --show-error "$base/health")
    [[ "$health" == ok ]] || { echo 'Guides health did not return ok.' >&2; exit 1; }
    guides_curl --fail --silent --show-error --dump-header "$tmp/headers" "$base/installing" -o "$tmp/installing"
    grep -Eiq '^x-robots-tag:.*noindex' "$tmp/headers" || { echo 'Guides noindex header missing.' >&2; exit 1; }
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
    guides_commit=$(jq -er '.guides.commit | select(test("^[0-9a-f]{40}$"))' deploy/images.json)
    guides_curl --fail --silent --show-error "$base/guides.json" |
      jq -e --arg commit "$guides_commit" '.commit == $commit and ([.parts[].chapters[].slug] | index("installing") != null)' >/dev/null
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
    try_curl --fail --silent --show-error "$base/api/v1/versions" |
      jq -e '.versions[0].version == "0.22.0"' >/dev/null
    echo 'Guides health, noindex, Markdown, content and same-origin API: passed.'
  )
fi
