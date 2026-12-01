#!/usr/bin/env bash
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_REPOSITORY:-}" != iyilang/infra || \
      "${GITHUB_EVENT_NAME:-}" != push || "${GITHUB_REF:-}" != refs/heads/main ]]; then
  echo 'Hosting deployment is restricted to a main-branch push in iyilang/infra.' >&2
  exit 1
fi
project=${IYI_PROJECT_ID:?IYI_PROJECT_ID is required}
images=${TF_VAR_service_images:?TF_VAR_service_images is required}
runner_temp=${RUNNER_TEMP:?RUNNER_TEMP is required}
if [[ "$project" != iyi-lang ]]; then
  echo 'Unexpected project; refusing Hosting deployment.' >&2
  exit 1
fi
if ! jq -e 'type == "object" and all(.[]; type == "string")' <<<"$images" >/dev/null 2>&1; then
  echo 'Service images must be an object of service names to image strings.' >&2
  exit 1
fi

firebase=(npx --yes firebase-tools@15.36.0)
sites="$runner_temp/iyi-hosting-sites.json"
if ! "${firebase[@]}" hosting:sites:list --project "$project" --config probe/firebase.json --non-interactive --json >"$sites" 2>"$runner_temp/iyi-hosting-sites-error.log"; then
  echo 'Cannot list Firebase Hosting sites. Check bootstrap and deployer access.' >&2
  exit 1
fi

check_site() {
  local site=$1 config=$2
  if ! jq -e --arg site "$site" '
    .status == "success" and (.result.sites | type == "array") and
    any(.result.sites[]; (.name | split("/") | last) == $site)
  ' "$sites" >/dev/null; then
    printf 'Hosting site %s is absent or could not be verified. Apply Terraform first.\n' "$site" >&2
    return 1
  fi
  if ! jq -e --arg site "$site" '
    .hosting as $hosting |
    ($hosting | type == "object") and $hosting.site == $site and
    ($hosting | has("target") | not) and
    all(["/", "**"][]; . as $source |
      any($hosting.headers[]?;
        .source == $source and
        any(.headers[]?; (.key | ascii_downcase) == "x-robots-tag" and
          (.value | ascii_downcase | contains("noindex")))))
  ' "$config" >/dev/null; then
    printf 'Hosting config for %s must name that site and preserve its noindex headers.\n' "$site" >&2
    return 1
  fi
}

deploy_site() {
  local site=$1 config=$2
  check_site "$site" "$config"
  "${firebase[@]}" deploy --only hosting --project "$project" --config "$config" --non-interactive
}

for entry in "iyi-probe-public iyi-probe probe/firebase.json" \
             "iyi-proxy iyi-proxy hosting/proxy.firebase.json" \
             "iyi-sum iyi-sum hosting/sum.firebase.json" \
             "iyi-packs iyi-packs hosting/packs.firebase.json" \
             "iyi-newsletter iyi-newsletter hosting/newsletter.firebase.json" \
             "iyi-try iyi-try hosting/try.firebase.json" \
             "iyi-guides iyi-guides hosting/guides.firebase.json"; do
  read -r service site config <<<"$entry"
  if [[ "$service" == iyi-try || "$service" == iyi-guides ]]; then
    [[ "${TF_VAR_try_accounts_ready:-false}" == true && "${TF_VAR_try_public_access:-false}" == true ]] || continue
  fi
  if jq -e --arg service "$service" '.[$service] | strings | test("[^[:space:]]")' <<<"$images" >/dev/null; then
    gcloud run services describe "$service" --project "$project" --region us-central1 --format='value(metadata.name)' >"$runner_temp/iyi-$service.log" 2>&1
    deploy_site "$site" "$config"
  fi
done
