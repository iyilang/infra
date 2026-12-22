#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_docs_accounts_ready:-false}" == true ]] || { echo 'Docs accounts are not ready.' >&2; exit 1; }
jq -e '.["iyi-docs"] | type == "string" and test("[^[:space:]]")' \
  <<<"${TF_VAR_service_images:?missing service images}" >/dev/null || { echo 'Docs image is missing.' >&2; exit 1; }
pipeline=$(jq -ers '
  if length != 1 or (.[0] | type) != "object" then error("invalid rollout")
  else .[0] |
    if keys == ["public"] and (.public | type) == "boolean" then "off"
    elif keys == ["on_demand", "pipeline", "public"] and
         (.public | type) == "boolean" and (.on_demand | type) == "boolean" and
         (.pipeline == "off" or .pipeline == "dark" or .pipeline == "on") and
         (.pipeline != "on" or .public == true) and
         (.on_demand == false or .pipeline == "on")
    then .pipeline else error("invalid rollout") end
  end
' deploy/docs.json) || { echo 'Invalid Docs rollout configuration.' >&2; exit 1; }
mode=${IYI_DOCS_PROOF_MODE:-private}
origin=${IYI_DOCS_PROOF_URL:?missing Docs proof audience}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || {
  echo 'Invalid Docs proof audience.' >&2; exit 1
}
case "$mode" in
  private)
    : "${IYI_DOCS_PROOF_TOKEN:?missing Docs proof identity}"
    bases=("$origin")
    ;;
  public)
    [[ -z "${IYI_DOCS_PROOF_TOKEN:-}" ]] || { echo 'Public Docs proof must be anonymous.' >&2; exit 1; }
    bases=(https://iyi-docs.web.app https://iyi-docs.firebaseapp.com "$origin" https://docs.iyi.dev)
    selected=$(jq -r '
      if type == "object" and keys == ["sites"] and (.sites | type == "array") and
         all(.sites[]; type == "string") and ((.sites | length) == (.sites | unique | length))
      then (.sites | index("iyi-docs") != null)
      else error("invalid domain selection") end
    ' deploy/custom-domains.json) || { echo 'Invalid Docs domain selection.' >&2; exit 1; }
    case "${TF_VAR_custom_domains_enabled:-false}" in
      true) selected=true ;;
      false) ;;
      *) echo 'Invalid custom domains flag.' >&2; exit 1 ;;
    esac
    [[ "$selected" == true ]] || { echo 'Docs canonical domain is not selected.' >&2; exit 1; }
    bash scripts/docs-domain-ready.sh || { echo 'Docs canonical domain is not ready for proof.' >&2; exit 1; }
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

require_noindex() {
  awk '
    /^HTTP\/[0-9.]+[[:space:]]/ { found = 0; next }
    index($0, ":") && tolower(substr($0, 1, index($0, ":") - 1)) == "x-robots-tag" {
      value = tolower(substr($0, index($0, ":") + 1))
      count = split(value, directives, ",")
      scoped = 0
      for (i = 1; i <= count; i++) {
        directive = directives[i]
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", directive)
        if (directive ~ /^[a-z0-9_-]+[[:space:]]*:/ &&
            directive !~ /^(max-snippet|max-image-preview|max-video-preview|unavailable_after)[[:space:]]*:/) scoped = 1
        if (!scoped && directive == "noindex") found = 1
      }
    }
    END { if (!found) exit 1 }
  ' "$tmp/headers"
}

require_indexable() {
  python3 - "$tmp/headers" "$tmp/body" "https://docs.iyi.dev$1" <<'PY'
from html.parser import HTMLParser
from pathlib import Path
import re
import sys

restrictive = re.compile(r"(?<![a-z0-9_-])(noindex|nofollow|none)(?![a-z0-9_-])", re.I)
headers = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
current = []
for line in headers:
    if line.startswith("HTTP/"):
        current = []
    elif ":" in line:
        name, value = line.split(":", 1)
        if name.lower() == "x-robots-tag":
            current.append(value)

class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocked = False
        self.canonical = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = (attrs.get("name") or "").lower()
        if tag == "meta" and (name == "robots" or name.endswith("bot")):
            self.blocked |= bool(restrictive.search(attrs.get("content") or ""))
        if tag == "link" and "canonical" in (attrs.get("rel") or "").lower().split():
            self.canonical.append(attrs.get("href"))

page = Page()
page.feed(Path(sys.argv[2]).read_text(encoding="utf-8"))
if any(restrictive.search(value) for value in current) or page.blocked or page.canonical != [sys.argv[3]]:
    sys.exit(1)
PY
}

require_uncached() {
  awk '
    /^HTTP\/[0-9.]+[[:space:]]/ { count = 0; bad = 0; next }
    index($0, ":") {
      name = tolower(substr($0, 1, index($0, ":") - 1))
      value = substr($0, index($0, ":") + 1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
      if (name == "age") { count++; if (value !~ /^0+$/) bad = 1 }
      if (name ~ /^x-(cache|proxy-cache)$/ && tolower(value) ~ /hit/) bad = 1
    }
    END { if (count > 1 || bad) exit 1 }
  ' "$tmp/headers"
}

describe_response() {
  local path=$1 status=$2 media_type
  printf 'Docs response: %s %s%s\n' "$status" "$base" "$path" >&2
  if require_noindex; then
    echo 'Docs unscoped noindex: present.' >&2
  else
    echo 'Docs unscoped noindex: absent.' >&2
  fi
  if require_uncached; then
    echo 'Docs cache indicator: no hit or nonzero age reported.' >&2
  else
    echo 'Docs cache indicator: cached or invalid.' >&2
  fi
  if media_type=$(header_value content-type); then
    media_type=$(printf '%s\n' "$media_type" | awk -F ';' '{ gsub(/^[[:space:]]+|[[:space:]]+$/, "", $1); print tolower($1) }')
    if [[ "$media_type" == text/html ]]; then
      echo 'Docs content-type: text/html.' >&2
    else
      echo 'Docs content-type: other.' >&2
    fi
  else
    echo 'Docs content-type: missing or duplicate.' >&2
  fi
  if awk '
    /^HTTP\/[0-9.]+[[:space:]]/ { found = 0; next }
    index($0, ":") && tolower(substr($0, 1, index($0, ":") - 1)) == "location" { found = 1 }
    END { if (!found) exit 1 }
  ' "$tmp/headers"; then
    echo 'Docs redirect location: present.' >&2
  else
    echo 'Docs redirect location: absent.' >&2
  fi
  if [[ "$status" == 404 ]]; then
    if grep -Fq '<title>Page not found | iyi docs</title>' "$tmp/body"; then
      echo 'Docs 404 renderer title marker: present.' >&2
    else
      echo 'Docs 404 renderer title marker: absent.' >&2
    fi
  fi
}

fetch() {
  local path=$1 expected=$2 status
  local -a options=(-q --silent --show-error --connect-timeout 5 --max-time 30
    --header 'Cache-Control: no-cache' --header 'Pragma: no-cache'
    --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}')
  if [[ "$mode" == private ]]; then
    status=$(printf 'header = "Authorization: Bearer %s"\n' "$IYI_DOCS_PROOF_TOKEN" |
      curl "${options[@]}" --config - "$base$path") || fail "Docs request failed: $base$path"
  else
    status=$(curl "${options[@]}" "$base$path") || fail "Docs request failed: $base$path"
  fi
  response_path=$path
  response_status=$status
  if [[ "$status" != "$expected" ]]; then
    describe_response "$path" "$status"
    fail "Docs $base$path returned HTTP $status, expected $expected."
  fi
  if [[ "$mode" == public ]]; then
    case "$base:$path:$status" in
      https://docs.iyi.dev:/:200|https://docs.iyi.dev:/std:200|https://docs.iyi.dev:/browse:200|\
      https://docs.iyi.dev:/packages:200|https://docs.iyi.dev:/std/json:200)
        if ! require_indexable "$path"; then
          describe_response "$path" "$status"
          fail "Docs $base$path is not indexable at its canonical URL."
        fi
        ;;
      *)
        if ! require_noindex; then
          describe_response "$path" "$status"
          fail "Docs $base$path lacks an unscoped noindex directive."
        fi
        ;;
    esac
  fi
  if [[ "$expected" == 404 && "${3:-}" != allow-cached ]] && ! require_uncached; then
    describe_response "$path" "$status"
    fail "Docs $base$path may have been cached."
  fi
}

content_type() {
  local actual
  actual=$(header_value content-type) || {
    describe_response "$response_path" "$response_status"
    fail "Missing or duplicate Content-Type for $1."
  }
  actual=$(printf '%s\n' "$actual" | awk -F ';' '{ gsub(/^[[:space:]]+|[[:space:]]+$/, "", $1); print tolower($1) }')
  [[ "$actual" == "$2" ]] || {
    describe_response "$response_path" "$response_status"
    fail "Unexpected Content-Type for $1."
  }
}

for base in "${bases[@]}"; do
if [[ "$mode" == public ]]; then
  fetch / 200
  content_type / text/html
  grep -Fq '<h1 class="docs-type-name">iyi documentation</h1>' "$tmp/body" || fail 'Docs home page is missing.'
  if [[ "$base" == https://docs.iyi.dev ]]; then
    fetch /robots.txt 200
    content_type /robots.txt text/plain
    [[ "$(<"$tmp/body")" == $'User-agent: *\nAllow: /\nSitemap: https://docs.iyi.dev/sitemap.xml' ]] ||
      fail 'Docs robots.txt does not allow crawling with the canonical sitemap.'
    fetch /sitemap.xml 200
    content_type /sitemap.xml application/xml
    python3 - "$tmp/body" <<'PY' || fail 'Docs sitemap does not name the canonical public pages.'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
locations = [entry.text for entry in root.findall(ns + "url/" + ns + "loc")]
expected = {"https://docs.iyi.dev" + path for path in ("/", "/std", "/browse", "/packages", "/std/json")}
if (root.tag != ns + "urlset" or not expected.issubset(locations) or
        any(not url or not url.startswith("https://docs.iyi.dev/") for url in locations)):
    sys.exit(1)
PY
  fi
fi

fetch /health 200
[[ "$(<"$tmp/body")" == ok ]] || fail 'Docs health did not return ok.'

fetch /std 200
content_type /std text/html
csp=$(header_value content-security-policy) || fail 'Missing or duplicate Docs CSP.'
[[ "$csp" == "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'" ]] || fail 'Docs CSP differs from the pinned renderer.'
nosniff=$(header_value x-content-type-options) || fail 'Missing or duplicate Docs nosniff header.'
[[ "$nosniff" == nosniff ]] || fail 'Docs nosniff header is invalid.'
grep -Fq '<h1 class="docs-type-name">Standard library</h1>' "$tmp/body" || fail 'Docs standard library index is missing.'
grep -Fq 'in 17 groups' "$tmp/body" || fail 'Docs standard library index is missing its groups.'
grep -Fq 'Text and strings' "$tmp/body" || fail 'Docs standard library index is missing its categories.'

# Derive the real object paths and an on-mode catalog example from the index.
fetch /std/-/exports.json 200
content_type /std/-/exports.json application/json
store=$(jq -er --arg pipeline "$pipeline" '
  [.objects[]?.path] as $objects
  | [.std.modules[]? | select(.module == "std/json")] as $records
  | .std.exports["std/json"] as $export
  | select((.generation | type == "string" and
      if $pipeline == "on" then test("^[A-Za-z0-9_.+-]+$") and . != "." and . != ".."
      else test("^std-[0-9a-f]{64}$") end)
      and .compiler.version == "0.22.0"
      and ($records | length) == 1
      and $records[0].status == "built" and $records[0].exports == $export
      and ($records[0].record | type == "string" and test("^builds/std/@v/0\\.22\\.0/std/json/[0-9a-f]{64}\\.json$"))
      and ($export | type == "string" and test("^exports/sha256/[0-9a-f]{64}\\.json$"))
      and (($objects | index($records[0].record)) != null)
      and (($objects | index($export)) != null))
  | .generation, "current", "index/\(.generation).json", $export, $records[0].record
' "$tmp/body") || fail 'Docs index does not name the expected store objects.'
generation=
objects=()
while IFS= read -r line; do
  if [[ -z "$generation" ]]; then generation=$line; else objects+=("$line"); fi
done <<<"$store"
[[ ${#objects[@]} == 4 ]] || fail 'Docs index does not name the expected store objects.'
community=
if [[ "$pipeline" == on ]]; then
  community=$(jq -er '
    if (.modules | type) != "array" then error("invalid community index") else
      [.modules[] | select(.listed != false and .kind != "application" and (.versions | type == "array"))
       | .module | select(type == "string" and
           test("^github\\.com/[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*(/v[0-9]+)?$") and
           (contains("..") | not))] | first // ""
    end
  ' "$tmp/body") || fail 'Docs index has an invalid community package list.'
fi

fetch /browse 200
content_type /browse text/html
grep -Fq '<h1 class="docs-type-name">Browse documentation</h1>' "$tmp/body" || fail 'Docs browse page is missing.'
if [[ "$pipeline" == on && -n "$community" ]]; then
  grep -Fq "<a class=\"package-name\" href=\"/$community\">" "$tmp/body" ||
    fail 'Docs browse page is missing a published community package.'
else
  grep -Fq 'No community packages are documented here yet.' "$tmp/body" || fail 'Docs browse page is missing its packages empty state.'
fi

fetch /packages 200
content_type /packages text/html
if [[ "$pipeline" == on && -n "$community" ]]; then
  grep -Fq "<a class=\"package-name\" href=\"/$community\">" "$tmp/body" ||
    fail 'Docs packages page is missing a published community package.'
else
  grep -Fq 'No community packages are documented here yet.' "$tmp/body" || fail 'Docs packages page is missing its empty state.'
fi

fetch '/search?q=json' 200
content_type /search text/html
grep -Fq '<h1 class="docs-type-name">Search documentation</h1>' "$tmp/body" || fail 'Docs search page is missing.'
grep -Fq 'href="/std/json"' "$tmp/body" || fail 'Docs search did not find the JSON module.'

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
fetch /chrome/fonts.css 200
content_type /chrome/fonts.css text/css
grep -Fq '@font-face' "$tmp/body" || fail 'Docs font stylesheet is missing.'

# Use a fresh path per host so a cached 404 cannot stand in for the renderer.
token="docs-proof-$(od -An -N16 -tx1 /dev/urandom | tr -d '[:space:]')"
fetch "/$token" 404
content_type "/$token" text/html
cp "$tmp/body" "$tmp/control"
if ! grep -Fq '<title>Page not found | iyi docs</title>' "$tmp/control" ||
  ! grep -Eq "<p class=\"(build-state-copy|docs-summary)\">No module at $token\.</p>" "$tmp/control" ||
  ! jq -Rse --arg token "$token" 'split($token) | length == 4' "$tmp/control" >/dev/null ||
  [[ $(tail -c 14 "$tmp/control") != '</body></html>' ]]; then
  describe_response "$response_path" "$response_status"
  fail "Docs /$token did not return the renderer's 404 page."
fi
# The current pointer names the generation; the other store objects are JSON.
if grep -Eq '[{}]' "$tmp/control" || grep -Fq "index/$generation.json" "$tmp/control"; then
  describe_response "$response_path" "$response_status"
  fail 'Docs 404 page contains store bytes.'
fi
check_store_response() {
  local object=$1
  content_type "/$object" text/html
  cmp -s "$tmp/expected" "$tmp/body" || {
    describe_response "$response_path" "$response_status"
    fail "Docs /$object did not return the renderer's exact 404 page."
  }
}
for object in "${objects[@]}"; do
  jq -Rjs --arg token "$token" --arg path "$object" 'split($token) | join($path)' "$tmp/control" >"$tmp/expected"
  fetch "/$object" 404 allow-cached
  check_store_response "$object"
  if ! require_uncached; then
    fetch "/$object?docs-proof=$token" 404
    check_store_response "$object"
  fi
done
done

if [[ "$mode" == private ]]; then

# Request the same run.app origin without credentials and bypass caches.
status=$(curl -q --silent --show-error --connect-timeout 5 --max-time 30 \
  --header 'Cache-Control: no-cache' --header 'Pragma: no-cache' \
  --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}' \
  "$base/health?docs-private-proof=${GITHUB_RUN_ID:-$$}-${RANDOM}") || fail 'Anonymous Docs request failed.'
[[ "$status" == 403 ]] || fail "Anonymous Docs returned HTTP $status, expected 403."
require_uncached || fail 'Anonymous Docs refusal may have been cached.'
fi
echo "Docs $mode health, renderer, exports, assets and store boundaries passed."
