#!/usr/bin/env bash
set -euo pipefail

job=()
if [[ $# == 1 && $1 == --job ]]; then
  job=(--job)
elif [[ $# != 0 ]]; then
  echo 'usage: try-recover.sh [--job]' >&2
  exit 2
fi

# Reject a malformed release flag before recovery or quarantine can write.
if ! gate=$(python3 -c '
import json, sys

def unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out

try:
    with open("deploy/try-release.json", encoding="utf-8") as f:
        flag = json.load(f, object_pairs_hook=unique)
    with open("deploy/try-guides.json", encoding="utf-8") as f:
        gate = json.load(f, object_pairs_hook=unique)
    if (not isinstance(flag, dict) or set(flag) != {"zero_downtime"}
        or type(flag["zero_downtime"]) is not bool
        or not isinstance(gate, dict) or set(gate) != {"public"}
        or type(gate["public"]) is not bool):
        raise ValueError("invalid gate")
    print("true" if gate["public"] else "false")
except (OSError, ValueError):
    sys.exit(1)
'); then
  echo 'Invalid Try release or public gate.' >&2
  exit 1
fi

tmp=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/iyi-try-recover.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
verdict="$tmp/verdict.json"
failed=0
if ! IYI_TRY_PUBLIC="$gate" python3 scripts/try-rollout.py recover --verdict "$verdict" "${job[@]}"; then
  failed=1
fi

if ! jq -e 'type == "object" and (.quarantine | type == "boolean") and
    (.reason | type == "string") and (.unverifiable | type == "array") and
    all(.unverifiable[]; type == "string")' "$verdict" >/dev/null 2>&1; then
  echo 'Try release state unknown: recovery produced no valid verdict.' >&2
  if [[ "$gate" == true ]]; then
    exit 1
  fi
  quarantine=true
else
  quarantine=$(jq -r '.quarantine' "$verdict")
fi

if [[ "$quarantine" == true || "$gate" == false ]]; then
  if ! bash scripts/main-tip.sh --require "${GITHUB_SHA:-}"; then
    echo 'Refusing quarantine for a stale or unknown main revision.' >&2
    failed=1
  elif ! bash scripts/try-quarantine.sh; then
    echo 'Try quarantine failed after recovery.' >&2
    failed=1
  fi
fi
if (( failed )); then
  echo 'Try release recovery did not finish.' >&2
fi
exit "$failed"
