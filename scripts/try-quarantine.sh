#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Try quarantine requires the main apply job.' >&2; exit 1; }

wait_budget=${IYI_TRY_QUARANTINE_WAIT:-180}
failed=0
if [[ ! "$wait_budget" =~ ^[0-9]+$ ]]; then
  echo 'Invalid quarantine wait budget.' >&2
  wait_budget=0
  failed=1
fi
headers_file=$(mktemp "${TMPDIR:-/tmp}/iyi-quarantine-headers.XXXXXX")
trap 'rm -f "$headers_file"' EXIT

valid_policy() {
  jq -e '
    type == "object" and
    ((has("bindings") | not) or (.bindings | type == "array")) and
    all(.bindings[]?;
      type == "object" and
      (.role | type == "string" and test("^[A-Za-z0-9_./-]+$")) and
      (.members | type == "array" and all(.[]; type == "string")))
  ' <<<"$1" >/dev/null 2>&1
}

# A failed listing is not evidence of absence. Close both services before
# waiting on propagation, even if a read or mutation of either service fails.
listing_ok=true
if ! services=$(timeout 45s gcloud run services list --project=iyi-lang --region=us-central1 --format='value(metadata.name)'); then
  echo 'Cannot list Cloud Run services; attempting both closures.' >&2
  services=
  listing_ok=false
  failed=1
fi
for service in iyi-try iyi-guides; do
  if [[ "$listing_ok" == true ]] && ! grep -Fxq "$service" <<<"$services"; then
    echo "$service is absent from the service listing."
    continue
  fi
  if ! policy=$(timeout 45s gcloud run services get-iam-policy "$service" --project=iyi-lang --region=us-central1 --format=json) ||
      ! valid_policy "$policy"; then
    echo "Cannot read a valid IAM policy for $service." >&2
    failed=1
  else
    pairs=$(jq -r '
      [.bindings[]? | .role as $role | .members[] |
        select(. == "allUsers" or . == "allAuthenticatedUsers") | [$role, .] | @tsv] |
      unique | .[]
    ' <<<"$policy")
    while IFS=$'\t' read -r role member; do
      [[ -n "$role" && -n "$member" ]] || continue
      if ! timeout 60s gcloud run services remove-iam-policy-binding "$service" --project=iyi-lang --region=us-central1 \
          --member="$member" --role="$role" --all --quiet >/dev/null; then
        # Another writer may have removed it. The fresh policy below decides.
        echo "Removal of $member from $role on $service failed; checking the policy again." >&2
      fi
    done <<<"$pairs"
  fi
  if ! timeout 60s gcloud run services update "$service" --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet; then
    echo "Cannot enforce invoker IAM for $service." >&2
    failed=1
  fi
  if ! policy=$(timeout 45s gcloud run services get-iam-policy "$service" --project=iyi-lang --region=us-central1 --format=json) ||
      ! valid_policy "$policy"; then
    echo "Cannot reread a valid IAM policy for $service." >&2
    failed=1
  elif ! jq -e 'any(.bindings[]?; .members | any(. == "allUsers" or . == "allAuthenticatedUsers")) | not' \
      <<<"$policy" >/dev/null; then
    echo "$service still has a public IAM member." >&2
    failed=1
  fi
done

# A missing site is distinct from a failed listing. No Hosting release is
# created or changed by quarantine.
sites_ok=true
if ! sites=$(timeout 120s "${IYI_FIREBASE_CLI:-./node_modules/.bin/firebase}" hosting:sites:list \
    --project iyi-lang --config probe/firebase.json --non-interactive --json) ||
    ! jq -e '
      .status == "success" and (.result.sites | type == "array") and
      all(.result.sites[]; type == "object" and (.name | type == "string" and length > 0))
    ' <<<"$sites" >/dev/null 2>&1; then
  echo 'Cannot list Firebase Hosting sites.' >&2
  sites_ok=false
  failed=1
fi
site_exists() {
  jq -e --arg site "$1" 'any(.result.sites[]; (.name | split("/") | last) == $site)' <<<"$sites" >/dev/null
}

# The token stays on curl's stdin, not argv. Read errors are not absence.
hosting_get() {
  local url=$1 access_token
  shift
  access_token=$(timeout 30s gcloud auth print-access-token) || return 1
  [[ -n "$access_token" && "$access_token" != *$'\n'* && "$access_token" != *'"'* ]] || return 1
  printf 'header = "Authorization: Bearer %s"\n' "$access_token" |
    curl --config - --fail --silent --show-error --connect-timeout 5 --max-time 30 \
      --header 'X-Goog-User-Project: iyi-lang' --get "$@" "$url"
}

hosting_state() {
  local site=$1 channel
  channel=$(hosting_get "https://firebasehosting.googleapis.com/v1beta1/projects/iyi-lang/sites/$site/channels/live") || return 1
  if ! jq -e --arg site "$site" '
    type == "object" and
    (.name == ("sites/" + $site + "/channels/live") or
      .name == ("projects/iyi-lang/sites/" + $site + "/channels/live")) and
    (.release == null or
      (.release | type == "object" and (.name | type == "string" and length > 0) and
        ((.type // "TYPE_UNSPECIFIED") | . == "TYPE_UNSPECIFIED" or . == "DEPLOY" or . == "ROLLBACK" or . == "SITE_DISABLE") and
        (if .type == "SITE_DISABLE" then true else (.version.name | type == "string" and length > 0) end)))
  ' <<<"$channel" >/dev/null 2>&1; then
    return 1
  fi
  if jq -e '(.release == null) or (.release.type == "SITE_DISABLE")' <<<"$channel" >/dev/null; then
    echo absent
  else
    echo live
  fi
}

# List every associated custom domain, including later pages.
associated_domains() {
  local site=$1 page page_token='' next_token pages=0 domain ownership
  while :; do
    pages=$((pages + 1))
    if (( pages > 100 )); then
      echo "Too many custom-domain pages for $site." >&2
      return 1
    fi
    page=$(hosting_get "https://firebasehosting.googleapis.com/v1beta1/projects/iyi-lang/sites/$site/customDomains" \
      --data-urlencode 'pageSize=100' --data-urlencode "pageToken=$page_token") || return 1
    if ! jq -se --arg site "$site" '
      length == 1 and (.[0] |
        type == "object" and
        ((has("nextPageToken") | not) or (.nextPageToken | type == "string")) and
        ((has("customDomains") | not) or
          (.customDomains | type == "array" and all(.[];
            type == "object" and
            ((has("ownershipState") | not) or (.ownershipState | type == "string")) and
            (.name | type == "string" and
              (split("/") | length == 6 and .[0] == "projects" and .[2] == "sites" and
                .[3] == $site and .[4] == "customDomains" and
                (.[5] | test("^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$")))))))
      )
    ' <<<"$page" >/dev/null 2>&1; then
      echo "Invalid custom-domain response for $site." >&2
      return 1
    fi
    while IFS=$'\t' read -r domain ownership; do
      case "$ownership" in
        OWNERSHIP_MISSING|OWNERSHIP_PENDING)
          echo "Skipping custom domain $domain for $site ($ownership)." >&2
          ;;
        *) printf '%s\n' "$domain" ;;
      esac
    done < <(jq -r '.customDomains[]? | [(.name | split("/") | last), (.ownershipState // "")] | @tsv' <<<"$page")
    next_token=$(jq -r '.nextPageToken // ""' <<<"$page")
    [[ -n "$next_token" ]] || break
    [[ "$next_token" != "$page_token" ]] || return 1
    page_token=$next_token
  done
}

# Check the origin, rather than a cached response. Every attempt gets a new
# query and explicitly requests a fresh response. Previously cached public
# pages may remain available; quarantine does not publish a Hosting release.
deadline=$(( $(date +%s) + wait_budget ))
probe_serial=0
refused() {
  local url=$1 status cache_status nonce
  while :; do
    probe_serial=$((probe_serial + 1))
    nonce="$(date +%s)-$$-$RANDOM-$probe_serial"
    : >"$headers_file"
    status=$(curl --connect-timeout 5 --max-time 15 --silent --show-error \
      --header 'Cache-Control: no-cache' --get --data-urlencode "_iyi_quarantine_$nonce=1" \
      --dump-header "$headers_file" --output /dev/null --write-out '%{http_code}' "$url") || status=000
    cache_status=miss
    if ! awk '
      {
        line = $0
        sub(/\r$/, "", line)
        separator = index(line, ":")
        if (!separator) next
        name = tolower(substr(line, 1, separator - 1))
        value = tolower(substr(line, separator + 1))
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
        if (name == "age") {
          if (value !~ /^[0-9]+$/) bad = 1
          else { sub(/^0+/, "", value); if (value != "") bad = 1 }
        } else if (name == "via" || name ~ /^x-cache/) {
          if (value ~ /(^|[^[:alnum:]])hit([^[:alnum:]]|$)/) bad = 1
          if (name == "x-cache-hits") {
            count = split(value, hits, ",")
            for (i = 1; i <= count; i++) {
              gsub(/^[[:space:]]+|[[:space:]]+$/, "", hits[i])
              if (hits[i] !~ /^[0-9]+$/) bad = 1
              else { sub(/^0+/, "", hits[i]); if (hits[i] != "") bad = 1 }
            }
          }
        }
      }
      END { exit bad }
    ' "$headers_file"; then
      cache_status=hit
    fi
    if [[ ( "$status" == 401 || "$status" == 403 ) && "$cache_status" != hit ]]; then
      return 0
    fi
    (( $(date +%s) + 5 < deadline )) || break
    sleep 5
  done
  printf '%s did not prove origin refusal (HTTP %s, cache %s).\n' "$url" "$status" "$cache_status" >&2
  return 1
}

for service in iyi-try iyi-guides; do
  if [[ "$service" == iyi-try ]]; then
    dynamic_path=/api/v1/limits
  else
    dynamic_path=/installing
  fi
  if [[ "$listing_ok" != true ]] || grep -Fxq "$service" <<<"$services"; then
    if url=$(timeout 30s gcloud run services describe "$service" --project=iyi-lang --region=us-central1 --format='value(status.url)'); then
      if [[ "$url" != https://*.run.app ]]; then
        echo "Invalid Cloud Run URL for $service." >&2
        failed=1
      else
        for path in /health "$dynamic_path"; do
          if ! refused "$url$path"; then failed=1; fi
        done
      fi
    else
      echo "Cannot describe $service for its Cloud Run access check." >&2
      failed=1
    fi
  fi
  if [[ "$sites_ok" == true ]] && ! site_exists "$service"; then
    echo "$service is absent from the Hosting site listing."
    continue
  fi
  if ! state=$(hosting_state "$service"); then
    echo "Cannot read the live Hosting release for $service." >&2
    state=unknown
    failed=1
  fi
  if [[ "$state" == absent ]]; then
    echo "$service has no live Hosting release."
    continue
  fi
  if ! domains=$(associated_domains "$service"); then
    echo "Cannot list custom Hosting domains for $service." >&2
    failed=1
  fi
  for domain in "$service.web.app" "$service.firebaseapp.com" $domains; do
    for path in /health "$dynamic_path"; do
      if ! refused "https://$domain$path"; then failed=1; fi
    done
  done
done
exit "$failed"
