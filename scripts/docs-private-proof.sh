#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_docs_accounts_ready:-false}" == true ]] || { echo 'Docs accounts are not ready.' >&2; exit 1; }
jq -e '.["iyi-docs"] | type == "string" and test("[^[:space:]]")' \
  <<<"${TF_VAR_service_images:?missing service images}" >/dev/null || { echo 'Docs image is missing.' >&2; exit 1; }
base=${IYI_DOCS_PROOF_URL:?missing Docs proof audience}
: "${IYI_DOCS_PROOF_TOKEN:?missing Docs proof identity}"
[[ "$base" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || {
  echo 'Invalid Docs proof audience.' >&2; exit 1
}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fail() { echo "$*" >&2; exit 1; }

# Read one header from the final response, refusing duplicates.
header_value() {
  awk -v wanted="$1" '
    /^HTTP\/[0-9.]+[[:space:]]/ { count = 0; value = ""; next }
    index($0, ":") {
      name = tolower(substr($0, 1, index($0, ":") - 1))
      if (name == wanted) {
        value = substr($0, index($0, ":") + 1)
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
        count++
      }
    }
    END { if (count != 1) exit 1; print value }
  ' "$tmp/headers"
}

fetch() {
  local path=$1 expected=$2 status
  status=$(printf 'header = "Authorization: Bearer %s"\n' "$IYI_DOCS_PROOF_TOKEN" |
    curl -q --silent --show-error --connect-timeout 5 --max-time 30 --config - \
      --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}' "$base$path") ||
    fail "Docs request failed: $path"
  [[ "$status" == "$expected" ]] || fail "Docs $path returned HTTP $status, expected $expected."
}

content_type() {
  local actual
  actual=$(header_value content-type) || fail "Missing or duplicate Content-Type for $1."
  actual=$(printf '%s\n' "$actual" | awk -F ';' '{ gsub(/^[[:space:]]+|[[:space:]]+$/, "", $1); print tolower($1) }')
  [[ "$actual" == "$2" ]] || fail "Unexpected Content-Type for $1: $actual."
}

fetch /health 200
[[ "$(<"$tmp/body")" == ok ]] || fail 'Docs health did not return ok.'

fetch /std 200
content_type /std text/html
csp=$(header_value content-security-policy) || fail 'Missing or duplicate Docs CSP.'
[[ "$csp" == "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'" ]] || fail 'Docs CSP differs from the pinned renderer.'
nosniff=$(header_value x-content-type-options) || fail 'Missing or duplicate Docs nosniff header.'
[[ "$nosniff" == nosniff ]] || fail 'Docs nosniff header is invalid.'
grep -Fq '<h1 class="docs-type-name">Standard library</h1>' "$tmp/body" || fail 'Docs standard library index is missing.'

fetch /std/json 200
content_type /std/json text/html
grep -Fq '<h1 class="docs-type-name">std/json</h1>' "$tmp/body" || fail 'Docs JSON module page is missing.'
fetch /std/json/-/index.md 200
content_type /std/json/-/index.md text/markdown
grep -Fxq '# std/json' "$tmp/body" || fail 'Docs JSON Markdown is missing.'
fetch /std/json/-/exports.json 200
content_type /std/json/-/exports.json application/json
jq -e '.compiler == "0.22.0" and any(.modules[]?; .module == "json" or .module == "std/json")' "$tmp/body" >/dev/null ||
  fail 'Docs JSON exports do not identify the expected compiler and module.'
fetch /docs-assets/docs.css 200
content_type /docs-assets/docs.css text/css
grep -Fq '@font-face' "$tmp/body" || fail 'Docs stylesheet is missing.'

# A renderer-generated 404 must not be confused with bytes from the store.
for path in /current /index/x /exports/x /builds/x; do
  fetch "$path" 404
  content_type "$path" text/html
  grep -Fq "<p class=\"build-state-copy\">No module at ${path#/}.</p>" "$tmp/body" ||
    fail "Docs $path did not return the renderer's 404 page."
done

# Request the same run.app origin without credentials and bypass caches.
status=$(curl -q --silent --show-error --connect-timeout 5 --max-time 30 \
  --header 'Cache-Control: no-cache' --header 'Pragma: no-cache' \
  --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}' \
  "$base/health?docs-private-proof=${GITHUB_RUN_ID:-$$}-${RANDOM}") || fail 'Anonymous Docs request failed.'
[[ "$status" == 403 ]] || fail "Anonymous Docs returned HTTP $status, expected 403."
awk '
  /^HTTP\/[0-9.]+[[:space:]]/ { count = 0; bad = 0; next }
  tolower($1) == "age:" { count++; value = $2; gsub(/\r/, "", value); if (value !~ /^0+$/) bad = 1 }
  tolower($1) ~ /^x-(cache|proxy-cache):$/ && tolower($0) ~ /hit/ { bad = 1 }
  END { if (count > 1 || bad) exit 1 }
' "$tmp/headers" || fail 'Anonymous Docs refusal may have been cached.'
echo 'Docs private health, renderer, exports, assets, store boundaries and anonymous refusal passed.'
