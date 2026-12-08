#!/usr/bin/env bash
set -uo pipefail

if [[ "${GITHUB_ACTIONS:-}" != true || "${GITHUB_REPOSITORY:-}" != iyilang/infra || \
      "${GITHUB_EVENT_NAME:-}" != push || "${GITHUB_REF:-}" != refs/heads/main || \
      "${IYI_PROJECT_ID:-}" != iyi-lang || \
      ( "${IYI_DOCS_PUBLIC:-}" != true && "${IYI_DOCS_PUBLIC:-}" != false ) ]]; then
  echo 'Docs rollback requires a valid Docs gate and the main deploy identity.' >&2
  exit 1
fi
origin=${IYI_DOCS_PROOF_URL:-}
if [[ -n "$origin" && ! "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]]; then
  echo 'Invalid Docs rollback origin.' >&2
  exit 1
fi

failed=0
if [[ -z "$origin" ]]; then
  origin=$(gcloud run services describe iyi-docs --project=iyi-lang --region=us-central1 --format='value(status.url)') || failed=1
  if [[ ! "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]]; then
    echo 'Cannot read the Docs rollback origin.' >&2
    origin=
    failed=1
  fi
fi
selected=$(jq -r '
  if type == "object" and keys == ["sites"] and (.sites | type == "array") and
     all(.sites[]; type == "string") and ((.sites | length) == (.sites | unique | length))
  then (.sites | index("iyi-docs") != null)
  else error("invalid domain selection") end
' deploy/custom-domains.json) || { echo 'Invalid Docs domain selection.' >&2; selected=true; failed=1; }
case "${TF_VAR_custom_domains_enabled:-false}" in
  true) selected=true ;;
  false) ;;
  *) echo 'Invalid custom domains flag.' >&2; selected=true; failed=1 ;;
esac

if ! gcloud run services update iyi-docs --project=iyi-lang --region=us-central1 --invoker-iam-check --quiet; then
  echo 'Could not restore Docs invoker checks.' >&2
  failed=1
fi

# Enabling invoker checks does not revoke unmanaged public IAM grants.
valid_policy() {
  jq -es 'length == 1 and (.[0] |
    type == "object" and
    ((has("bindings") | not) or (.bindings | type == "array")) and
    all(.bindings[]?; type == "object" and (.role | type == "string") and
      (.members | type == "array" and all(.[]; type == "string"))))
  ' <<<"$1" >/dev/null 2>&1
}
if ! policy=$(gcloud run services get-iam-policy iyi-docs --project=iyi-lang --region=us-central1 --format=json) ||
    ! valid_policy "$policy"; then
  echo 'Cannot read a valid Docs IAM policy.' >&2
  failed=1
else
  protected=$(jq -c '[.bindings[]? | select(.role == "roles/run.invoker") |
    (.condition // null) as $condition | .members[] |
    select(. != "allUsers" and . != "allAuthenticatedUsers") |
    {member: ., condition: $condition}] | unique' <<<"$policy")
  for member in allUsers allAuthenticatedUsers; do
    if jq -e --arg member "$member" 'any(.bindings[]?;
      .role == "roles/run.invoker" and any(.members[]; . == $member))' <<<"$policy" >/dev/null; then
      if ! gcloud run services remove-iam-policy-binding iyi-docs --project=iyi-lang --region=us-central1 \
          --role=roles/run.invoker --member="$member" --all --quiet >/dev/null; then
        echo "Could not revoke the Docs $member invoker grant." >&2
        failed=1
      fi
    fi
  done
  if ! after_policy=$(gcloud run services get-iam-policy iyi-docs --project=iyi-lang --region=us-central1 --format=json) ||
      ! valid_policy "$after_policy"; then
    echo 'Cannot reread a valid Docs IAM policy.' >&2
    failed=1
  elif ! jq -e --argjson protected "$protected" '
    [.bindings[]? | select(.role == "roles/run.invoker") |
      (.condition // null) as $condition | .members[] | {member: ., condition: $condition}] as $entries |
    [$entries[].member] as $members |
    (($members | index("allUsers")) == null) and
    (($members | index("allAuthenticatedUsers")) == null) and
    all($protected[]; . as $entry | ($entries | index($entry)) != null)
  ' <<<"$after_policy" >/dev/null; then
    echo 'Docs IAM still has a broad invoker or lost an existing invoker.' >&2
    failed=1
  fi
fi
if ! jq -e '.hosting.site == "iyi-docs" and .hosting.public == "empty" and
  (.hosting.rewrites // []) == [] and (.hosting.redirects // []) == []' hosting/docs-private.firebase.json >/dev/null; then
  echo 'Refusing an unsafe private Docs Hosting config.' >&2
  failed=1
elif ! "${IYI_FIREBASE_CLI:-./node_modules/.bin/firebase}" deploy --only hosting --project iyi-lang --config hosting/docs-private.firebase.json --non-interactive; then
  echo 'Could not withdraw the Docs Hosting rewrite.' >&2
  failed=1
fi

tmp=$(mktemp -d) || exit 1
trap 'rm -rf "$tmp"' EXIT
bases=(https://iyi-docs.web.app https://iyi-docs.firebaseapp.com)
if [[ -n "$origin" ]]; then bases+=("$origin"); fi
if [[ "$selected" == true ]]; then
  if bash scripts/docs-domain-ready.sh; then
    bases+=(https://docs.iyi.dev)
  else
    status=$?
    if [[ "$status" != 3 ]]; then
      echo 'Cannot determine Docs custom domain exposure during rollback.' >&2
      failed=1
    fi
  fi
fi
for base in "${bases[@]}"; do
  for path in /health /std /browse /packages /std/json; do
    status=$(curl -q --silent --show-error --connect-timeout 5 --max-time 30 \
      --header 'Cache-Control: no-cache' --header 'Pragma: no-cache' \
      --dump-header "$tmp/headers" --output "$tmp/body" --write-out '%{http_code}' \
      "$base$path?docs-rollback=${GITHUB_RUN_ID:-$$}-${RANDOM}") || {
      echo "Could not verify Docs denial at $base$path." >&2
      failed=1
      continue
    }
    if [[ "$base" == "$origin" ]]; then
      [[ "$status" == 403 ]] || { echo "Docs origin returned HTTP $status at $path." >&2; failed=1; }
    else
      [[ "$status" == 403 || "$status" == 404 ]] || { echo "Docs Hosting returned HTTP $status at $base$path." >&2; failed=1; }
    fi
    if ! awk '
      /^HTTP\/[0-9.]+[[:space:]]/ { count = 0; bad = 0; next }
      tolower($1) == "age:" { count++; value = $2; gsub(/\r/, "", value); if (value !~ /^0+$/) bad = 1 }
      tolower($1) ~ /^x-(cache|proxy-cache):$/ && tolower($0) ~ /hit/ { bad = 1 }
      END { if (count > 1 || bad) exit 1 }
    ' "$tmp/headers"; then
      echo "Docs denial may be cached at $base$path." >&2
      failed=1
    fi
  done
done
if (( failed )); then
  echo 'Docs rollback could not be fully verified.' >&2
  exit 1
fi
echo 'Docs origin is private, its Hosting rewrite is withdrawn, and anonymous requests were denied.'
