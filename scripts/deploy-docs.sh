#!/usr/bin/env bash
set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_REPOSITORY:-}" != iyilang/infra || \
      "${GITHUB_EVENT_NAME:-}" != push || "${GITHUB_REF:-}" != refs/heads/main || \
      "${IYI_PROJECT_ID:-}" != iyi-lang || "${IYI_DOCS_PUBLIC:-false}" != true || \
      "${TF_VAR_docs_accounts_ready:-false}" != true ]]; then
  echo 'Docs Hosting deployment requires the public gate and the main deploy identity.' >&2
  exit 1
fi
if ! jq -e 'type == "object" and all(.[]; type == "string") and
  (."iyi-docs" | strings | test("[^[:space:]]"))' <<<"${TF_VAR_service_images:-}" >/dev/null; then
  echo 'Docs Hosting deployment requires the resolved Docs image.' >&2
  exit 1
fi
if ! jq -e '
  def unscoped_noindex:
    ascii_downcase | split(",") |
    reduce .[] as $part ({found:false, scoped:false};
      ($part | gsub("^[[:space:]]+|[[:space:]]+$"; "")) as $directive |
      .scoped = (.scoped or
        (($directive | test("^[a-z0-9_-]+[[:space:]]*:")) and
         ($directive | test("^(max-snippet|max-image-preview|max-video-preview|unavailable_after)[[:space:]]*:") | not))) |
      .found = (.found or ((.scoped | not) and $directive == "noindex"))) |
    .found;
  .hosting as $hosting |
  $hosting.site == "iyi-docs" and $hosting.public == "empty" and
  ($hosting.redirects // []) == [] and
  $hosting.rewrites == [{"source":"**","run":{"serviceId":"iyi-docs","region":"us-central1"}}] and
  all(["/", "**"][]; . as $source |
    any($hosting.headers[]?; .source == $source and
      any(.headers[]?; (.key | ascii_downcase) == "x-robots-tag" and (.value | strings | unscoped_noindex))))
' hosting/docs.firebase.json >/dev/null; then
  echo 'Docs Hosting must rewrite to Docs and carry an unscoped noindex directive.' >&2
  exit 1
fi

gcloud run services describe iyi-docs --project=iyi-lang --region=us-central1 --format='value(status.url)' >/dev/null
"${IYI_FIREBASE_CLI:-./node_modules/.bin/firebase}" deploy --only hosting --project iyi-lang --config hosting/docs.firebase.json --non-interactive
