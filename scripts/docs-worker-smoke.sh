#!/usr/bin/env bash
set -euo pipefail
origin=${IYI_DOCS_WORKER_URL:?missing worker URL}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || { echo 'Invalid worker audience.' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch() {
  local token
  token=$(gcloud auth print-identity-token --include-email --audiences="$origin") || return 1
  [[ -n "$token" && "$token" != *$'\n'* ]] || { echo 'Invalid worker token.' >&2; return 1; }
  printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -q --fail --silent --show-error --connect-timeout 5 --max-time 30 --config - --output "$2" "$origin$1"
}
fetch /health "$tmp/health"
jq -e '.ok == true' "$tmp/health" >/dev/null
timeout=${IYI_DOCS_SMOKE_TIMEOUT:-1200}
if [[ ! "$timeout" =~ ^[0-9]+$ ]] || (( timeout < 1 || timeout > 1200 )); then
  echo 'Invalid worker smoke timeout.' >&2
  exit 1
fi
end=$((SECONDS + timeout))
healthy=false
while (( SECONDS < end )); do
  if fetch /status "$tmp/status" && jq -e '
      .db.ok == true and .db.roles_ok == true and .fuse.ok == true
    ' "$tmp/status" >/dev/null; then
    healthy=true
    if jq -e '(.last_tick | type == "string" and length > 0) and
        (.last_publication.generation | type == "string" and length > 0) and
        (.fuse.lag_seconds | type == "number" and . >= 0)' "$tmp/status" >/dev/null; then
      jq '{db, last_tick, last_publication, fuse}' "$tmp/status"
      exit 0
    fi
  else
    healthy=false
  fi
  remaining=$((end - SECONDS))
  (( remaining <= 0 )) || sleep "$(( remaining < 10 ? remaining : 10 ))"
done
if [[ "$healthy" == true ]]; then
  echo 'Docs worker is healthy; publication is still pending.' >&2
  exit 0
fi
echo 'Docs worker did not report healthy database grants and FUSE.' >&2
exit 1
