#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
bash scripts/try-preview-smoke.sh
IYI_TRY_PROOF_PASSED=true bash scripts/try-release.sh
