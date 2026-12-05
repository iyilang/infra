#!/usr/bin/env bash
set -euo pipefail

# The committed gate, not an environment default, decides the emergency path.
gate_open=false
if jq -e 'type == "object" and keys == ["public"] and .public == true' deploy/try-guides.json >/dev/null 2>&1; then
  gate_open=true
fi

failed=0
if [[ "$gate_open" == false ]]; then
  if ! bash scripts/try-quarantine.sh; then
    echo 'Emergency Try quarantine failed.' >&2
    failed=1
  fi
fi

tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/iyi-try-recover.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
verdict="$tmp/verdict.json"
recover_failed=0
# Recovery is idempotent; a second pass can finish interrupted bookkeeping.
for attempt in 1 2; do
  echo "Try recovery attempt $attempt."
  rm -f "$verdict"
  if python3 scripts/try-rollout.py recover --verdict "$verdict"; then
    recover_failed=0
  else
    recover_failed=1
  fi
done

if [[ "$gate_open" == true ]]; then
  if ! jq -e 'type == "object" and (.quarantine | type == "boolean") and
    (.reason | type == "string") and (.unverifiable | type == "array") and
    all(.unverifiable[]; type == "string")' "$verdict" >/dev/null 2>&1; then
    echo 'Try release state unknown: recovery produced no valid verdict.' >&2
    exit 1
  fi
  if jq -e '.quarantine == true' "$verdict" >/dev/null; then
    if ! bash scripts/try-quarantine.sh; then
      echo 'Try quarantine failed after recovery.' >&2
      failed=1
    fi
  fi
fi

if (( recover_failed )); then
  echo 'Try release recovery did not finish.' >&2
  failed=1
fi
exit "$failed"
