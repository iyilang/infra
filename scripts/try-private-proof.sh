#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
case "${IYI_TRY_MODE:?missing Try release mode}" in
  closed)
    bash scripts/try-preview-smoke.sh
    python3 scripts/try-rollout.py mark proven
    ;;
  zero-downtime)
    bash scripts/try-candidate-proof.sh
    ;;
  *) echo 'Invalid Try release mode.' >&2; exit 1 ;;
esac
