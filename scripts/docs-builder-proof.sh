#!/usr/bin/env bash
set -euo pipefail

origin=${IYI_DOCS_BUILDER_URL:?missing builder URL}
token=${IYI_DOCS_BUILDER_TOKEN:?missing builder ID token}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || { echo 'Invalid builder audience.' >&2; exit 1; }
[[ "$token" =~ ^[A-Za-z0-9._-]+$ ]] || { echo 'Invalid builder token.' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# `curl --fail` discards the body of an HTTP error, which is the only place the
# builder reports why a probe failed. Keep the status and print a bounded,
# printable-ASCII body instead.
fetch() {
  local method=$1 path=$2 output=$3 code
  : >"$output"
  if ! code=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
      curl -q --silent --show-error --connect-timeout 5 --max-time 1000 \
        --config - --request "$method" --output "$output" --write-out '%{http_code}' "$origin$path"); then
    printf 'Builder %s transport failure (status %s).\n' "$path" "${code:-unavailable}" >&2
    return 1
  fi
  if [[ ! "$code" =~ ^2[0-9][0-9]$ ]]; then
    printf 'Builder %s returned status %s; body: ' "$path" "$code" >&2
    LC_ALL=C head -c 4096 "$output" | LC_ALL=C tr -cd '\11\12\15\40-\176' >&2
    printf '\n' >&2
    return 1
  fi
}
gcloud run services describe iyi-docs-builder-c --project=iyi-lang --region=us-central1 --format=json >"$tmp/service"
revision=$(jq -er '.status.latestReadyRevisionName | select(type == "string" and test("^[a-zA-Z0-9-]+$"))' "$tmp/service")
jq -e --arg rev "$revision" '.status.latestCreatedRevisionName == $rev and
  (.status.traffic | length == 1 and .[0].revisionName == $rev and .[0].percent == 100)' "$tmp/service" >/dev/null
# Liveness and health are bounded independently of the longer hostile probes.
# Curl must return the response code even for HTTP 503; transport errors fail.
fetch_status() {
  local path=$1 output=$2 max_seconds=$3
  : >"$output"
  if ! status=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
      curl -q --silent --show-error --connect-timeout 5 --max-time "$max_seconds" \
        --max-filesize 4096 --config - --request GET --output "$output" \
        --write-out '%{http_code}' "$origin$path"); then
    printf 'Builder %s transport failure (status %s); body: ' "$path" "${status:-unavailable}" >&2
    LC_ALL=C head -c 4096 "$output" | LC_ALL=C tr -cd '\11\12\15\40-\176' >&2
    printf '\n' >&2
    return 1
  fi
  if [[ ! "$status" =~ ^[0-9]{3}$ ]] || (( $(wc -c <"$output") > 4096 )); then
    printf 'Builder %s returned invalid or oversized response (status %s); body: ' "$path" "$status" >&2
    LC_ALL=C head -c 4096 "$output" | LC_ALL=C tr -cd '\11\12\15\40-\176' >&2
    printf '\n' >&2
    return 1
  fi
}
fail_health() {
  printf 'Builder %s returned status %s; body: ' "$1" "$status" >&2
  LC_ALL=C head -c 4096 "$2" | LC_ALL=C tr -cd '\11\12\15\40-\176' >&2
  printf '\n' >&2
  exit 1
}
fetch_status /live "$tmp/live" 10 || exit 1
# shellcheck source=scripts/docs-auth-retry.sh
source scripts/docs-auth-retry.sh
docs_retry_first_403 iyi-docs-builder-c /live "$tmp/live" 10 || exit 1
if [[ "$status" != 200 ]] || ! jq -es 'length == 1 and .[0] == {"ok":true}' "$tmp/live" >/dev/null; then
  fail_health /live "$tmp/live"
fi

# Retry only the explicitly transient boot state, never a failed self-test.
deadline=$((SECONDS + 900))
while :; do
  remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || { echo 'Builder startup timed out after 900 seconds.' >&2; exit 1; }
  request_timeout=$((remaining < 10 ? remaining : 10))
  fetch_status /health "$tmp/health" "$request_timeout" || exit 1
  if [[ "$status" == 200 ]]; then
    break
  fi
  if [[ "$status" != 503 ]] || ! jq -es 'length == 1 and .[0].ok == false and .[0].reason == "startup in progress"' "$tmp/health" >/dev/null; then
    fail_health /health "$tmp/health"
  fi
  remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || { echo 'Builder startup timed out after 900 seconds.' >&2; exit 1; }
  sleep "$((remaining < 2 ? remaining : 2))"
done
jq -es --arg rev "$revision" 'length == 1 and (.[0] |
  .ok == true and .confined == true and .unsafe == false and .revision == $rev and
  (.pipeline | type == "string" and test("^[0-9a-f]{64}$")) and
  .compiler.version == "0.22.0" and .compiler.sha256 == "a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038")' "$tmp/health" >/dev/null || fail_health /health "$tmp/health"
pipeline=$(jq -er '.pipeline' "$tmp/health")
jq -r '"Builder identity: revision=\(.revision) pipeline=\(.pipeline) compiler=\(.compiler.version) compiler_sha256=\(.compiler.sha256)"' "$tmp/health"
# The probe can land on a second instance that is still booting. Only that is retried.
deadline=$((SECONDS + 900))
until fetch POST /probe "$tmp/probes" 2>"$tmp/probe-error"; do
  if (( SECONDS >= deadline )) ||
    ! jq -es 'length == 1 and .[0].ok == false and .[0].reason == "startup in progress"' "$tmp/probes" >/dev/null 2>&1; then
    cat "$tmp/probe-error" >&2
    exit 1
  fi
  sleep 2
done
python3 scripts/check-docs-builder-probes.py "$tmp/probes"
fetch_status /health "$tmp/after" 10 || exit 1
[[ "$status" == 200 ]] || fail_health /health "$tmp/after"
jq -es --arg rev "$revision" --arg pipeline "$pipeline" 'length == 1 and (.[0] | .ok == true and .confined == true and .unsafe == false and .revision == $rev and .pipeline == $pipeline)' "$tmp/after" >/dev/null || fail_health /health "$tmp/after"
jq -n --arg revision "$revision" --arg pipeline "$pipeline" '{revision: $revision, pipeline: $pipeline}' >"$tmp/attestation"
object="gs://iyi-iyi-lang-docs-objects/attest/$revision.json"
if ! gcloud storage cp --if-generation-match=0 "$tmp/attestation" "$object" >/dev/null; then
  # A previously attested revision may be reused, but the existing identity must match.
  gcloud storage cat "$object" >"$tmp/existing"
  jq -e --arg rev "$revision" --arg pipeline "$pipeline" '.revision == $rev and .pipeline == $pipeline' "$tmp/existing" >/dev/null
fi
printf 'Builder attestation: %s\n' "$object"
