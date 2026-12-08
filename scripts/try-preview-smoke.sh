#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try preview requires the main apply job.' >&2; exit 1; }
[[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]] || exit 1
: "${IYI_TRY_PROOF_TOKEN:?missing Try proof identity}"
: "${IYI_GUIDES_PROOF_TOKEN:?missing Guides proof identity}"
jq -e 'all(["iyi-try", "iyi-try-runner", "iyi-guides"][]; . as $key | $ARGS.named.images[$key] | type == "string" and length > 0)' \
  --argjson images "${TF_VAR_service_images:?missing service images}" -n >/dev/null

channel="proof-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
tmp=$(mktemp -d)
firebase=("${IYI_FIREBASE_CLI:-./node_modules/.bin/firebase}")
# The shared deadline covers HTTP proof requests, including ancillary curl calls.
# Channel deploys, gcloud reads, and best-effort cleanup run outside it.
proof_headers='server=%header{server} cache-control=%header{cache-control} age=%header{age} x-cache=%header{x-cache} x-served-by=%header{x-served-by}'
IYI_TRY_PROOF_INTERVAL=5
IYI_TRY_PROOF_DEADLINE=
cleanup() {
  local target site name token status
  token=$(gcloud auth print-access-token 2>/dev/null) || token=
  # The earlier cleanup targeted the default site, leaving this exact channel.
  for target in "iyi-try/$channel" "iyi-guides/$channel" "iyi-try/proof-46963280770-1"; do
    site=${target%/*}
    name=${target#*/}
    status=000
    if [[ -n "$token" ]]; then
      status=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
        curl --silent --show-error --connect-timeout 5 --max-time 20 --config - --request DELETE \
          --header 'X-Goog-User-Project: iyi-lang' --output /dev/null --write-out '%{http_code}' \
          "https://firebasehosting.googleapis.com/v1beta1/sites/$site/channels/$name") || status=000
    fi
    case "$status" in
      2[0-9][0-9]) echo "Deleted Hosting preview channel $name on $site." ;;
      404) ;;
      *) echo "::warning::Hosting preview channel $name on $site was not deleted (HTTP $status); it expires automatically." >&2 ;;
    esac
  done
  rm -rf "$tmp" || echo "::warning::Could not remove preview scratch directory." >&2
  return 0
}
trap cleanup EXIT

refuse_anonymous() {
  local site=$1 url=$2 attempt=1 result status=000 now remaining rc age cache
  while :; do
    now=$(date +%s)
    remaining=$((IYI_TRY_PROOF_DEADLINE - now))
    (( remaining > 0 )) || break
    (( remaining > 10 )) && remaining=10
    rc=0
    result=$(curl --silent --show-error --connect-timeout 5 --max-time "$remaining" --output /dev/null \
      -H 'Cache-Control: no-cache' --write-out "%{http_code} $proof_headers" \
      "$url/health?proof-attempt=$attempt") || rc=$?
    status=${result%% *}
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    echo "$site preview anonymous attempt $attempt: HTTP ${result:-000}"
    (( rc == 0 )) || break
    case "$status" in
      401|403)
        age=${result#* age=}
        age=${age%% x-cache=*}
        cache=${result#* x-cache=}
        cache=${cache%% x-served-by=*}
        if [[ "$age" =~ ^[[:space:]]*0*[[:space:]]*$ ]] && [[ ! "$cache" =~ [Hh][Ii][Tt] ]]; then
          return 0
        fi
        ;;
      404|5[0-9][0-9]) ;;
      *) break ;;
    esac
    now=$(date +%s)
    (( now + IYI_TRY_PROOF_INTERVAL < IYI_TRY_PROOF_DEADLINE )) || break
    sleep "$IYI_TRY_PROOF_INTERVAL"
    attempt=$((attempt + 1))
  done
  echo "$site preview did not provide an uncached anonymous refusal (HTTP $status)." >&2
  return 1
}

for site in try guides; do
  "${firebase[@]}" hosting:channel:deploy "$channel" --expires 1d --no-authorized-domains \
    --project=iyi-lang --config "hosting/$site.firebase.json" --non-interactive --json >"$tmp/$site.json"
  url=$(jq -er --arg site "iyi-$site" 'select(.status == "success") | .result[$site] | select(.site == $site) | .url' "$tmp/$site.json")
  [[ "$url" =~ ^https://iyi-$site--[a-z0-9-]+\.web\.app$ ]] || { echo "Invalid $site preview URL." >&2; exit 1; }
  if [[ -z "$IYI_TRY_PROOF_DEADLINE" ]]; then
    IYI_TRY_PROOF_DEADLINE=$(( $(date +%s) + 120 ))
  fi
  refuse_anonymous "$site" "$url"
  if [[ "$site" == try ]]; then IYI_TRY_PROOF_URL=$url; else IYI_GUIDES_PROOF_URL=$url; fi
done
export IYI_TRY_PROOF_URL IYI_GUIDES_PROOF_URL IYI_TRY_PROOF_MODE=true IYI_TRY_PROOF_DEADLINE IYI_TRY_PROOF_INTERVAL
bash scripts/smoke.sh
