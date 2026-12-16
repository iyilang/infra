#!/usr/bin/env bash
set -euo pipefail
origin=${IYI_DOCS_WORKER_URL:?missing worker URL}
token=${IYI_DOCS_WORKER_TOKEN:?missing worker ID token}
[[ "$origin" =~ ^https://[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)*\.run\.app$ ]] || { echo 'Invalid worker audience.' >&2; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch() {
  printf 'header = "Authorization: Bearer %s"\n' "$token" |
    curl -q --fail --silent --show-error --connect-timeout 5 --max-time 30 --config - --output "$2" "$origin$1"
}
fetch /health "$tmp/health"
jq -e '.ok == true' "$tmp/health" >/dev/null
timeout=${IYI_DOCS_SMOKE_TIMEOUT:-1200}
[[ "$timeout" =~ ^[0-9]+$ ]] && (( timeout >= 1 && timeout <= 1200 )) || { echo 'Invalid worker smoke timeout.' >&2; exit 1; }
end=$((SECONDS + timeout))
while (( SECONDS < end )); do
  if fetch /status "$tmp/status" && jq -e '
      .db.ok == true and .db.roles_ok == true and
      (.last_tick | type == "string" and length > 0) and
      (.last_publication.generation | type == "string" and length > 0) and
      .fuse.ok == true and (.fuse.lag_seconds | type == "number" and . >= 0)
    ' "$tmp/status" >/dev/null; then
    jq '{db, last_tick, last_publication, fuse}' "$tmp/status"
    exit 0
  fi
  remaining=$((end - SECONDS))
  (( remaining <= 0 )) || sleep "$(( remaining < 10 ? remaining : 10 ))"
done
echo 'Docs worker did not report a valid publication and database grants.' >&2
exit 1
