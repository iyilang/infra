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
case "${IYI_DOCS_PUBLIC:-false}" in
  false) ;;
  true)
    [[ "${TF_VAR_docs_accounts_ready:-false}" == true ]] || {
      echo 'Public Docs requires ready accounts.' >&2
      exit 1
    }
    jq -e '.["iyi-docs"] | strings | test("[^[:space:]]")' <<<"$images" >/dev/null || {
      echo 'Public Docs requires a configured service image.' >&2
      exit 1
    }
    ;;
  *) echo 'IYI_DOCS_PUBLIC must be true or false.' >&2; exit 1 ;;
esac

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
             "iyi-newsletter iyi-newsletter hosting/newsletter.firebase.json"; do
  read -r service site config <<<"$entry"
  if jq -e --arg service "$service" '.[$service] | strings | test("[^[:space:]]")' <<<"$images" >/dev/null; then
    gcloud run services describe "$service" --project "$project" --region us-central1 --format='value(metadata.name)' >"$runner_temp/iyi-$service.log" 2>&1
    deploy_site "$site" "$config"
  fi
done

# Publish Docs only after the checked plan has opened its Cloud Run service.
if [[ "${IYI_DOCS_PUBLIC:-false}" == true ]]; then
  if ! jq -e '.hosting.rewrites == [{"source":"**","run":{"serviceId":"iyi-docs","region":"us-central1"}}] and
    (.hosting.redirects // []) == []' hosting/docs.firebase.json >/dev/null; then
    echo 'Docs Hosting must rewrite all routes to the Docs service.' >&2
    exit 1
  fi
  gcloud run services describe iyi-docs --project "$project" --region us-central1 --format='value(metadata.name)' >/dev/null
  deploy_site iyi-docs hosting/docs.firebase.json
fi

# Live Try and Guides configurations ship only with the committed public gate.
# Their private previews were proven earlier in this run. Anonymous access opens
# later, in scripts/try-public.sh, after the smoke checks.
case "${IYI_TRY_PUBLIC:-false}" in
  true)
    if ! jq -e '(.["iyi-try"] | strings | test("[^[:space:]]")) and (.["iyi-guides"] | strings | test("[^[:space:]]"))' <<<"$images" >/dev/null; then
      echo 'Public Try and Guides require both service images.' >&2
      exit 1
    fi
    bases=$(bash scripts/public-bases.sh) || exit 1
    read -r public_mode guides_base _ <<<"$bases"
    case "$public_mode" in
      default) try_config=hosting/try-public.firebase.json ;;
      custom) try_config=hosting/try-public-permanent.firebase.json ;;
      *) echo 'Invalid public origin mode.' >&2; exit 1 ;;
    esac
    if ! jq -e --arg destination "$guides_base/" \
      '.hosting.redirects == [{"source": "/", "destination": $destination, "type": 302}]' "$try_config" >/dev/null; then
      echo 'Try redirect must point to the configured Guides origin.' >&2
      exit 1
    fi
    for service in iyi-guides iyi-try; do
      gcloud run services describe "$service" --project "$project" --region us-central1 --format='value(metadata.name)' >/dev/null
    done
    deploy_site iyi-guides hosting/guides.firebase.json
    deploy_site iyi-try "$try_config"
    ;;
  false) ;;
  *)
    echo 'IYI_TRY_PUBLIC must be true or false.' >&2
    exit 1
    ;;
esac
