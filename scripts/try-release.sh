#!/usr/bin/env bash
set -euo pipefail

[[ "${TF_VAR_try_accounts_ready:-false}" == true ]] || exit 0
[[ "${GITHUB_ACTIONS:-}" == true && "${GITHUB_REPOSITORY:-}" == iyilang/infra &&
   "${GITHUB_EVENT_NAME:-}" == push && "${GITHUB_REF:-}" == refs/heads/main &&
   "${IYI_PROJECT_ID:-}" == iyi-lang && "${IYI_TRY_PROOF_PASSED:-}" == true ]] || {
  echo 'Try public release requires a successful proof in the main apply job.' >&2; exit 1;
}
: "${RUNNER_TEMP:?missing runner temp}"
: "${GITHUB_OUTPUT:?missing GitHub step output file}"
export TF_VAR_try_public_access=true
if ! terraform -chdir=terraform plan -input=false -no-color -out="$RUNNER_TEMP/try-public.tfplan" >"$RUNNER_TEMP/try-public-plan.log" 2>&1; then
  echo 'Try public admission plan failed.' >&2
  python3 scripts/print-sanitized-log.py "$RUNNER_TEMP/try-public-plan.log" || echo 'Diagnostic withheld.'
  exit 1
fi
if ! terraform -chdir=terraform show -json "$RUNNER_TEMP/try-public.tfplan" >"$RUNNER_TEMP/try-public-plan.json" 2>"$RUNNER_TEMP/try-public-show.log"; then
  echo 'Cannot read the Try public admission plan.' >&2
  python3 scripts/print-sanitized-log.py "$RUNNER_TEMP/try-public-show.log" || echo 'Diagnostic withheld.'
  exit 1
fi
python3 scripts/check-plan.py "$RUNNER_TEMP/try-public-plan.json"
python3 scripts/check-try-public-plan.py "$RUNNER_TEMP/try-public-plan.json"
if ! terraform -chdir=terraform apply -input=false -no-color "$RUNNER_TEMP/try-public.tfplan" >"$RUNNER_TEMP/try-public-apply.log" 2>&1; then
  echo 'Try public admission apply failed.' >&2
  python3 scripts/print-sanitized-log.py "$RUNNER_TEMP/try-public-apply.log" || echo 'Diagnostic withheld.'
  exit 1
fi
printf 'public=true\n' >>"$GITHUB_OUTPUT"
