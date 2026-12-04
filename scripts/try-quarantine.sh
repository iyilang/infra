#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try quarantine requires the main apply job.' >&2; exit 1; }

# Closing comes first. The invoker check alone leaves an allUsers or
# allAuthenticatedUsers binding in force, so both are removed before any refusal
# check runs. IAM changes can take a short time to reach anonymous requests, so
# each refusal check retries until this budget ends.
wait_budget=${IYI_TRY_QUARANTINE_WAIT:-180}

# refused URL CODE...: retries until the anonymous response is one of CODE.
refused() {
  local url=$1 deadline status code
  shift
  deadline=$(( $(date +%s) + wait_budget ))
  while :; do
    status=$(curl --connect-timeout 5 --max-time 15 --silent --show-error -o /dev/null -w '%{http_code}' "$url") || status=000
    for code in "$@"; do
      if [[ "$status" == "$code" ]]; then
        return 0
      fi
    done
    if (( $(date +%s) + 5 >= deadline )); then
      break
    fi
    sleep 5
  done
  printf '%s answered HTTP %s to anonymous requests.\n' "$url" "$status" >&2
  return 1
}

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
    if ! policy=$(timeout 45s gcloud run services get-iam-policy "$service" --project=iyi-lang --region=us-central1 --format=json); then
      echo "Cannot read IAM policy for $service." >&2
      service_failed=1
    else
      for member in allUsers allAuthenticatedUsers; do
        if jq -e --arg member "$member" 'any(.bindings[]?; (.members // []) | index($member) != null)' <<<"$policy" >/dev/null; then
          if ! timeout 60s gcloud run services remove-iam-policy-binding "$service" --project=iyi-lang --region=us-central1 \
              --member="$member" --role=roles/run.invoker --quiet >/dev/null; then
            echo "Cannot remove $member invoker access from $service." >&2
            service_failed=1
          fi
        fi
      done
    fi
    if ! timeout 60s gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet; then
      echo "Cannot enforce invoker IAM for $service." >&2
      service_failed=1
    fi
    if url=$(timeout 30s gcloud run services describe "$service" --project=iyi-lang --region=us-central1 --format='value(status.url)'); then
      if [[ "$url" == https://*.run.app ]]; then
        if ! refused "$url/health" 401 403; then
          echo "$service did not refuse anonymous Cloud Run access." >&2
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
  if ! refused "https://$service.web.app/health" 401 403 404; then
    echo "$service Hosting endpoint did not refuse anonymous requests." >&2
    service_failed=1
  fi
  if (( service_failed )); then
    failed=1
  else
    echo "$service is closed to anonymous callers."
  fi
done
exit "$failed"
