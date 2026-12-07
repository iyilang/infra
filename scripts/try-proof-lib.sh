#!/usr/bin/env bash
# Helpers for the read-only rollout proofs. Source this file from bash.

# Cloud Run service and tag URLs must be origin-only and name the intended
# service. Never send a credential or proof request to a caller-supplied host.
try_valid_run_url() {
  local url=$1 service=$2 kind=$3 host first label
  local -a labels
  [[ "$url" =~ ^https://([a-z0-9-]+(\.[a-z0-9-]+)*)\.run\.app$ ]] || return 1
  host=${BASH_REMATCH[1]}
  [[ ${#host} -le 240 ]] || return 1
  IFS=. read -r -a labels <<<"$host"
  for label in "${labels[@]}"; do
    [[ ${#label} -le 63 && "$label" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || return 1
  done
  first=${labels[0]}
  case "$kind" in
    service)
      [[ "$first" =~ ^${service}-[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || return 1
      [[ "$first" != *---* ]] || return 1
      # The Try front shares its prefix with these two distinct services.
      if [[ "$service" == iyi-try && ( "$first" == iyi-try-runner-* || "$first" == iyi-try-proof-* ) ]]; then
        return 1
      fi
      ;;
    tag)
      [[ "$first" =~ ^t[0-9a-f]{24}---${service}-[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || return 1
      if [[ "$service" == iyi-try && ( "$first" == *---iyi-try-runner-* || "$first" == *---iyi-try-proof-* ) ]]; then
        return 1
      fi
      ;;
    *) return 1 ;;
  esac
}

try_proof_init() {
  local deadline=${IYI_TRY_PROOF_DEADLINE:-} interval=${IYI_TRY_PROOF_INTERVAL:-2}
  if ! [[ "$interval" =~ ^(0|[1-9][0-9]?)$ ]] || (( interval > 30 )); then
    echo 'Invalid proof retry interval.' >&2
    return 1
  fi
  if [[ -z "$deadline" ]]; then
    deadline=$(( $(date +%s) + 180 ))
  fi
  [[ "$deadline" =~ ^[1-9][0-9]{0,10}$ ]] || { echo 'Invalid proof deadline.' >&2; return 1; }
  TRY_PROOF_DEADLINE=$deadline
  TRY_PROOF_INTERVAL=$interval
}

try_fixture_commit() {
  local key=$1
  jq -er --arg key "$key" '.[$key].commit | strings | select(test("^[0-9a-f]{40}$"))' deploy/images.json
}

# try_request AUTH METHOD URL EXPECTED BODY [curl arguments...]
# AUTH is public or compat; credentials enter curl exclusively via stdin.
# Only GET may be retried. Disable curl's user configuration so it cannot add
# headers or retries, and do not display URLs, responses, or tokens in errors.
try_request() {
  local auth=$1 method=$2 url=$3 expected=$4 body=$5
  shift 5
  local attempt=1 remaining max_time connect_time status rc arg expecting_value=0
  [[ "$auth" == public || "$auth" == compat ]] || return 1
  [[ "$method" == GET || "$method" == POST ]] || return 1
  [[ "$expected" =~ ^[1-5][0-9][0-9]$ ]] || return 1
  # These are the only request-specific options used by the proof callers.
  # An allowlist prevents curl options from enabling redirects, retries, or insecure TLS.
  for arg in "$@"; do
    if (( expecting_value )); then expecting_value=0; continue; fi
    case "$arg" in
      -H|--data-binary) expecting_value=1 ;;
      *) echo 'Disallowed proof request option.' >&2; return 1 ;;
    esac
  done
  (( expecting_value == 0 )) || { echo 'Missing proof request option value.' >&2; return 1; }
  while :; do
    remaining=$((TRY_PROOF_DEADLINE - $(date +%s)))
    (( remaining > 0 )) || { echo 'Proof deadline expired.' >&2; return 1; }
    max_time=20
    (( remaining < max_time )) && max_time=$remaining
    connect_time=5
    (( remaining < connect_time )) && connect_time=$remaining
    rc=0
    if [[ "$auth" == compat ]]; then
      status=$(printf 'header = "Authorization: Bearer %s"\n' "$IYI_TRY_COMPAT_TOKEN" |
        command curl --disable --silent --connect-timeout "$connect_time" --max-time "$max_time" --config - \
          --output "$body" --write-out '%{http_code}' --request "$method" "$@" "$url") || rc=$?
    else
      status=$(command curl --disable --silent --connect-timeout "$connect_time" --max-time "$max_time" \
        --output "$body" --write-out '%{http_code}' --request "$method" "$@" "$url") || rc=$?
    fi
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    if (( rc == 0 )) && [[ "$status" == "$expected" ]]; then return 0; fi
    if [[ "$method" == GET && $attempt -lt 3 && ( $rc -ne 0 || "$status" == 404 || "$status" == 5[0-9][0-9] ) ]]; then
      remaining=$((TRY_PROOF_DEADLINE - $(date +%s)))
      if (( remaining > TRY_PROOF_INTERVAL )); then
        (( TRY_PROOF_INTERVAL == 0 )) || sleep "$TRY_PROOF_INTERVAL"
        attempt=$((attempt + 1))
        continue
      fi
    fi
    echo "Proof request failed (HTTP $status)." >&2
    return 1
  done
}
