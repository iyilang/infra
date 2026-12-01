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
firebase=(npx --yes firebase-tools@15.36.0)
cleanup() {
  local site
  for site in try guides; do
    "${firebase[@]}" hosting:channel:delete "$channel" --project=iyi-lang \
      --config "hosting/$site.firebase.json" --force --non-interactive >/dev/null 2>&1 || true
  done
  rm -rf "$tmp"
}
trap cleanup EXIT

for site in try guides; do
  "${firebase[@]}" hosting:channel:deploy "$channel" --expires 1d --no-authorized-domains \
    --project=iyi-lang --config "hosting/$site.firebase.json" --non-interactive --json >"$tmp/$site.json"
  url=$(jq -er --arg site "iyi-$site" 'select(.status == "success") | .result[$site] | select(.site == $site) | .url' "$tmp/$site.json")
  [[ "$url" =~ ^https://iyi-$site--[a-z0-9-]+\.web\.app$ ]] || { echo "Invalid $site preview URL." >&2; exit 1; }
  status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$url/health")
  [[ "$status" == 401 || "$status" == 403 ]] || {
    echo "$site preview did not refuse an anonymous request (HTTP $status)." >&2; exit 1;
  }
  if [[ "$site" == try ]]; then IYI_TRY_PROOF_URL=$url; else IYI_GUIDES_PROOF_URL=$url; fi
done
export IYI_TRY_PROOF_URL IYI_GUIDES_PROOF_URL IYI_TRY_PROOF_MODE=true
bash scripts/smoke.sh
