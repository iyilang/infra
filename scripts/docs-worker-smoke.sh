#!/usr/bin/env bash
set -euo pipefail
origin=${IYI_DOCS_WORKER_URL:?missing worker URL}
token=${IYI_DOCS_WORKER_TOKEN:?missing worker ID token}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || { echo 'Invalid worker audience.' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch_status() {
  local path=$1 output=$2 max_seconds=$3
  [[ "$token" =~ ^[A-Za-z0-9._-]+$ ]] || { echo 'Invalid worker token.' >&2; return 1; }
  status=$(printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -q --silent --show-error --connect-timeout 5 --max-time "$max_seconds" --max-filesize 65536 \
      --config - --output "$output" --write-out '%{http_code}' "$origin$path") || return 1
  [[ "$status" =~ ^[0-9]{3}$ ]] && (( $(wc -c <"$output") <= 65536 ))
}
fetch_status /health "$tmp/health" 30
# shellcheck source=scripts/docs-auth-retry.sh
source scripts/docs-auth-retry.sh
docs_retry_first_403 iyi-docs-worker-b /health "$tmp/health" 30
[[ "$status" == 200 ]] || { echo "Worker /health returned status $status." >&2; exit 1; }
jq -e '.ok == true' "$tmp/health" >/dev/null
timeout=${IYI_DOCS_SMOKE_TIMEOUT:-1200}
if [[ ! "$timeout" =~ ^[0-9]+$ ]] || (( timeout < 1 || timeout > 1200 )); then
  echo 'Invalid worker smoke timeout.' >&2
  exit 1
fi
end=$((SECONDS + timeout))
healthy=false
while (( SECONDS < end )); do
  if ! fetch_status /status "$tmp/status" 30; then
    status=unavailable
  fi
  if [[ "$status" == 403 ]]; then
    echo 'Worker /status returned 403 after its initial authenticated request.' >&2
    exit 1
  elif [[ "$status" == 200 ]] && jq -e '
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
