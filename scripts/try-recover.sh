#!/usr/bin/env bash
set -euo pipefail

job=()
admit_closed=false
if [[ $# == 1 && $1 == --job ]]; then
  job=(--job)
elif [[ $# == 1 && $1 == --admit-closed ]]; then
  admit_closed=true
elif [[ $# != 0 ]]; then
  echo 'usage: try-recover.sh [--job|--admit-closed]' >&2
  exit 2
fi

# Modes the workflow writes: empty when no classification ran, closed, zero-downtime, and
# disabled, which classify writes while Try accounts are not ready. Anything else refuses.
mode=${IYI_TRY_MODE:-}
case "$mode" in
  ""|closed|zero-downtime|disabled) ;;
  *) echo 'Unknown Try release mode; refusing recovery.' >&2; exit 1 ;;
esac

# Closed context is IYI_TRY_MODE=closed, or a release or public flag that is false,
# missing, malformed, wrong-typed or duplicated. It is decided from local files only.
# It never calls GCS or the driver, and it quarantines whatever the flags say.
closed_context=true
if [[ "${IYI_TRY_MODE:-}" != closed ]] && gates=$(python3 -c '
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
    print(" ".join("true" if value else "false" for value in (flag["zero_downtime"], gate["public"])))
except Exception:
    sys.exit(1)
'); then
  read -r zero_downtime gate <<<"$gates"
  if [[ "$zero_downtime" == true && "$gate" == true ]]; then
    closed_context=false
  fi
fi

# Standalone closed recovery admits main before authentication and rechecks it
# before quarantine. Owned zero-downtime rollback is allowed even when stale.
# In-job containment holds the apply group and does not need a tip check.
main_current() {
  if ! bash scripts/main-tip.sh --require "${GITHUB_SHA:-}"; then
    echo 'Refusing quarantine for a stale or unknown main revision.' >&2
    return 1
  fi
}

if [[ "$admit_closed" == true ]]; then
  if [[ "$closed_context" == true ]]; then
    main_current || exit 1
  fi
  exit 0
fi

quarantine() {
  if ! bash scripts/try-quarantine.sh; then
    echo 'Try quarantine failed after recovery.' >&2
    return 1
  fi
}

contain() {
  if [[ ${#job[@]} -gt 0 ]]; then
    main_current || return 1
  fi
  quarantine
}

if [[ "$closed_context" == true ]]; then
  if ! contain; then
    echo 'Try release recovery did not finish.' >&2
    exit 1
  fi
  exit 0
fi

# With both flags enabled and no mode, classification never wrote one. In-job, nothing this run
# started can exist: reconciliation owns any earlier interrupted transaction, so this is a
# GCS-free no-op. Standalone recovery cannot see the mode its apply job lost, so it asks the
# driver: an owned record rolls back, a missing record is a no-op, and an unreadable or
# foreign record fails closed without writes.
if [[ -z "$mode" && ${#job[@]} -eq 0 ]]; then
  printf '%s\n' '{"quarantine":false,"reason":"no transaction started by this run","unverifiable":[]}'
  exit 0
fi

# Driver context: the own record rolls back without a main-tip check. A quarantine verdict
# then goes through contain, which checks main only under --job.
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
  exit 1
fi
if [[ "$(jq -r '.quarantine' "$verdict")" == true ]] && ! contain; then
  failed=1
fi
if (( failed )); then
  echo 'Try release recovery did not finish.' >&2
fi
exit "$failed"
