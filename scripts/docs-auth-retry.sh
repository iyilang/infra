#!/usr/bin/env bash
# The caller supplies origin, token, status, and fetch_status(path, output, max_seconds).
# shellcheck disable=SC2154
docs_retry_first_403() {
  local service=$1 path=$2 output=$3 request_timeout=$4 limit=${IYI_DOCS_AUTH_RETRY_TIMEOUT:-600}
  if [[ ! "$limit" =~ ^(0|[1-9][0-9]{0,2})$ ]] || (( limit > 600 )); then
    echo 'Invalid Cloud Run IAM retry bound.' >&2
    return 1
  fi
  [[ "$status" == 403 ]] || return 0
  IYI_DOCS_AUTH_TOKEN="$token" IYI_DOCS_AUTH_ORIGIN="$origin" IYI_DOCS_AUTH_SERVICE="$service" \
    python3 scripts/docs_auth.py || return 1
  local deadline=$((SECONDS + limit)) remaining
  while [[ "$status" == 403 ]]; do
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || { echo 'Cloud Run invocation remained 403 through the IAM propagation window.' >&2; return 1; }
    echo "Cloud Run initial $path returned 403; retrying within the bounded IAM propagation window." >&2
    sleep "$((remaining < 10 ? remaining : 10))"
    remaining=$((deadline - SECONDS))
    (( remaining > 0 )) || { echo 'Cloud Run invocation remained 403 through the IAM propagation window.' >&2; return 1; }
    fetch_status "$path" "$output" "$((remaining < request_timeout ? remaining : request_timeout))" || return 1
  done
}
