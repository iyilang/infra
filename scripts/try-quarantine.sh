#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try quarantine requires the main apply job.' >&2; exit 1; }

# Existing revisions must be private before Terraform can update the runner.
# A missing service is fine; a failed listing is not evidence of absence.
services=$(gcloud run services list --project=iyi-lang --region=us-central1 --format='value(metadata.name)')
for service in iyi-try iyi-guides; do
  if ! grep -Fxq "$service" <<<"$services"; then continue; fi
  gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet
  url=$(gcloud run services describe "$service" --project=iyi-lang --region=us-central1 --format='value(status.url)')
  [[ "$url" == https://*.run.app ]] || { echo "Invalid URL for $service." >&2; exit 1; }
  status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "$url/health")
  [[ "$status" == 401 || "$status" == 403 ]] || {
    echo "$service did not refuse anonymous invocation (HTTP $status)." >&2; exit 1;
  }
  status=$(curl --silent --show-error -o /dev/null -w '%{http_code}' "https://$service.web.app/health")
  [[ "$status" == 401 || "$status" == 403 || "$status" == 404 ]] || {
    echo "$service Hosting endpoint did not refuse anonymous requests (HTTP $status)." >&2; exit 1;
  }
  echo "$service is closed to anonymous callers."
done
