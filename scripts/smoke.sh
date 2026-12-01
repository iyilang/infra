#!/usr/bin/env bash
set -euo pipefail
curl() {
  local arg url=
  for arg in "$@"; do
    [[ "$arg" == https://* ]] && url=$arg
  done
  command curl "$@" || { echo "curl failed: $url" >&2; return 1; }
}
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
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
