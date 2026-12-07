#!/usr/bin/env bash
set -euo pipefail

project=${IYI_PROJECT_ID:?set IYI_PROJECT_ID}
if [[ "$project" != iyi-lang ]]; then
  echo 'Unexpected project; refusing to update Hosting configuration' >&2
  exit 2
fi

# Only the owned sites are addressed. A token is passed through stdin,
# not a command-line argument or file. The API mask changes no other setting.
sites=(iyi-proxy iyi-sum iyi-probe iyi-packs iyi-newsletter)
if [[ "${TF_VAR_try_accounts_ready:-false}" == true ]]; then
  sites+=(iyi-try iyi-guides)
fi
if [[ "${IYI_DOCS_PUBLIC:-false}" == true && "${TF_VAR_docs_accounts_ready:-false}" == true ]]; then
  sites+=(iyi-docs)
fi
for site in "${sites[@]}"; do
  printf 'header = "Authorization: Bearer %s"\n' "$(gcloud auth print-access-token)" |
    curl --fail --silent --show-error --config - --request PATCH \
      --header "X-Goog-User-Project: $project" --header 'Content-Type: application/json' \
      --data '{"maxVersions":"10"}' \
      "https://firebasehosting.googleapis.com/v1beta1/sites/${site}/config?updateMask=maxVersions" \
      --output /dev/null
  printf 'Set Hosting version retention for %s to 10\n' "$site"
done
