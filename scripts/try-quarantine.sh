#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try quarantine requires the main apply job.' >&2; exit 1; }

# A failed listing is not evidence of absence. Still try both services and
# collect every failure so one inaccessible service cannot skip the other.
failed=0
listing_ok=true
if ! services=$(timeout 45s gcloud run services list --project=iyi-lang --region=us-central1 --format='value(metadata.name)'); then
  echo 'Cannot list Cloud Run services; attempting both closures.' >&2
  services=
  listing_ok=false
  failed=1
fi
for service in iyi-try iyi-guides; do
  service_failed=0
  if [[ "$listing_ok" == true ]] && ! grep -Fxq "$service" <<<"$services"; then
    echo "$service is absent from the service listing."
  else
    if ! timeout 60s gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet; then
      echo "Cannot enforce invoker IAM for $service." >&2
      service_failed=1
    fi
    if url=$(timeout 30s gcloud run services describe "$service" --project=iyi-lang --region=us-central1 --format='value(status.url)'); then
      if [[ "$url" == https://*.run.app ]]; then
        if ! status=$(curl --connect-timeout 5 --max-time 15 --silent --show-error -o /dev/null -w '%{http_code}' "$url/health"); then
          echo "Cannot check anonymous Cloud Run access for $service." >&2
          service_failed=1
        elif [[ "$status" != 401 && "$status" != 403 ]]; then
          echo "$service did not refuse anonymous Cloud Run access (HTTP $status)." >&2
          service_failed=1
        fi
      else
        echo "Invalid URL for $service." >&2
        service_failed=1
      fi
    else
      echo "Cannot describe $service for its Cloud Run access check." >&2
      service_failed=1
    fi
  fi
  if ! status=$(curl --connect-timeout 5 --max-time 15 --silent --show-error -o /dev/null -w '%{http_code}' "https://$service.web.app/health"); then
    echo "Cannot check anonymous Hosting access for $service." >&2
    service_failed=1
  elif [[ "$status" != 401 && "$status" != 403 && "$status" != 404 ]]; then
    echo "$service Hosting endpoint did not refuse anonymous requests (HTTP $status)." >&2
    service_failed=1
  fi
  if (( service_failed )); then
    failed=1
  else
    echo "$service is closed to anonymous callers."
  fi
done
exit "$failed"
