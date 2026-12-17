#!/usr/bin/env bash
set -euo pipefail

origin=${IYI_DOCS_BUILDER_URL:?missing builder URL}
token=${IYI_DOCS_BUILDER_TOKEN:?missing builder ID token}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || { echo 'Invalid builder audience.' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch() {
  local method=$1 path=$2 output=$3
  printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -q --fail --silent --show-error --connect-timeout 5 --max-time 1000 \
      --config - --request "$method" --output "$output" "$origin$path"
}
gcloud run services describe iyi-docs-builder-b --project=iyi-lang --region=us-central1 --format=json >"$tmp/service"
revision=$(jq -er '.status.latestReadyRevisionName | select(type == "string" and test("^[a-zA-Z0-9-]+$"))' "$tmp/service")
jq -e --arg rev "$revision" '.status.latestCreatedRevisionName == $rev and
  (.status.traffic | length == 1 and .[0].revisionName == $rev and .[0].percent == 100)' "$tmp/service" >/dev/null
fetch GET /health "$tmp/health"
jq -e --arg rev "$revision" '.ok == true and .confined == true and .unsafe == false and .revision == $rev and
  (.pipeline | type == "string" and test("^[0-9a-f]{64}$")) and
  .compiler.version == "0.22.0" and .compiler.sha256 == "a6e5710e276b2b63b93591e1a6c6012d6df2a091898fc34ff3fdb99bb13d2038"' "$tmp/health" >/dev/null
pipeline=$(jq -er '.pipeline' "$tmp/health")
fetch POST /probe "$tmp/probes"
python3 scripts/check-docs-builder-probes.py "$tmp/probes"
fetch GET /health "$tmp/after"
jq -e --arg rev "$revision" --arg pipeline "$pipeline" '.ok == true and .confined == true and .unsafe == false and .revision == $rev and .pipeline == $pipeline' "$tmp/after" >/dev/null
jq -n --arg revision "$revision" --arg pipeline "$pipeline" '{revision: $revision, pipeline: $pipeline}' >"$tmp/attestation"
object="gs://iyi-iyi-lang-docs-objects/attest/$revision.json"
if ! gcloud storage cp --if-generation-match=0 "$tmp/attestation" "$object" >/dev/null; then
  # A previously attested revision may be reused, but the existing identity must match.
  gcloud storage cat "$object" >"$tmp/existing"
  jq -e --arg rev "$revision" --arg pipeline "$pipeline" '.revision == $rev and .pipeline == $pipeline' "$tmp/existing" >/dev/null
fi
printf 'Builder attestation: %s\n' "$object"
