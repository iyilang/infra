#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_docs_accounts_ready:-false}" == true ]] || { echo 'Docs accounts are not ready.' >&2; exit 1; }
jq -e '.["iyi-docs"] | type == "string" and test("[^[:space:]]")' \
  <<<"${TF_VAR_service_images:?missing service images}" >/dev/null || { echo 'Docs image is missing.' >&2; exit 1; }
mode=${IYI_DOCS_PROOF_MODE:-private}
case "$mode" in
  private)
    base=${IYI_DOCS_PROOF_URL:?missing Docs proof audience}
    : "${IYI_DOCS_PROOF_TOKEN:?missing Docs proof identity}"
    [[ "$base" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || {
      echo 'Invalid Docs proof audience.' >&2; exit 1
    }
    ;;
  public)
    [[ -z "${IYI_DOCS_PROOF_URL:-}" && -z "${IYI_DOCS_PROOF_TOKEN:-}" ]] || {
      echo 'Public Docs proof must be anonymous and use the fixed Hosting origin.' >&2; exit 1
    }
    base=https://iyi-docs.web.app
    ;;
  *) echo 'Invalid Docs proof mode.' >&2; exit 1 ;;
esac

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
  local -a options=(-q --silent --show-error --connect-timeout 5 --max-time 30
    --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}')
  if [[ "$mode" == private ]]; then
    status=$(printf 'header = "Authorization: Bearer %s"\n' "$IYI_DOCS_PROOF_TOKEN" |
      curl "${options[@]}" --config - "$base$path") || fail "Docs request failed: $path"
  else
    status=$(curl "${options[@]}" "$base$path") || fail "Docs request failed: $path"
  fi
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
if [[ "$mode" == public ]]; then
  referrer=$(header_value referrer-policy) || fail 'Missing or duplicate Docs referrer policy.'
  [[ "$referrer" == strict-origin-when-cross-origin ]] || fail 'Docs referrer policy is invalid.'
  robots=$(header_value x-robots-tag) || fail 'Missing or duplicate Docs noindex header.'
  [[ "${robots,,}" == *noindex* ]] || fail 'Docs noindex header is missing.'
  if ! grep -Fq 'in 17 groups' "$tmp/body" || ! grep -Fq 'Text and strings' "$tmp/body"; then
    fail 'Docs standard library index does not show its categories.'
  fi
  fetch /browse 200
  content_type /browse text/html
  if ! grep -Fq '<h1 class="docs-type-name">Browse documentation</h1>' "$tmp/body"; then
    fail 'Docs browse page is missing.'
  fi
  if ! grep -Fq 'in 17 groups' "$tmp/body"; then
    fail 'Docs browse page does not show the categories.'
  fi
  fetch /packages 200
  content_type /packages text/html
  if ! grep -Fq 'No community packages are documented here yet.' "$tmp/body"; then
    fail 'Docs packages page does not show the std-only empty state.'
  fi
fi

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

# Derive the real baked object paths from the renderer's index.
fetch /std/-/exports.json 200
content_type /std/-/exports.json application/json
store=$(jq -er '
  [.objects[]?.path] as $objects
  | [.std.modules[]? | select(.module == "std/json")] as $records
  | .std.exports["std/json"] as $export
  | select((.generation | type == "string" and test("^std-[0-9a-f]{64}$"))
      and .compiler.version == "0.22.0"
      and ($records | length) == 1
      and $records[0].status == "built" and $records[0].exports == $export
      and ($records[0].record | type == "string" and test("^builds/std/@v/0\\.22\\.0/std/json/[0-9a-f]{64}\\.json$"))
      and ($export | type == "string" and test("^exports/sha256/[0-9a-f]{64}\\.json$"))
      and (($objects | index($records[0].record)) != null)
      and (($objects | index($export)) != null))
  | .generation, "current", "index/\(.generation).json", $export, $records[0].record
' "$tmp/body") || fail 'Docs index does not name the baked store objects.'
generation=
objects=()
while IFS= read -r line; do
  if [[ -z "$generation" ]]; then generation=$line; else objects+=("$line"); fi
done <<<"$store"
[[ ${#objects[@]} == 4 ]] || fail 'Docs index does not name the baked store objects.'

# The 404 frame varies only by this token in the paragraph and two links.
token=docs-proof-absent
fetch "/$token" 404
content_type "/$token" text/html
cp "$tmp/body" "$tmp/control"
if ! grep -Fq '<title>Page not found | iyi docs</title>' "$tmp/control" ||
  ! grep -Fq "<p class=\"build-state-copy\">No module at $token.</p>" "$tmp/control" ||
  ! jq -Rse --arg token "$token" 'split($token) | length == 4' "$tmp/control" >/dev/null ||
  [[ $(tail -c 14 "$tmp/control") != '</body></html>' ]]; then
  fail "Docs /$token did not return the renderer's 404 page."
fi
# The current pointer names the generation; the other store objects are JSON.
if grep -Eq '[{}]' "$tmp/control" || grep -Fq "$generation" "$tmp/control"; then
  fail 'Docs 404 page contains store bytes.'
fi
for object in "${objects[@]}"; do
  fetch "/$object" 404
  content_type "/$object" text/html
  jq -Rjs --arg token "$token" --arg path "$object" 'split($token) | join($path)' "$tmp/control" >"$tmp/expected"
  cmp -s "$tmp/expected" "$tmp/body" || fail "Docs /$object did not return the renderer's exact 404 page."
done

if [[ "$mode" == private ]]; then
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
fi
echo "Docs $mode health, renderer, exports, assets and store boundaries passed."
