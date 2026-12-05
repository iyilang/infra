#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=scripts/try-proof-lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/try-proof-lib.sh"

[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang ]] || { echo 'Candidate proof requires the main apply job.' >&2; exit 1; }
: "${IYI_TRY_PROOF_TOKEN:?missing Try proof identity}"
: "${IYI_GUIDES_PROOF_TOKEN:?missing Guides proof identity}"
stage="${RUNNER_TEMP:?missing runner temp}/iyi-try-stage.json"
tmp=$(mktemp -d)
cleanup() {
  local result=$?
  trap - EXIT
  if ! python3 scripts/try-rollout.py preview-cleanup; then
    echo 'Candidate preview cleanup failed.' >&2
    result=1
  fi
  rm -rf "$tmp"
  exit "$result"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
python3 scripts/try-rollout.py preview

jq -e '
  .mode == "zero-downtime" and (.tx | type == "string" and length > 0) and
  all(.front, .guides, .runner; (.candidate | type == "boolean") and
    (.canonical | type == "string") and (.revision | type == "string") and
    (.live_revision | type == "string") and
    (if .candidate then (.tag_url | type == "string") else true end))
' "$stage" >/dev/null
try_preview=$(jq -er '.preview.try | strings' "$stage")
guides_preview=$(jq -er '.preview.guides | strings' "$stage")
front=$(jq -er '.front | if .candidate then .tag_url else .canonical end' "$stage")
guides=$(jq -er '.guides | if .candidate then .tag_url else .canonical end' "$stage")
runner=$(jq -er '.runner.canonical | strings' "$stage")
runner_candidate=$(jq -er '.runner.candidate | tostring' "$stage")
runner_tag=$(jq -r '.runner.tag_url // empty' "$stage")
[[ "$try_preview" =~ ^https://iyi-try--[a-z0-9-]+\.web\.app$ &&
   "$guides_preview" =~ ^https://iyi-guides--[a-z0-9-]+\.web\.app$ &&
   "$front" =~ ^https://[a-z0-9.-]+\.run\.app$ &&
   "$guides" =~ ^https://[a-z0-9.-]+\.run\.app$ &&
   "$runner" =~ ^https://[a-z0-9.-]+\.run\.app$ ]] || { echo 'Invalid candidate proof endpoint.' >&2; exit 1; }
if [[ "$(jq -r '.front.candidate' "$stage")" == true ]]; then
  [[ "$front" =~ ^https://t[0-9a-f]{24}---iyi-try-[a-z0-9.-]+\.run\.app$ ]] || {
    echo 'Invalid candidate front tag.' >&2; exit 1;
  }
fi
if [[ "$(jq -r '.guides.candidate' "$stage")" == true ]]; then
  [[ "$guides" =~ ^https://t[0-9a-f]{24}---iyi-guides-[a-z0-9.-]+\.run\.app$ ]] || {
    echo 'Invalid candidate Guides tag.' >&2; exit 1;
  }
fi
if [[ "$runner_candidate" == true ]]; then
  if [[ "$runner_tag" == "$runner" ]]; then
    jq -e '.runner.revision == .runner.live_revision' "$stage" >/dev/null || {
      echo 'A serving runner must match its staged revision.' >&2; exit 1;
    }
  else
    [[ "$runner_tag" =~ ^https://t[0-9a-f]{24}---iyi-try-runner-[a-z0-9.-]+\.run\.app$ ]] || {
      echo 'Invalid candidate runner tag.' >&2; exit 1;
    }
  fi
fi
pin=$(jq -er '.fixtures_commit | select(test("^[0-9a-f]{40}$"))' "$stage")
[[ "$pin" == "$(jq -er '."try-runner".commit' deploy/images.json)" ]] || {
  echo 'Candidate fixture pin differs from the release.' >&2; exit 1;
}

# All endpoints are public except the runner; each preview response must also
# be fresh rather than an edge-cached success.
anonymous() {
  local name=$1 method=$2 url=$3 expected=$4 fresh=${5:-false}
  local remaining max_time status rc age cache
  while :; do
    remaining=$((IYI_TRY_PROOF_DEADLINE - $(date +%s)))
    (( remaining > 0 )) || { echo 'Candidate proof deadline expired.' >&2; return 1; }
    max_time=15
    (( remaining < max_time )) && max_time=$remaining
    : >"$tmp/headers"
    rc=0
    status=$(command curl --silent --show-error --connect-timeout 5 --max-time "$max_time" \
      --request "$method" -H 'Cache-Control: no-cache' --dump-header "$tmp/headers" \
      --output /dev/null --write-out '%{http_code}' "$url?candidate-proof=$(date +%s)") || rc=$?
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    if (( rc == 0 )) && [[ "$status" == "$expected" ]]; then
      if [[ "$fresh" == true ]]; then
        age=$(awk 'tolower($1)=="age:" {gsub("\r", "", $2); print $2}' "$tmp/headers")
        cache=$(awk 'tolower($1)=="x-cache:" {sub(/^[^:]*:/, ""); print tolower($0)}' "$tmp/headers")
        [[ -z "$age" || "$age" =~ ^0+$ ]] && [[ "$cache" != *hit* ]] || {
          echo "Candidate $name returned a cached response." >&2; return 1;
        }
      fi
      echo "Candidate $name anonymous: HTTP $status."
      return 0
    fi
    if (( rc != 0 )) || [[ "$status" == 404 || "$status" == 5[0-9][0-9] ]]; then
      (( $(date +%s) + 5 < IYI_TRY_PROOF_DEADLINE )) || break
      sleep 5
    else
      break
    fi
  done
  echo "Candidate $name anonymous check failed (HTTP $status)." >&2
  return 1
}
export IYI_TRY_PROOF_INTERVAL=5
export IYI_TRY_PROOF_DEADLINE=$(( $(date +%s) + 300 ))
anonymous try-preview GET "$try_preview/health" 200 true
anonymous guides-preview GET "$guides_preview/health" 200 true
anonymous front GET "$front/health" 200
anonymous guides GET "$guides/health" 200
anonymous runner-canonical POST "$runner/execute" 403
if [[ "$runner_candidate" == true ]]; then
  anonymous runner-candidate POST "$runner_tag/execute" 403
fi
record_proof_evidence anonymous

hostile=preview
if [[ "$runner_candidate" == true ]]; then
  : "${IYI_TRY_COMPAT_TOKEN:?missing compatibility proof identity}"
  if [[ "$(jq -r '.proof.old_url // empty' "$stage")" != '' ]]; then
    export IYI_TRY_PROOF_DEADLINE=$(( $(date +%s) + 300 ))
    bash scripts/try-compat-proof.sh old
  fi
  export IYI_TRY_PROOF_DEADLINE=$(( $(date +%s) + 300 ))
  bash scripts/try-compat-proof.sh new
  hostile=compat
fi

export IYI_TRY_PROOF_DEADLINE=$(( $(date +%s) + 300 ))
export IYI_TRY_PROOF_URL=$try_preview IYI_GUIDES_PROOF_URL=$guides_preview IYI_TRY_PROOF_MODE=true
export IYI_TRY_DIRECT_URL=$front IYI_TRY_HOSTILE=$hostile IYI_TRY_MODE=zero-downtime
export IYI_TRY_RUNNER_REFUSE_URLS=$runner
if [[ "$runner_candidate" == true ]]; then
  IYI_TRY_RUNNER_REFUSE_URLS="$runner $runner_tag"
fi
bash scripts/smoke.sh
# Record actual successful HTTP statuses in addition to the full surface smoke.
anonymous try-preview GET "$try_preview/health" 200 true
anonymous guides-preview GET "$guides_preview/health" 200 true
record_proof_evidence candidate-surface
python3 scripts/try-rollout.py observe-live
python3 scripts/try-rollout.py mark proven
