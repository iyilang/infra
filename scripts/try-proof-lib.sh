#!/usr/bin/env bash
# Shared request deadlines and credential-safe proof requests.
curl() {
  local remaining max_time
  if [[ -n "${IYI_TRY_PROOF_DEADLINE:-}" ]]; then
    remaining=$((IYI_TRY_PROOF_DEADLINE - $(date +%s)))
    if (( remaining <= 0 )); then
      echo 'Proof deadline expired before request.' >&2
      return 1
    fi
    max_time=30
    if (( remaining < max_time )); then max_time=$remaining; fi
    command curl --connect-timeout 5 --max-time "$max_time" "$@" || { echo 'curl request failed.' >&2; return 1; }
  else
    command curl "$@" || { echo 'curl request failed.' >&2; return 1; }
  fi
}
proof_curl() {
  local token=$1 arg meta attempt=1 result status now remaining max_time rc retryable=true
  shift
  if [[ -z "${IYI_TRY_PROOF_DEADLINE:-}" ]]; then
    printf 'header = "Authorization: Bearer %s"\n' "$token" | curl --config - "$@"
    return
  fi
  for arg in "$@"; do
    case "$arg" in
      --data*|-d*|--json|-F*|--form*|-T*|--upload-file*|-X*|--request*) retryable=false ;;
    esac
  done
  meta=$(mktemp)
  while :; do
    : >"$meta"
    now=$(date +%s)
    remaining=$((IYI_TRY_PROOF_DEADLINE - now))
    if (( remaining <= 0 )); then
      rm -f "$meta"
      echo 'Proof deadline expired before request.' >&2
      return 1
    fi
    if [[ "$retryable" == true ]]; then max_time=15; else max_time=30; fi
    if (( remaining < max_time )); then max_time=$remaining; fi
    rc=0
    printf 'header = "Authorization: Bearer %s"\n' "$token" |
      command curl --config - "$@" --connect-timeout 5 --max-time "$max_time" \
        --write-out "%output{$meta}%{http_code} server=%header{server} cache-control=%header{cache-control} age=%header{age} x-cache=%header{x-cache} x-served-by=%header{x-served-by}" || rc=$?
    result=$(<"$meta")
    status=${result%% *}
    [[ "$status" =~ ^[0-9]{3}$ ]] || status=000
    echo "Proof request attempt $attempt: HTTP ${result:-000}" >&2
    if (( rc == 0 )); then
      rm -f "$meta"
      return 0
    fi
    if [[ "$retryable" == true && ( "$status" == 404 || "$status" == 502 || "$status" == 503 ) ]]; then
      now=$(date +%s)
      if (( now + IYI_TRY_PROOF_INTERVAL < IYI_TRY_PROOF_DEADLINE )); then
        sleep "$IYI_TRY_PROOF_INTERVAL"
        attempt=$((attempt + 1))
        continue
      fi
    fi
    rm -f "$meta"
    echo 'curl request failed.' >&2
    return 1
  done
}

# Called only after the phase's requests and assertions have all passed.
record_proof_evidence() {
  local phase=$1
  python3 - "$phase" "${RUNNER_TEMP:?missing runner temp}" <<'PY'
import json
import os
from pathlib import Path
import sys

phase, temp = sys.argv[1:]
stage = json.loads((Path(temp) / "iyi-try-stage.json").read_text())
if stage.get("mode") != "zero-downtime":
    raise SystemExit("Evidence requires the zero-downtime stage")
front, guides, runner = (stage[name] for name in ("front", "guides", "runner"))
is_compat = phase in ("compat-old", "compat-new")
if phase not in ("anonymous", "candidate-surface", "compat-old", "compat-new"):
    raise SystemExit("Unknown evidence phase")
front_candidate = bool(front["candidate"]) and phase != "compat-old"
guides_candidate = bool(guides["candidate"])
runner_candidate = bool(runner["candidate"]) and phase != "candidate-surface"
targets = {"front": "candidate" if front_candidate else "live",
           "guides": "candidate" if guides_candidate else "live",
           "runner": "candidate" if runner_candidate else "live"}
def revision(item, candidate):
    return item["revision"] if candidate else item["live_revision"]
bound = {"front": revision(front, front_candidate), "guides": revision(guides, guides_candidate),
         "runner": revision(runner, runner_candidate)}
if is_compat:
    if not runner_candidate:
        raise SystemExit("Compatibility evidence requires a runner candidate")
    bound["proof"] = stage["proof"][("old" if phase == "compat-old" else "new") + "_revision"]
    observations = dict.fromkeys(("health", "versions", "limits", "hello", "hostile"), 200)
elif phase == "anonymous":
    observations = {"try_preview": 200, "guides_preview": 200, "front_tag": 200,
                    "guides_tag": 200, "runner_canonical": 403}
    if runner_candidate:
        observations["runner_tag"] = 403
else:
    observations = {"try_preview": 200, "guides_preview": 200}
if not stage.get("tx") or any(not isinstance(value, str) or not value for value in bound.values()):
    raise SystemExit("Missing stage revision binding")
record = {"tx": stage["tx"], "phase": phase, "status": "passed", "targets": targets,
          "bound": bound, "observations": observations}
path = Path(temp) / "iyi-try-evidence.jsonl"
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as output:
        output.write(json.dumps(record, separators=(",", ":")) + "\n")
except BaseException:
    try:
        os.close(fd)
    except OSError:
        pass
    raise
PY
  python3 scripts/try-rollout.py evidence "$phase"
}
