#!/usr/bin/env bash
# The billing account is accepted only in memory; never trace its expansion.
set +x
set -euo pipefail

# One human-run trust bootstrap. Terraform plans and applies run only in CI.
PROJECT=iyi-lang
PROJECT_NUMBER=477913052471
REGION=us-central1
REPOSITORY=iyilang/infra
POOL=iyi-github
PROVIDER=github
STATE_BUCKET=iyi-lang-tfstate
PROXY_BUCKET=iyi-iyi-lang-proxy-objects
SUM_BUCKET=iyi-iyi-lang-sum-staging-objects
DOCS_BUCKET=iyi-iyi-lang-docs-objects
SECRET=iyi-sum-staging-signing-key
NEWSLETTER_SECRET=iyi-newsletter-resend-api-key
NEWSLETTER_DATABASE_SECRET=iyi-newsletter-database-url
PACKS_WRITER_SECRET=iyi-packs-writer-database-url
PACKS_READER_SECRET=iyi-packs-reader-database-url
PACKS_TOKEN_SECRET=iyi-packs-github-token
DOCS_WORKER_SECRET=iyi-docs-worker-database-url
DOCS_WEB_SECRET=iyi-docs-database-url
NEWSLETTER_INSTANCE=iyi-newsletter
REGISTRY=iyi
BUDGET_NAME='iyi-lang monthly alert'
OWNER_LABELS='stack=iyi,managed_by=iyi_infra'
OWNER_MARKER='managed-by: iyilang/infra bootstrap'
DEPLOYER="iyi-deployer@${PROJECT}.iam.gserviceaccount.com"
DEPLOYER_MEMBER="serviceAccount:${DEPLOYER}"
PRINCIPAL_ROOT="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/attribute.repo_event/${REPOSITORY}"
PUSH_MEMBER="${PRINCIPAL_ROOT}:push"
PR_MEMBER="${PRINCIPAL_ROOT}:pull_request"
PROVIDER_NAME="projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL}/providers/${PROVIDER}"
CONDITION="assertion.repository == 'iyilang/infra' && assertion.repository_id == '1461001280' && assertion.repository_owner_id == '327116875' && (assertion.event_name == 'pull_request' || (assertion.event_name == 'push' && assertion.ref == 'refs/heads/main')) && assertion.workflow_ref.startsWith('iyilang/infra/.github/workflows/terraform.yml@')"
MAPPING="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.repo_event=assertion.repository + ':' + assertion.event_name"
APPLY_ROLE=iyiTerraformApply
PLAN_ROLE=iyiTerraformPlanRead
BUCKET_READ_ROLE=iyiTerraformBucketRead
REGISTRY_READ_ROLE=iyiTerraformRegistryRead
SECRET_READ_ROLE=iyiTerraformSecretRead
RUN_POLICY_ROLE=iyiRunSetIamPolicy
SQL_INSTANCE_ROLE=iyiNewsletterSqlInstance
RECOVERY_ROLE=iyiTryRunnerRecoveryDelete
RECOVERY_ROLE_NAME="projects/${PROJECT}/roles/${RECOVERY_ROLE}"
RECOVERY_SERVICE=iyi-try-runner
RECOVERY_ACTION=
BILLING_SET=0
APPLY_PERMISSIONS='resourcemanager.projects.get,iam.serviceAccounts.get,serviceusage.services.use,serviceusage.services.get,serviceusage.services.list,serviceusage.services.enable,serviceusage.operations.get,run.services.create,run.services.get,run.services.list,run.services.update,run.services.getIamPolicy,run.jobs.create,run.jobs.get,run.jobs.list,run.jobs.update,run.jobs.run,run.executions.get,run.executions.list,run.operations.get,logging.exclusions.create,logging.exclusions.get,logging.exclusions.list,logging.exclusions.update,cloudsql.instances.create,cloudsql.instances.get,cloudsql.databases.create,cloudsql.databases.get,cloudsql.databases.list,cloudsql.databases.update,cloudsql.users.create,cloudsql.users.get,cloudsql.users.list,cloudscheduler.jobs.create,cloudscheduler.jobs.get,cloudscheduler.jobs.list,cloudscheduler.jobs.update,cloudscheduler.jobs.pause,cloudscheduler.jobs.enable,monitoring.alertPolicies.create,monitoring.alertPolicies.get,monitoring.alertPolicies.list,monitoring.alertPolicies.update,monitoring.uptimeCheckConfigs.create,monitoring.uptimeCheckConfigs.get,monitoring.uptimeCheckConfigs.list,monitoring.uptimeCheckConfigs.update,monitoring.notificationChannels.create,monitoring.notificationChannels.get,monitoring.notificationChannels.list,monitoring.notificationChannels.update'
PLAN_PERMISSIONS='resourcemanager.projects.get,iam.serviceAccounts.get,serviceusage.services.use,serviceusage.services.get,serviceusage.services.list,serviceusage.operations.get,run.services.get,run.services.list,run.services.getIamPolicy,run.jobs.get,run.jobs.list,run.operations.get,logging.exclusions.get,logging.exclusions.list'
RUNTIME_ACCOUNTS=(iyi-proxy iyi-sum-reader iyi-sum-sequencer iyi-ingest iyi-probe iyi-packs iyi-packs-catalog iyi-newsletter iyi-try iyi-try-runner iyi-guides iyi-docs iyi-docs-worker iyi-docs-builder)
APIS=(iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com storage.googleapis.com billingbudgets.googleapis.com cloudbilling.googleapis.com sqladmin.googleapis.com cloudscheduler.googleapis.com)
MODE=check
MODE_SET=0
ACTIVATE_REGISTRY_CLEANUP=0
BILLING_ACCOUNT="${IYI_BILLING_ACCOUNT:-}"
STATUS=0
PRESENT=0
CREATED=0
DESCRIPTION=
CAPTURED=
CAPTURE_ERROR=
usage() {
  printf '%s\n' 'Usage: bootstrap.sh [--check | --dry-run | --apply] [--billing-account ACCOUNT] [--activate-registry-cleanup] [--grant-runner-recovery-delete | --revoke-runner-recovery-delete]' \
    'Default --check is read-only; --dry-run is offline; --apply requires an approved human and gcloud CLI login.' \
    'For ordinary --check and --apply, supply the billing account through IYI_BILLING_ACCOUNT or --billing-account.' \
    'Recovery flags operate only on the failed runner service and do not require a billing account.' \
    '--activate-registry-cleanup is valid only with --apply, after reviewing images older than 30 days that deployments and rollbacks still need.'
}

while (($#)); do
  case "$1" in
    --check|--dry-run|--apply)
      if ((MODE_SET)); then usage >&2; exit 2; fi
      MODE=${1#--}
      MODE_SET=1
      ;;
    --billing-account)
      if (($# < 2)); then usage >&2; exit 2; fi
      BILLING_ACCOUNT=$2
      BILLING_SET=1
      shift
      ;;
    --billing-account=*) BILLING_ACCOUNT=${1#--billing-account=}; BILLING_SET=1 ;;
    --activate-registry-cleanup) ACTIVATE_REGISTRY_CLEANUP=1 ;;
    --grant-runner-recovery-delete|--revoke-runner-recovery-delete)
      [[ -z "$RECOVERY_ACTION" ]] || { usage >&2; exit 2; }
      RECOVERY_ACTION=${1#--}
      ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done
if [[ -n "$RECOVERY_ACTION" ]] && ((BILLING_SET || ACTIVATE_REGISTRY_CLEANUP)); then usage >&2; exit 2; fi
if ((ACTIVATE_REGISTRY_CLEANUP)) && [[ "$MODE" != apply ]]; then usage >&2; exit 2; fi
if [[ "$MODE" != dry-run && -z "$RECOVERY_ACTION" ]]; then
  BILLING_ACCOUNT=${BILLING_ACCOUNT#billingAccounts/}
  if [[ ! "$BILLING_ACCOUNT" =~ ^[[:alnum:]]{6}-[[:alnum:]]{6}-[[:alnum:]]{6}$ ]]; then
    echo 'Supply a valid billing account via IYI_BILLING_ACCOUNT or --billing-account; its value will not be printed.' >&2
    exit 2
  fi
fi

print_command() {
  printf '  +'
  printf ' %q' "$@"
  printf '\n'
}

# Mark reads separately from possible mutations in the offline preview.
print_read_command() {
  printf '  ?'
  printf ' %q' "$@"
  printf '\n'
}

mutate() {
  if [[ "$MODE" == dry-run ]]; then print_command "$@" --quiet; else "$@" --quiet; fi
}

drift() {
  printf 'DRIFT: %s\n' "$*" >&2
  if [[ "$MODE" == apply ]]; then exit 1; fi
  STATUS=1
}

# Keep diagnostics out of JSON while preserving the error needed to classify
# a missing resource. Never treat an unreadable response as absence.
capture_output() {
  local error_file rc
  CAPTURED=
  CAPTURE_ERROR=
  error_file=$(mktemp "${TMPDIR:-/tmp}/iyi-bootstrap-stderr.XXXXXXXX") || return 1
  if CAPTURED=$("$@" 2>"$error_file"); then
    if [[ -s "$error_file" ]]; then cat "$error_file" >&2; fi
    rm -f -- "$error_file"
    return 0
  else
    rc=$?
    CAPTURE_ERROR=$(cat "$error_file")
    if [[ -n "$CAPTURED" ]]; then CAPTURE_ERROR="${CAPTURE_ERROR}"$'\n'"${CAPTURED}"; fi
    rm -f -- "$error_file"
    return "$rc"
  fi
}

require_json() {
  local label=$1 expected=$2 data=$3
  if ! jq -e -s --arg expected "$expected" \
    'length == 1 and (.[0] | type == $expected)' <<<"$data" >/dev/null 2>&1; then
    printf '%s: UNREADABLE (expected a single JSON %s)\n' "$label" "$expected" >&2
    return 1
  fi
}

# The temporary delete role is bound only on the failed Cloud Run service.
# Cloud Run does not support resource.name conditions for DeleteService.
runner_recovery() {
  local project_policy service service_policy role_json role_state=absent policy_state=empty rc
  local sql_expression="resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'"
  local -a service_describe=(gcloud run services describe "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --format=json)
  local -a service_policy_read=(gcloud run services get-iam-policy "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --format=json)
  local -a role_read=(gcloud iam roles describe "$RECOVERY_ROLE" --project="$PROJECT" --format=json)
  if [[ "$MODE" == dry-run ]]; then
    print_read_command gcloud projects get-iam-policy "$PROJECT" --format=json
    print_read_command "${service_describe[@]}"
    print_read_command "${service_policy_read[@]}"
    print_read_command "${role_read[@]}"
    if [[ "$RECOVERY_ACTION" == grant-runner-recovery-delete ]]; then
      echo 'If the role is absent:'
      mutate gcloud iam roles create "$RECOVERY_ROLE" --project="$PROJECT" --title="$RECOVERY_ROLE" --stage=GA --permissions=run.services.delete --description="$OWNER_MARKER"
      echo 'If the exact service binding is absent:'
      mutate gcloud run services add-iam-policy-binding "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --member="$DEPLOYER_MEMBER" --role="$RECOVERY_ROLE_NAME" --condition=None
    else
      echo 'If the exact service binding is present:'
      mutate gcloud run services remove-iam-policy-binding "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --member="$DEPLOYER_MEMBER" --role="$RECOVERY_ROLE_NAME" --condition=None
    fi
    return
  fi
  if ! capture_output gcloud projects get-iam-policy "$PROJECT" --format=json --quiet; then
    echo 'UNREADABLE project IAM policy; refusing recovery grant action.' >&2; exit 1
  fi
  project_policy=$CAPTURED
  require_iam_policy 'project IAM policy' "$project_policy" || exit 1
  if ! jq -e --arg role "$RECOVERY_ROLE_NAME" --arg deployer "$DEPLOYER_MEMBER" --arg expression "$sql_expression" \
    'all(.bindings[]?; . as $b |
      ($b.role != $role) and
      (if ($b.members | index($deployer)) == null then true else
        (([$b.members[]] == [$deployer]) and
         ((($b.role == "projects/iyi-lang/roles/iyiTerraformApply" or
            $b.role == "projects/iyi-lang/roles/iyiRunSetIamPolicy" or
            $b.role == "roles/firebasehosting.admin") and $b.condition == null) or
          ($b.role == "projects/iyi-lang/roles/iyiNewsletterSqlInstance" and $b.condition.expression == $expression)))
       end))' <<<"$project_policy" >/dev/null; then
    drift 'project IAM has a recovery role binding or unexpected deployer grant; refusing recovery action'
    return 1
  fi
  if ! capture_output "${service_describe[@]}"; then
    if [[ "$RECOVERY_ACTION" == revoke-runner-recovery-delete ]] &&
       [[ "$CAPTURE_ERROR" == *'Cannot find service [iyi-try-runner]'* ]]; then
      echo 'Runner recovery delete grant: REVOKED'
      return
    fi
    echo "UNREADABLE runner service: $CAPTURE_ERROR" >&2; exit 1
  fi
  service=$CAPTURED
  require_json 'runner service' object "$service" || exit 1
  if [[ "$RECOVERY_ACTION" == grant-runner-recovery-delete ]] && ! jq -e \
    '.metadata.name == "iyi-try-runner" and (.status.url == null or .status.url == "") and
     (.status.latestReadyRevisionName == null or .status.latestReadyRevisionName == "") and
     (.status.traffic == null or .status.traffic == []) and
     ([.status.conditions[]? | select(.type == "Ready" and .status == "False")] | length == 1) and
     ([.status.conditions[]? | select(.type == "Ready")] | length == 1)' <<<"$service" >/dev/null; then
    drift 'runner is ready, routed, or has incomplete status; refusing recovery grant'
    return 1
  fi
  if ! capture_output "${service_policy_read[@]}"; then
    echo 'UNREADABLE runner IAM policy; refusing recovery action.' >&2; exit 1
  fi
  service_policy=$CAPTURED
  require_iam_policy 'runner IAM policy' "$service_policy" || exit 1
  if jq -e --arg role "$RECOVERY_ROLE_NAME" --arg member "$DEPLOYER_MEMBER" \
    '(.auditConfigs // []) == [] and (.bindings // []) == []' <<<"$service_policy" >/dev/null; then
    policy_state=empty
  elif jq -e --arg role "$RECOVERY_ROLE_NAME" --arg member "$DEPLOYER_MEMBER" \
    '(.auditConfigs // []) == [] and (.bindings | length == 1) and
     (.bindings[0] | .role == $role and .members == [$member] and .condition == null)' <<<"$service_policy" >/dev/null; then
    policy_state=exact
  elif [[ "$RECOVERY_ACTION" == grant-runner-recovery-delete ]]; then
    drift 'runner IAM is not empty or the exact unconditional recovery grant'
    return 1
  elif [[ "$RECOVERY_ACTION" == revoke-runner-recovery-delete ]] && jq -e --arg role "$RECOVERY_ROLE_NAME" \
    'all(.bindings[]?; .role != $role)' <<<"$service_policy" >/dev/null; then
    policy_state=empty
  elif [[ "$RECOVERY_ACTION" == revoke-runner-recovery-delete ]] && jq -e \
    --arg role "$RECOVERY_ROLE_NAME" --arg member "$DEPLOYER_MEMBER" \
    '[.bindings[]? | select(.role == $role)] |
     length == 1 and (.[0] | .members == [$member] and .condition == null)' <<<"$service_policy" >/dev/null; then
    policy_state=exact
  else
    policy_state=other
  fi
  if describe "custom role ${RECOVERY_ROLE}" "${role_read[@]}"; then
    role_json=$DESCRIPTION
    if ! jq -e --arg marker "$OWNER_MARKER" \
      '(.deleted != true) and (.description == $marker) and (.includedPermissions == ["run.services.delete"]) and
       (.stage == "GA" or .stage == "DISABLED")' <<<"$role_json" >/dev/null; then
      drift 'runner recovery role has unexpected permissions, stage, or ownership'
      return 1
    fi
    role_state=$(jq -r '.stage' <<<"$role_json")
  else
    rc=$?
    ((rc == 1)) || return "$rc"
  fi
  if [[ "$RECOVERY_ACTION" == grant-runner-recovery-delete ]]; then
    if [[ "$role_state" == DISABLED ]]; then
      echo 'Runner recovery role is disabled; refusing to reactivate it.' >&2
      return 1
    fi
    if [[ "$MODE" == check ]]; then
      [[ "$role_state" == GA && "$policy_state" == exact ]] || { echo 'Runner recovery delete grant: NOT READY'; return 1; }
    else
      if [[ "$role_state" == absent ]]; then
        mutate gcloud iam roles create "$RECOVERY_ROLE" --project="$PROJECT" --title="$RECOVERY_ROLE" --stage=GA --permissions=run.services.delete --description="$OWNER_MARKER"
      fi
      if [[ "$policy_state" == empty ]]; then
        mutate gcloud run services add-iam-policy-binding "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --member="$DEPLOYER_MEMBER" --role="$RECOVERY_ROLE_NAME" --condition=None
      fi
      capture_output "${service_policy_read[@]}" || { echo 'Cannot verify runner recovery binding.' >&2; exit 1; }
      if ! jq -e --arg role "$RECOVERY_ROLE_NAME" --arg member "$DEPLOYER_MEMBER" \
        '(.auditConfigs // []) == [] and (.bindings | length == 1) and
         (.bindings[0] | .role == $role and .members == [$member] and .condition == null)' <<<"$CAPTURED" >/dev/null; then
        echo 'Runner recovery binding readback failed.' >&2; exit 1
      fi
    fi
    echo 'Runner recovery delete grant: READY'
  else
    if [[ "$policy_state" == other ]]; then
      drift 'runner IAM contains unexpected bindings; refusing automatic revoke'
      return 1
    fi
    if [[ "$policy_state" == exact ]]; then
      if [[ "$MODE" == apply ]]; then
        mutate gcloud run services remove-iam-policy-binding "$RECOVERY_SERVICE" --project="$PROJECT" --region="$REGION" --member="$DEPLOYER_MEMBER" --role="$RECOVERY_ROLE_NAME" --condition=None
        capture_output "${service_policy_read[@]}" || { echo 'Cannot verify runner recovery revoke.' >&2; exit 1; }
        jq -e --arg role "$RECOVERY_ROLE_NAME" 'all(.bindings[]?; .role != $role)' <<<"$CAPTURED" >/dev/null || { echo 'Runner recovery revoke readback failed.' >&2; exit 1; }
      else
        echo 'Runner recovery delete grant: NOT REVOKED'
        return 1
      fi
    fi
    echo 'Runner recovery delete grant: REVOKED'
  fi
}

require_iam_policy() {
  local label=$1 policy=$2
  require_json "$label" object "$policy" || return 1
  if ! jq -e '(if has("bindings") then (.bindings | type == "array") else true end) and
    all(.bindings[]?; type == "object" and (.role | type == "string") and
      (.members | type == "array") and all(.members[]?; type == "string"))' \
    <<<"$policy" >/dev/null 2>&1; then
    printf '%s: UNREADABLE (invalid IAM policy bindings)\n' "$label" >&2
    return 1
  fi
  if jq -e --arg builder "serviceAccount:iyi-docs-builder@${PROJECT}.iam.gserviceaccount.com" \
    'any(.bindings[]?.members[]?; . == $builder)' <<<"$policy" >/dev/null; then
    drift "builder service account has a binding on ${label}; refusing adoption"
  fi
}

# Only explicit not-found errors are absence. A 403 or ambiguous error is not.
describe() {
  local label=$1
  shift
  if capture_output "$@"; then
    DESCRIPTION=$CAPTURED
    require_json "$label" object "$DESCRIPTION" || return 2
    printf '%s: PRESENT\n' "$label"
    return 0
  fi
  DESCRIPTION=
  if printf '%s\n' "$CAPTURE_ERROR" | grep -Eiq 'PERMISSION_DENIED|permission|forbidden|unauthori[sz]ed|credential|authentication|access.denied|(^|[^0-9])403([^0-9]|$)'; then
    printf '%s: UNREADABLE (authorization or authentication error): %s\n' "$label" "$CAPTURE_ERROR" >&2
    return 2
  fi
  if printf '%s\n' "$CAPTURE_ERROR" | grep -Eiq 'NOT_FOUND|not found|does not exist|(^|[^0-9])404([^0-9]|$)'; then
    printf '%s: ABSENT\n' "$label"
    return 1
  fi
  printf '%s: UNREADABLE: %s\n' "$label" "$CAPTURE_ERROR" >&2
  return 2
}

# Arguments are LABEL DESCRIBE... -- CREATE.... Existing resources are never
# silently overwritten. Type-specific checks below reject incompatible objects.
ensure_resource() {
  local label=$1 rc
  local -a read_command=() create_command=()
  shift
  while [[ "$1" != -- ]]; do read_command+=("$1"); shift; done
  shift
  create_command=("$@")
  PRESENT=0
  CREATED=0
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${read_command[@]}"
    printf 'If %s is absent:\n' "$label"
    mutate "${create_command[@]}"
    PRESENT=1
    CREATED=1
  elif describe "$label" "${read_command[@]}"; then
    PRESENT=1
  else
    rc=$?
    ((rc == 1)) || exit "$rc"
    if [[ "$MODE" == apply ]]; then
      mutate "${create_command[@]}"
      PRESENT=1
      CREATED=1
    else
      STATUS=1
    fi
  fi
}

ensure_bucket() {
  local name=$1 valid
  ensure_resource "bucket gs://${name}" \
    gcloud storage buckets describe "gs://${name}" --project="$PROJECT" --raw --format=json -- \
    gcloud storage buckets create "gs://${name}" --project="$PROJECT" --location="$REGION" \
      --uniform-bucket-level-access --public-access-prevention
  ((PRESENT)) || return 0
  if [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if ! jq -e --arg project "$PROJECT_NUMBER" --arg region "$REGION" \
      '(.projectNumber | tostring) == $project and (.location | ascii_downcase) == $region and
       .labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' \
      <<<"$DESCRIPTION" >/dev/null; then
      drift "gs://${name} has the wrong project, region, or ownership labels; refusing adoption. If creation was interrupted, verify the bucket's provenance before adding ownership labels."
      PRESENT=0
      return 0
    fi
    valid=$(jq -r '(.iamConfiguration.uniformBucketLevelAccess.enabled == true) and
      (.iamConfiguration.publicAccessPrevention == "enforced") and (.versioning.enabled == true)' <<<"$DESCRIPTION")
    if [[ "$valid" == true ]]; then return 0; fi
    if [[ "$MODE" == check ]]; then drift "gs://${name} must use uniform access, public access prevention, and versioning"; return 0; fi
  fi
  printf 'If gs://%s was created or its protections need repair:\n' "$name"
  mutate gcloud storage buckets update "gs://${name}" --project="$PROJECT" \
    --uniform-bucket-level-access --public-access-prevention --versioning --update-labels="$OWNER_LABELS"
}

ensure_registry_cleanup() {
  local policies policy_file
  policies='[{"name":"retain-recent-images","action":{"type":"Keep"},"mostRecentVersions":{"keepCount":5}},{"name":"remove-older-images","action":{"type":"Delete"},"condition":{"tagState":"any","olderThan":"30d"}}]'
  if [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if jq -e '
      (.cleanupPolicies // {}) as $p |
      (($p | keys | sort) == ["remove-older-images", "retain-recent-images"]) and
      ($p["retain-recent-images"].action == "KEEP") and
      ($p["retain-recent-images"].mostRecentVersions.keepCount == 5) and
      (($p["retain-recent-images"].mostRecentVersions.packageNamePrefixes // []) | length == 0) and
      ($p["remove-older-images"].action == "DELETE") and
      ($p["remove-older-images"].condition.olderThan == "2592000s") and
      (($p["remove-older-images"].condition.tagState // "ANY") == "ANY") and
      (($p["remove-older-images"].condition.tagPrefixes // []) | length == 0) and
      (($p["remove-older-images"].condition.versionNamePrefixes // []) | length == 0) and
      (($p["remove-older-images"].condition.packageNamePrefixes // []) | length == 0) and
      (($p["remove-older-images"].condition.newerThan // "") == "")
    ' <<<"$DESCRIPTION" >/dev/null; then
      if jq -e '.cleanupPolicyDryRun != true' <<<"$DESCRIPTION" >/dev/null; then
        echo 'Artifact Registry cleanup policies: PRESENT'
        return 0
      fi
    elif jq -e '(.cleanupPolicies // {}) | length > 0' <<<"$DESCRIPTION" >/dev/null; then
      drift 'Artifact Registry cleanup policies differ; refusing to replace existing policies'
      return 0
    fi
    if [[ "$MODE" == check ]]; then
      drift 'Artifact Registry cleanup policies are absent or in dry-run mode'
      return 0
    fi
  fi
  echo 'If registry cleanup policies are absent or disabled, configure the following JSON:'
  printf '%s\n' "$policies"
  if [[ "$MODE" == dry-run ]]; then
    printf '%s\n' "  policy_file=\$(mktemp \"\${TMPDIR:-/tmp}/iyi-cleanup.XXXXXXXX\")"
    printf "  printf %%s %q > \"\$policy_file\"\n" "$policies"
    printf "  gcloud artifacts repositories set-cleanup-policies %q --project=%q --location=%q --policy=\"\$policy_file\" --no-dry-run --quiet\n" "$REGISTRY" "$PROJECT" "$REGION"
    printf '%s\n' "  rm -f -- \"\$policy_file\""
  else
    if [[ "$MODE" == apply && "$CREATED" == 0 && "$ACTIVATE_REGISTRY_CLEANUP" != 1 ]]; then
      drift 'Artifact Registry cleanup policies are absent or disabled. Activating them deletes versions older than 30 days, except the five newest per package. Review the affected images, then re-run with --activate-registry-cleanup.'
      return 0
    fi
    policy_file=$(mktemp "${TMPDIR:-/tmp}/iyi-cleanup.XXXXXXXX")
    trap 'rm -f -- "$policy_file"' EXIT
    printf '%s' "$policies" > "$policy_file"
    mutate gcloud artifacts repositories set-cleanup-policies "$REGISTRY" \
      --project="$PROJECT" --location="$REGION" --policy="$policy_file" --no-dry-run
    rm -f -- "$policy_file"
    trap - EXIT
  fi
}

ensure_role() {
  local name=$1 permissions=$2
  ensure_resource "custom role ${name}" \
    gcloud iam roles describe "$name" --project="$PROJECT" --format=json -- \
    gcloud iam roles create "$name" --project="$PROJECT" --title="$name" \
      --stage=GA --permissions="$permissions" --description="$OWNER_MARKER"
  if [[ "$MODE" == dry-run && ( "$name" == "$APPLY_ROLE" || "$name" == "$PLAN_ROLE" ) ]]; then
    echo "If owned custom role ${name} has the prior permissions:"
    mutate gcloud iam roles update "$name" --project="$PROJECT" --permissions="$permissions"
  fi
  ((PRESENT)) || return 0
  if [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if [[ "$name" == "$APPLY_ROLE" || "$name" == "$PLAN_ROLE" ]] && jq -e \
      --arg marker "$OWNER_MARKER" --arg permissions "$permissions" \
      '(.deleted != true) and (.stage == "GA") and (.description == $marker) and
       ((.includedPermissions | sort) != ($permissions | split(",") | sort)) and
       ((.includedPermissions - ($permissions | split(","))) | length == 0)' \
      <<<"$DESCRIPTION" >/dev/null; then
      if [[ "$MODE" == apply ]]; then
        mutate gcloud iam roles update "$name" --project="$PROJECT" --permissions="$permissions"
      else
        drift "custom role ${name} needs additional permissions"
      fi
      return
    fi
    if ! jq -e --arg permissions "$permissions" --arg marker "$OWNER_MARKER" \
      '(.deleted != true) and (.stage == "GA") and (.description == $marker) and
       ((.includedPermissions | sort) == ($permissions | split(",") | sort))' \
      <<<"$DESCRIPTION" >/dev/null; then
      drift "custom role ${name} has different permissions or no ownership marker; refusing adoption"
    fi
  fi
}

# Read the current policy and add exactly the missing member and condition.
# No existing policy or third-party member is removed.
ensure_binding() {
  local label=$1 member=$2 role=$3 condition=$4 policy
  local -a read_command=() add_command=()
  shift 4
  while [[ "$1" != -- ]]; do read_command+=("$1"); shift; done
  shift
  add_command=("$@")
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${read_command[@]}"
    printf 'If binding is absent on %s:\n' "$label"
    mutate "${add_command[@]}" --member="$member" --role="$role"
    return 0
  fi
  if ! capture_output "${read_command[@]}"; then
    printf 'UNREADABLE IAM policy on %s: %s\n' "$label" "$CAPTURE_ERROR" >&2
    exit 1
  fi
  policy=$CAPTURED
  require_iam_policy "IAM policy on ${label}" "$policy" || exit 1
  if jq -e --arg member "$member" --arg role "$role" --arg condition "$condition" \
    '[.bindings[]? | select(.role == $role and (if $condition == "" then .condition == null else .condition.expression == $condition end)) | .members[]?] | index($member) != null' \
    <<<"$policy" >/dev/null; then
    printf 'Binding %s on %s for %s: PRESENT\n' "$role" "$label" "$member"
  elif [[ "$MODE" == apply ]]; then
    mutate "${add_command[@]}" --member="$member" --role="$role"
  else
    printf 'Binding %s on %s for %s: ABSENT\n' "$role" "$label" "$member"
    STATUS=1
  fi
}

project_binding() {
  local member=$1 role=$2
  ensure_binding "project ${PROJECT}" "$member" "$role" "" \
    gcloud projects get-iam-policy "$PROJECT" --format=json -- \
    gcloud projects add-iam-policy-binding "$PROJECT" --condition=None
}

account_binding() {
  local account=$1 member=$2 role=$3
  ensure_binding "service account ${account}" "$member" "$role" "" \
    gcloud iam service-accounts get-iam-policy "$account" --project="$PROJECT" --format=json -- \
    gcloud iam service-accounts add-iam-policy-binding "$account" --project="$PROJECT" --condition=None
}

bucket_binding() {
  local bucket=$1 member=$2 role=$3 expression=${4:-}
  if [[ -n "$expression" ]]; then
    ensure_binding "bucket gs://${bucket}" "$member" "$role" "$expression" \
      gcloud storage buckets get-iam-policy "gs://${bucket}" --project="$PROJECT" --format=json -- \
      gcloud storage buckets add-iam-policy-binding "gs://${bucket}" --project="$PROJECT" \
        "--condition=title=latest-checkpoint,expression=${expression}"
  else
    ensure_binding "bucket gs://${bucket}" "$member" "$role" "" \
      gcloud storage buckets get-iam-policy "gs://${bucket}" --project="$PROJECT" --format=json -- \
      gcloud storage buckets add-iam-policy-binding "gs://${bucket}" --project="$PROJECT" --condition=None
  fi
}

registry_binding() {
  local member=$1 role=$2
  ensure_binding "registry ${REGISTRY}" "$member" "$role" "" \
    gcloud artifacts repositories get-iam-policy "$REGISTRY" --project="$PROJECT" --location="$REGION" --format=json -- \
    gcloud artifacts repositories add-iam-policy-binding "$REGISTRY" --project="$PROJECT" --location="$REGION"
}

secret_binding() {
  local secret=$1 member=$2 role=$3
  ensure_binding "secret ${secret}" "$member" "$role" "" \
    gcloud secrets get-iam-policy "$secret" --project="$PROJECT" --format=json -- \
    gcloud secrets add-iam-policy-binding "$secret" --project="$PROJECT"
}

# Direct policy allowlists do not establish effective access through inheritance or groups.
docs_direct_policy_check() {
  local kind=$1 resource=$2 policy binding member role condition allowed
  shift 2
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "$@" --format=json --quiet
    return 0
  fi
  if ! capture_output "$@" --format=json --quiet; then
    if [[ "$kind" == service ]] && printf '%s' "$CAPTURE_ERROR" | grep -Eiq 'NOT_FOUND|not found|does not exist|(^|[^0-9])404([^0-9]|$)'; then
      printf 'Cloud Run service %s: ABSENT (no direct policy to inspect)\n' "$resource"
      return 0
    fi
    printf 'UNREADABLE IAM policy on %s: %s\n' "$resource" "$CAPTURE_ERROR" >&2
    STATUS=1
    return 1
  fi
  policy=$CAPTURED
  if ! require_iam_policy "$resource" "$policy"; then STATUS=1; return 1; fi
  while IFS= read -r binding; do
    role=$(jq -r '.role' <<<"$binding")
    condition=$(jq -r '.condition.expression // ""' <<<"$binding")
    while IFS= read -r member; do
      allowed=0
      case "$kind" in
        bucket)
          case "$role:$member:$condition" in
            "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}:${DEPLOYER_MEMBER}:"|"projects/${PROJECT}/roles/${BUCKET_READ_ROLE}:${PR_MEMBER}:"|"roles/storage.objectViewer:${DEPLOYER_MEMBER}:"|"roles/storage.objectViewer:serviceAccount:iyi-docs@${PROJECT}.iam.gserviceaccount.com:"|"roles/storage.objectViewer:serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com:") allowed=1 ;;
            "roles/storage.objectCreator:${DEPLOYER_MEMBER}:resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/attest/\")") allowed=1 ;;
            "roles/storage.objectCreator:serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com:resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/index/\") || resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/exports/\") || resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/builds/\")") allowed=1 ;;
            "roles/storage.objectUser:serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com:resource.name == \"projects/_/buckets/${DOCS_BUCKET}/objects/current\"") allowed=1 ;;
            # Default project-level legacy bindings that Cloud Storage puts on every bucket.
            "roles/storage.legacyBucketOwner:projectOwner:${PROJECT}:"|"roles/storage.legacyBucketOwner:projectEditor:${PROJECT}:"|"roles/storage.legacyObjectOwner:projectOwner:${PROJECT}:"|"roles/storage.legacyObjectOwner:projectEditor:${PROJECT}:"|"roles/storage.legacyBucketReader:projectViewer:${PROJECT}:"|"roles/storage.legacyObjectReader:projectViewer:${PROJECT}:") allowed=1 ;;
          esac ;;
        secret)
          case "$role:$member:$condition" in
            "roles/secretmanager.viewer:${DEPLOYER_MEMBER}:"|"roles/secretmanager.secretVersionAdder:${DEPLOYER_MEMBER}:"|"projects/${PROJECT}/roles/${SECRET_READ_ROLE}:${PR_MEMBER}:") allowed=1 ;;
            "roles/secretmanager.secretAccessor:serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com:") if [[ "$resource" == "$DOCS_WORKER_SECRET" ]]; then allowed=1; fi ;;
            "roles/secretmanager.secretAccessor:serviceAccount:iyi-docs@${PROJECT}.iam.gserviceaccount.com:") if [[ "$resource" == "$DOCS_WEB_SECRET" ]]; then allowed=1; fi ;;
          esac ;;
        service)
          case "$role:$member:$condition" in
            "roles/run.invoker:serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com:"|"roles/run.invoker:${DEPLOYER_MEMBER}:") allowed=1 ;;
          esac ;;
      esac
      if (( ! allowed )); then
        drift "unexpected direct IAM binding on ${resource}: ${member} ${role} (condition: ${condition:-none})"
      fi
    done < <(jq -r '.members[]' <<<"$binding")
  done < <(jq -c '.bindings[]?' <<<"$policy")
}

# Ancestor policies are an additional read-only check. Lack of access cannot
# establish that inherited grants are absent.
builder_ancestor_preflight() {
  local ancestors ancestor type id policy unproven=0
  if [[ "$MODE" == dry-run ]]; then
    print_read_command gcloud projects get-ancestors "$PROJECT" --format=json
    print_read_command gcloud resource-manager folders get-iam-policy '<folder-id>' --format=json
    print_read_command gcloud organizations get-iam-policy '<organization-id>' --format=json
    echo 'If readable, inspect every folder and organization ancestor IAM policy for builder grants.'
    return 0
  fi
  if ! capture_output gcloud projects get-ancestors "$PROJECT" --format=json --quiet; then
    echo 'inherited grants: unproven (could not read); group membership cannot be resolved' >&2
    STATUS=1
    return 1
  fi
  ancestors=$CAPTURED
  if ! jq -e --arg project "$PROJECT" 'type == "array" and length > 0 and all(.[];
    ((.resourceId // .) | (.type == "project" or .type == "folder" or .type == "organization") and
      (.id | type == "string" and length > 0))) and
    any(.[]; (.resourceId // .) | .type == "project" and .id == $project)' <<<"$ancestors" >/dev/null 2>&1; then
    echo 'inherited grants: unproven (invalid inventory); group membership cannot be resolved' >&2
    STATUS=1
    return 1
  fi
  while IFS=$'\t' read -r type id; do
    case "$type" in
      folder) ancestor=(gcloud resource-manager folders get-iam-policy "$id") ;;
      organization) ancestor=(gcloud organizations get-iam-policy "$id") ;;
      *) continue ;;
    esac
    if ! capture_output "${ancestor[@]}" --format=json --quiet; then
      unproven=1
      continue
    fi
    policy=$CAPTURED
    if ! require_iam_policy "ancestor ${type} ${id}" "$policy"; then
      unproven=1
    fi
  done < <(jq -r '.[] | (.resourceId // .) | [.type, .id] | @tsv' <<<"$ancestors")
  if ((unproven)); then
    echo 'inherited grants: unproven (could not read); group membership cannot be resolved' >&2
    STATUS=1
    return 1
  else
    echo 'inherited grants: inspected readable ancestor policies; group membership cannot be resolved'
  fi
}
 
# A runtime account is reused only when no grant reaches it beyond the deployer's
# serviceAccountUser binding and it has no user-managed key. Drift is reported for
# review; this script never removes a grant or key.
runtime_project_preflight() {
  local name policy members
  local -a runtime_members=()
  if [[ "$MODE" == dry-run ]]; then
    print_read_command gcloud projects get-iam-policy "$PROJECT" --format=json
    echo 'Effective preflight: runtime project grants are limited to the instance-scoped Cloud SQL clients and the catalog job invoker; builder grants are refused.'
    return 0
  fi
  for name in "${RUNTIME_ACCOUNTS[@]}"; do runtime_members+=("serviceAccount:${name}@${PROJECT}.iam.gserviceaccount.com"); done
  members=$(printf '%s\n' "${runtime_members[@]}" | jq -Rsc 'split("\n") | map(select(length > 0))')
  if ! capture_output gcloud projects get-iam-policy "$PROJECT" --format=json --quiet; then
    printf 'UNREADABLE project IAM policy on %s: %s\n' "$PROJECT" "$CAPTURE_ERROR" >&2
    exit 1
  fi
  policy=$CAPTURED
  require_iam_policy "project IAM policy on ${PROJECT}" "$policy" || exit 1
  if ! jq -e --argjson members "$members" \
    --arg newsletter "serviceAccount:iyi-newsletter@${PROJECT}.iam.gserviceaccount.com" \
    --arg packs "serviceAccount:iyi-packs@${PROJECT}.iam.gserviceaccount.com" \
    --arg catalog "serviceAccount:iyi-packs-catalog@${PROJECT}.iam.gserviceaccount.com" \
    --arg docs "serviceAccount:iyi-docs@${PROJECT}.iam.gserviceaccount.com" \
    --arg worker "serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" \
    --arg expression "resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'" \
    --arg job_expression "resource.service == 'run.googleapis.com' && resource.name == 'projects/${PROJECT}/locations/${REGION}/jobs/iyi-packs-catalog'" \
    'all(.bindings[]?; . as $binding | all(.members[]?; . as $member |
       (($members | index($member)) == null) or
       (($member == $newsletter or $member == $packs or $member == $catalog or $member == $docs or $member == $worker) and $binding.role == "roles/cloudsql.client" and $binding.condition.expression == $expression) or
       ($member == $catalog and $binding.role == "roles/run.invoker" and $binding.condition.expression == $job_expression)))' \
    <<<"$policy" >/dev/null; then
    drift "project ${PROJECT} grants a project role to a runtime account; refusing adoption. Review and remove the grant by hand."
  fi
}

runtime_account_preflight() {
  local email=$1 policy keys
  if [[ "$MODE" == dry-run ]]; then
    print_read_command gcloud iam service-accounts get-iam-policy "$email" --project="$PROJECT" --format=json
    print_read_command gcloud iam service-accounts keys list --iam-account="$email" --managed-by=user --project="$PROJECT" --format=json
    printf 'Effective preflight for %s: its policy may hold only %s serviceAccountUser, unconditionally, and it may have no user-managed key; the docs worker also permits Scheduler tokenCreator.\n' "$email" "$DEPLOYER"
    return 0
  fi
  if ! capture_output gcloud iam service-accounts get-iam-policy "$email" --project="$PROJECT" --format=json --quiet; then
    printf 'UNREADABLE IAM policy on service account %s: %s\n' "$email" "$CAPTURE_ERROR" >&2
    exit 1
  fi
  policy=$CAPTURED
  require_iam_policy "IAM policy on service account ${email}" "$policy" || exit 1
  if ! jq -e --arg member "$DEPLOYER_MEMBER" \
    --arg email "$email" --arg worker "iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" \
    --arg scheduler "serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-cloudscheduler.iam.gserviceaccount.com" \
    'all(.bindings[]?; .condition == null and
      ((.role == "roles/iam.serviceAccountUser" and all(.members[]?; . == $member)) or
       ($email == $worker and .role == "roles/iam.serviceAccountTokenCreator" and all(.members[]?; . == $scheduler))))' \
    <<<"$policy" >/dev/null; then
    drift "service account ${email} grants access beyond the deployer's serviceAccountUser; refusing adoption. Review and remove the grant by hand."
    return 0
  fi
  if ! capture_output gcloud iam service-accounts keys list --iam-account="$email" --managed-by=user --project="$PROJECT" --format=json --quiet; then
    printf 'UNREADABLE keys on service account %s: %s\n' "$email" "$CAPTURE_ERROR" >&2
    exit 1
  fi
  keys=$CAPTURED
  require_json "user-managed keys on ${email}" array "$keys" || exit 1
  if ! jq -e 'length == 0' <<<"$keys" >/dev/null; then
    drift "service account ${email} has a user-managed key; refusing adoption. Review and delete the key by hand."
  fi
}

# The project must be linked to the supplied billing account before any budget
# change. Mismatches print neither account ID.
ensure_billing_link() {
  local -a billing_command=(gcloud billing projects describe "$PROJECT" --format=json --quiet)
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${billing_command[@]}"
    echo 'Precondition: the project billing account must match the supplied account before any budget change.'
    return 0
  fi
  if [[ "$MODE" == check ]] && ! printf '%s\n' "$enabled" | grep -Fxq cloudbilling.googleapis.com; then
    echo 'Billing link: UNCHECKED (Cloud Billing API is disabled)'
    STATUS=1
    return 0
  fi
  if ! capture_output "${billing_command[@]}"; then
    echo 'Billing link: UNREADABLE. Check the human CLI login and Cloud Billing API access; the account is withheld.' >&2
    exit 1
  fi
  require_json 'billing link' object "$CAPTURED" || exit 1
  if jq -e --arg expected "billingAccounts/${BILLING_ACCOUNT}" \
    '.billingEnabled == true and .billingAccountName == $expected' <<<"$CAPTURED" >/dev/null; then
    echo 'Billing link: PRESENT for the supplied account'
  else
    drift "the supplied billing account is not the active billing account of ${PROJECT}; refusing before any budget change"
  fi
}

ensure_budget() {
  local result budget_account=$BILLING_ACCOUNT arg
  if [[ "$MODE" == dry-run ]]; then budget_account="\${IYI_BILLING_ACCOUNT}"; fi
  local -a list_command=(gcloud billing budgets list --billing-account="$budget_account" \
    --billing-project="$PROJECT" --format=json --quiet)
  local -a create_command=(gcloud billing budgets create --billing-account="$budget_account" \
    --billing-project="$PROJECT" --display-name="$BUDGET_NAME" --budget-amount=200USD \
    --calendar-period=month --filter-projects="projects/${PROJECT_NUMBER}" \
    "--threshold-rule=percent=0.5,basis=current-spend" \
    "--threshold-rule=percent=0.9,basis=current-spend" \
    "--threshold-rule=percent=1.0,basis=current-spend" --quiet)
  echo 'Human review only, not run: update a verified budget ID after inspecting all mismatched settings.'
  printf '%s\n' "CLOUDSDK_CORE_DISABLE_FILE_LOGGING=true gcloud billing budgets update \"\${BUDGET_ID}\" --billing-account=\"\${IYI_BILLING_ACCOUNT}\" --billing-project=iyi-lang --budget-amount=200USD --calendar-period=month --filter-projects=projects/477913052471 --quiet >/dev/null 2>&1"
  echo 'Threshold mismatches require the console or a separately reviewed --threshold-rules-from-file update.'
  echo 'The template does not clear other filters, Pub/Sub, spend caps, extra recipients, or re-enable disabled default recipients.'
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${list_command[@]}"
    echo 'If the single-project budget is absent and no same-name budget exists:'
    printf 'CLOUDSDK_CORE_DISABLE_FILE_LOGGING=true'
    for arg in "${create_command[@]}"; do
      if [[ "$arg" == "--billing-account=\${IYI_BILLING_ACCOUNT}" ]]; then
        printf ' --billing-account="%s"' "\${IYI_BILLING_ACCOUNT}"
      else
        printf ' %q' "$arg"
      fi
    done
    printf ' >/dev/null 2>&1\n'
    echo 'Duplicate or incompatible same-name budgets stop bootstrap; none are updated or deleted automatically.'
    return 0
  fi
  if [[ "$MODE" == check ]] && ! printf '%s\n' "$enabled" | grep -Fxq billingbudgets.googleapis.com; then
    echo 'Budget: UNCHECKED (Billing Budget API is disabled)'
    return 0
  fi
  # gcloud's result is piped directly to jq; only fixed field names and status
  # leave the pipe. Never print its output or stderr, which can contain the ID.
  if ! result=$("${list_command[@]}" 2>/dev/null |
    jq -er --arg name "$BUDGET_NAME" --arg project "projects/${PROJECT_NUMBER}" '
      [.[] | select(.displayName == $name)] as $matches |
      if ($matches | length) == 0 then "ABSENT"
      elif ($matches | length) > 1 then "DUPLICATE"
      else
        $matches[0] |
        [
          (if (.budgetFilter.projects // []) == [$project] then empty else "project scope" end),
          (if ((.budgetFilter.calendarPeriod // "MONTH") == "MONTH") and (.budgetFilter.customPeriod == null)
            then empty else "calendar period" end),
          (if ((.budgetFilter.resourceAncestors // []) | length == 0) and
              ((.budgetFilter.services // []) | length == 0) and
              ((.budgetFilter.subaccounts // []) | length == 0) and
              ((.budgetFilter.labels // {}) | length == 0) and
              ((.budgetFilter.creditTypes // []) | length == 0) and
              ((.budgetFilter.creditTypesTreatment // "INCLUDE_ALL_CREDITS") == "INCLUDE_ALL_CREDITS" or
               .budgetFilter.creditTypesTreatment == "CREDIT_TYPES_TREATMENT_UNSPECIFIED")
            then empty else "additional filters" end),
          (if .amount.specifiedAmount.currencyCode == "USD" and
              ((.amount.specifiedAmount.units | tostring) == "200") and
              ((.amount.specifiedAmount.nanos // 0) == 0) and .amount.lastPeriodAmount == null
            then empty else "amount" end),
          (if ([.thresholdRules[]? | {percent: .thresholdPercent,
                basis: (if (.spendBasis // "BASIS_UNSPECIFIED") == "BASIS_UNSPECIFIED"
                        then "CURRENT_SPEND" else .spendBasis end)}] | sort_by(.percent)) ==
              [{"percent": 0.5, "basis": "CURRENT_SPEND"},
               {"percent": 0.9, "basis": "CURRENT_SPEND"},
               {"percent": 1, "basis": "CURRENT_SPEND"}]
            then empty else "threshold rules" end),
          (if all([.notificationsRule // {}, .allUpdatesRule // {}][];
                (.pubsubTopic // "") == "" and
                ((.monitoringNotificationChannels // []) | length == 0) and
                .disableDefaultIamRecipients != true and .enableProjectLevelRecipients != true)
            then empty else "notification recipients or Pub/Sub" end),
          (if .spendCap == null then empty else "spend cap" end)
        ] as $mismatches |
        if ($mismatches | length) == 0 then "PRESENT"
        else "DRIFT: " + ($mismatches | join(", ")) end
      end' 2>/dev/null); then
    echo 'Budget: UNREADABLE. Check the human CLI login, billing-account budget-list access, and quota project; the account is withheld.' >&2
    exit 1
  fi
  case "$result" in
    PRESENT) echo 'Budget: PRESENT and compatible' ;;
    DUPLICATE) drift 'budget has multiple same-name matches; refusing adoption' ;;
    DRIFT:*) drift "budget has mismatched fields: ${result#DRIFT: }; refusing adoption" ;;
    ABSENT)
      if [[ "$MODE" == check ]]; then
        echo 'Budget: ABSENT'
        STATUS=1
      elif ! "${create_command[@]}" >/dev/null 2>&1; then
        echo 'Budget: CREATE FAILED. Check human budget-create access and the account currency; the account is withheld.' >&2
        exit 1
      else
        echo 'Budget: CREATED'
      fi
      ;;
    *) echo 'Budget: UNREADABLE (unexpected sanitized result)' >&2; exit 1 ;;
  esac
}

config_command=(gcloud config list --format=json --quiet)
active_account_command=(gcloud auth list --filter=status:ACTIVE --format='value(account)' --quiet)
access_token_command=(gcloud auth print-access-token --quiet)
project_command=(gcloud projects describe "$PROJECT" --format='value(projectNumber)' --quiet)
services_command=(gcloud services list --enabled --project="$PROJECT" --format='value(config.name)' --quiet)

if [[ "$MODE" != dry-run ]]; then
  for executable in gcloud jq grep; do
    command -v "$executable" >/dev/null || { printf 'Missing command: %s\n' "$executable" >&2; exit 1; }
  done
  if [[ "$MODE" == apply && ( ! -t 0 || ! -t 1 || -n "${CI:-}" || -n "${GITHUB_ACTIONS:-}" ) ]]; then
    echo 'Refusing --apply outside an interactive human session; it must never run in CI.' >&2
    exit 1
  fi
  for name in GOOGLE_APPLICATION_CREDENTIALS GOOGLE_OAUTH_ACCESS_TOKEN CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE \
    CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT CLOUDSDK_AUTH_ACCESS_TOKEN CLOUDSDK_AUTH_ACCESS_TOKEN_FILE \
    CLOUDSDK_AUTH_DISABLE_CREDENTIALS CLOUDSDK_CORE_ACCOUNT; do
    if [[ -n "${!name:-}" ]]; then
      printf 'Refusing credential or account override %s; use the active human gcloud CLI login.\n' "$name" >&2
      exit 1
    fi
  done
  export CLOUDSDK_CORE_DISABLE_PROMPTS=1
  export CLOUDSDK_CORE_DISABLE_FILE_LOGGING=true
  config=$("${config_command[@]}")
  require_json 'gcloud configuration' object "$config" || exit 1
  if ! jq -e '.auth == null or (.auth | type == "object")' <<<"$config" >/dev/null 2>&1; then
    echo 'gcloud configuration: UNREADABLE (invalid auth section)' >&2
    exit 1
  fi
  if jq -e '(.auth.credential_file_override // "") != "" or
    (.auth.impersonate_service_account // "") != "" or (.auth.access_token_file // "") != ""' \
    <<<"$config" >/dev/null; then
    echo 'Refusing configured gcloud credential-file, token-file, or service-account impersonation override.' >&2
    exit 1
  fi
  active_account=$("${active_account_command[@]}")
  if [[ -z "$active_account" || "$active_account" == *gserviceaccount.com* ]]; then
    echo 'No active human gcloud CLI login. Run gcloud auth login interactively, then retry; ADC is not used.' >&2
    exit 1
  fi
  if ! "${access_token_command[@]}" >/dev/null 2>&1; then
    echo 'The active gcloud CLI login is expired or cannot refresh. Run gcloud auth login interactively, then retry; ADC is not used.' >&2
    exit 1
  fi
  actual_number=$("${project_command[@]}")
  if [[ "$actual_number" != "$PROJECT_NUMBER" ]]; then
    printf 'Project number mismatch: expected %s, received %s; refusing to proceed.\n' "$PROJECT_NUMBER" "$actual_number" >&2
    exit 1
  fi
  enabled=$("${services_command[@]}")
else
  print_read_command "${config_command[@]}"
  print_read_command "${active_account_command[@]}"
  print_read_command "${access_token_command[@]}"
  print_read_command "${project_command[@]}"
  print_read_command "${services_command[@]}"
fi

if [[ -n "$RECOVERY_ACTION" ]]; then
  runner_recovery
  exit $?
fi

for api in "${APIS[@]}"; do
  if [[ "$MODE" == dry-run ]]; then
    printf 'If API %s is disabled:\n' "$api"
    mutate gcloud services enable "$api" --project="$PROJECT"
  elif printf '%s\n' "$enabled" | grep -Fxq "$api"; then
    printf 'API %s: ENABLED\n' "$api"
  elif [[ "$MODE" == apply ]]; then
    mutate gcloud services enable "$api" --project="$PROJECT"
  else
    printf 'API %s: DISABLED\n' "$api"
    STATUS=1
  fi
done

ensure_billing_link
ensure_budget

ensure_resource "workload identity pool ${POOL}" \
  gcloud iam workload-identity-pools describe "$POOL" --location=global --project="$PROJECT" --format=json -- \
  gcloud iam workload-identity-pools create "$POOL" --location=global --project="$PROJECT" \
    --display-name="$POOL" --description="$OWNER_MARKER"
pool_present=$PRESENT
if ((pool_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
  jq -e --arg marker "$OWNER_MARKER" '.disabled != true and .state == "ACTIVE" and .description == $marker' \
    <<<"$DESCRIPTION" >/dev/null || drift "workload identity pool is inactive or lacks its ownership marker"
fi

providers_command=(gcloud iam workload-identity-pools providers list --workload-identity-pool="$POOL" \
  --location=global --project="$PROJECT" --format=json --quiet)

if ((pool_present)); then
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${providers_command[@]}"
    printf 'Precondition: pool %s in project %s must contain no active provider except %s; other providers are never deleted.\n' "$POOL" "$PROJECT" "$PROVIDER"
  else
    if ! capture_output "${providers_command[@]}"; then
      printf 'UNREADABLE workload identity providers in %s: %s\n' "$POOL" "$CAPTURE_ERROR" >&2
      exit 1
    fi
    providers=$CAPTURED
    require_json "workload identity providers in ${POOL}" array "$providers" || exit 1
    if ! jq -e --arg provider "$PROVIDER_NAME" \
      'all(.[]; .disabled == true or .state == "DELETED" or (.state == "ACTIVE" and .name == $provider))' \
      <<<"$providers" >/dev/null; then
      drift "pool ${POOL} contains another active or unknown-state provider; refusing to delete it or grant access"
    fi
  fi
fi

provider_present=0
if ((pool_present)); then
  ensure_resource "workload identity provider ${POOL}/${PROVIDER}" \
    gcloud iam workload-identity-pools providers describe "$PROVIDER" --workload-identity-pool="$POOL" --location=global --project="$PROJECT" --format=json -- \
    gcloud iam workload-identity-pools providers create-oidc "$PROVIDER" --workload-identity-pool="$POOL" \
      --location=global --project="$PROJECT" --issuer-uri='https://token.actions.githubusercontent.com' \
      --attribute-mapping="$MAPPING" --attribute-condition="$CONDITION" --display-name='iyi GitHub Actions' \
      --description="$OWNER_MARKER"
  provider_present=$PRESENT
  if ((provider_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if ! jq -e --arg condition "$CONDITION" --arg marker "$OWNER_MARKER" \
      '.disabled != true and .state == "ACTIVE" and .description == $marker and .oidc.issuerUri == "https://token.actions.githubusercontent.com" and
       .attributeCondition == $condition and .attributeMapping == {
         "google.subject": "assertion.sub",
         "attribute.repository": "assertion.repository",
         "attribute.repo_event": "assertion.repository + \u0027:\u0027 + assertion.event_name"
       }' <<<"$DESCRIPTION" >/dev/null; then
      drift 'workload identity provider ownership, issuer, condition, mapping, or state differs; refusing adoption'
    fi
  fi
fi

ensure_resource "service account ${DEPLOYER}" \
  gcloud iam service-accounts describe "$DEPLOYER" --project="$PROJECT" --format=json -- \
  gcloud iam service-accounts create iyi-deployer --project="$PROJECT" --display-name=iyi-deployer \
    --description="$OWNER_MARKER"
deployer_present=$PRESENT
if ((deployer_present)); then
  if [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    jq -e --arg marker "$OWNER_MARKER" '.disabled != true and .description == $marker' \
      <<<"$DESCRIPTION" >/dev/null || drift "service account ${DEPLOYER} is disabled or lacks its ownership marker"
  fi
  deployer_policy_command=(gcloud iam service-accounts get-iam-policy "$DEPLOYER" --project="$PROJECT" --format=json --quiet)
  if [[ "$MODE" == dry-run ]]; then
    print_read_command "${deployer_policy_command[@]}"
    echo 'Existing workloadIdentityUser bindings on the deployer must contain only the push principal, unconditionally.'
  else
    policy=$("${deployer_policy_command[@]}")
    require_iam_policy "IAM policy on service account ${DEPLOYER}" "$policy" || exit 1
    if ! jq -e --arg member "$PUSH_MEMBER" \
      'all(.bindings[]? | select(.role == "roles/iam.workloadIdentityUser" or (.role | startswith("roles/iam.workloadIdentityUser_withcond_")));
        .role == "roles/iam.workloadIdentityUser" and .condition == null and all(.members[]?; . == $member))' \
      <<<"$policy" >/dev/null; then
      drift 'deployer has another or conditional workloadIdentityUser binding; refusing to remove or widen it'
    fi
  fi
  account_binding "$DEPLOYER" "$PUSH_MEMBER" roles/iam.workloadIdentityUser
fi
runtime_project_preflight
builder_ancestor_preflight
for name in "${RUNTIME_ACCOUNTS[@]}"; do
  email="${name}@${PROJECT}.iam.gserviceaccount.com"
  ensure_resource "service account ${email}" \
    gcloud iam service-accounts describe "$email" --project="$PROJECT" --format=json -- \
    gcloud iam service-accounts create "$name" --project="$PROJECT" --display-name="$name" \
      --description="$OWNER_MARKER"
  if ((PRESENT)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    jq -e --arg marker "$OWNER_MARKER" '.disabled != true and .description == $marker' \
      <<<"$DESCRIPTION" >/dev/null || drift "service account ${email} is disabled or lacks its ownership marker"
  fi
  if ((PRESENT)); then runtime_account_preflight "$email"; fi
  if ((PRESENT && deployer_present)); then
    account_binding "$email" "$DEPLOYER_MEMBER" roles/iam.serviceAccountUser
  fi
  if ((PRESENT)) && [[ "$name" == iyi-docs-worker ]]; then
    account_binding "$email" "serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-cloudscheduler.iam.gserviceaccount.com" roles/iam.serviceAccountTokenCreator
  fi
done

ensure_bucket "$STATE_BUCKET"; state_present=$PRESENT
ensure_bucket "$PROXY_BUCKET"; proxy_present=$PRESENT
ensure_bucket "$SUM_BUCKET"; sum_present=$PRESENT
ensure_bucket "$DOCS_BUCKET"; docs_present=$PRESENT
ensure_resource "Artifact Registry repository ${REGISTRY}" \
  gcloud artifacts repositories describe "$REGISTRY" --project="$PROJECT" --location="$REGION" --format=json -- \
  gcloud artifacts repositories create "$REGISTRY" --project="$PROJECT" --location="$REGION" \
    --repository-format=docker --description='iyi package stack container images' --labels="$OWNER_LABELS"
registry_present=$PRESENT
if ((registry_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
  if ! jq -e '.format == "DOCKER" and .labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' \
    <<<"$DESCRIPTION" >/dev/null; then
    drift 'Artifact Registry repository has the wrong format or ownership labels; refusing adoption'
    registry_present=0
  fi
fi
if ((registry_present)); then ensure_registry_cleanup; fi
ensure_resource "staging secret ${SECRET}" \
  gcloud secrets describe "$SECRET" --project="$PROJECT" --format=json -- \
  gcloud secrets create "$SECRET" --project="$PROJECT" --replication-policy=automatic --labels="$OWNER_LABELS"
secret_present=$PRESENT
if ((secret_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
  if ! jq -e '.labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' <<<"$DESCRIPTION" >/dev/null; then
    drift "staging secret ${SECRET} lacks the ownership labels; refusing adoption"
    secret_present=0
  fi
fi
ensure_resource "newsletter secret ${NEWSLETTER_SECRET}" \
  gcloud secrets describe "$NEWSLETTER_SECRET" --project="$PROJECT" --format=json -- \
  gcloud secrets create "$NEWSLETTER_SECRET" --project="$PROJECT" --replication-policy=automatic --labels="$OWNER_LABELS"
newsletter_secret_present=$PRESENT
if ((newsletter_secret_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
  if ! jq -e '.labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' <<<"$DESCRIPTION" >/dev/null; then
    drift "newsletter secret ${NEWSLETTER_SECRET} lacks the ownership labels; refusing adoption"
    newsletter_secret_present=0
  fi
fi

ensure_resource "newsletter database URL secret ${NEWSLETTER_DATABASE_SECRET}" \
  gcloud secrets describe "$NEWSLETTER_DATABASE_SECRET" --project="$PROJECT" --format=json -- \
  gcloud secrets create "$NEWSLETTER_DATABASE_SECRET" --project="$PROJECT" --replication-policy=automatic --labels="$OWNER_LABELS"
database_secret_present=$PRESENT
if ((database_secret_present)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
  if ! jq -e '.labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' <<<"$DESCRIPTION" >/dev/null; then
    drift "newsletter database secret ${NEWSLETTER_DATABASE_SECRET} lacks the ownership labels; refusing adoption"
    database_secret_present=0
  fi
fi

# Adopting pre-existing same-named secrets is an owner decision. Bootstrap
# checks ownership labels but does not validate their existing IAM policies.
for packs_secret in "$PACKS_WRITER_SECRET" "$PACKS_READER_SECRET" "$PACKS_TOKEN_SECRET"; do
  ensure_resource "packs secret ${packs_secret}" \
    gcloud secrets describe "$packs_secret" --project="$PROJECT" --format=json -- \
    gcloud secrets create "$packs_secret" --project="$PROJECT" --replication-policy=automatic --labels="$OWNER_LABELS"
  if ((PRESENT)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if ! jq -e '.labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' <<<"$DESCRIPTION" >/dev/null; then
      drift "packs secret ${packs_secret} lacks the ownership labels; refusing adoption"
      PRESENT=0
    fi
  fi
  if ((PRESENT)); then
    secret_binding "$packs_secret" "$DEPLOYER_MEMBER" roles/secretmanager.viewer
    if [[ "$packs_secret" != "$PACKS_TOKEN_SECRET" ]]; then
      secret_binding "$packs_secret" "$DEPLOYER_MEMBER" roles/secretmanager.secretVersionAdder
    fi
    if [[ "$packs_secret" == "$PACKS_READER_SECRET" ]]; then
      secret_binding "$packs_secret" "serviceAccount:iyi-packs@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
    else
      secret_binding "$packs_secret" "serviceAccount:iyi-packs-catalog@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
    fi
  fi
done

ensure_role "$SECRET_READ_ROLE" 'secretmanager.secrets.get'

for docs_secret in "$DOCS_WORKER_SECRET" "$DOCS_WEB_SECRET"; do
  ensure_resource "docs secret ${docs_secret}" \
    gcloud secrets describe "$docs_secret" --project="$PROJECT" --format=json -- \
    gcloud secrets create "$docs_secret" --project="$PROJECT" --replication-policy=automatic --labels="$OWNER_LABELS"
  if ((PRESENT)) && [[ "$MODE" != dry-run && "$CREATED" == 0 ]]; then
    if ! jq -e '.labels.stack == "iyi" and .labels.managed_by == "iyi_infra"' <<<"$DESCRIPTION" >/dev/null; then
      drift "docs secret ${docs_secret} lacks the ownership labels; refusing adoption"
      PRESENT=0
    fi
  fi
  if ((PRESENT)); then
    secret_binding "$docs_secret" "$DEPLOYER_MEMBER" roles/secretmanager.viewer
    secret_binding "$docs_secret" "$DEPLOYER_MEMBER" roles/secretmanager.secretVersionAdder
    secret_binding "$docs_secret" "$PR_MEMBER" "projects/${PROJECT}/roles/${SECRET_READ_ROLE}"
    if [[ "$docs_secret" == "$DOCS_WORKER_SECRET" ]]; then
      secret_binding "$docs_secret" "serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
    else
      secret_binding "$docs_secret" "serviceAccount:iyi-docs@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
    fi
  fi
done

ensure_role "$APPLY_ROLE" "$APPLY_PERMISSIONS"
ensure_role "$PLAN_ROLE" "$PLAN_PERMISSIONS"
ensure_role "$BUCKET_READ_ROLE" 'storage.buckets.get'
ensure_role "$REGISTRY_READ_ROLE" 'artifactregistry.repositories.get'
ensure_role "$RUN_POLICY_ROLE" 'run.services.setIamPolicy'
ensure_role "$SQL_INSTANCE_ROLE" 'cloudsql.instances.update'

# Firebase Hosting does not support custom roles. These predefined roles have
# project-wide scope. Admin can delete every site, including the default site.
project_binding "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${APPLY_ROLE}"
project_binding "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${RUN_POLICY_ROLE}"
project_binding "$DEPLOYER_MEMBER" roles/firebasehosting.admin
project_binding "$PR_MEMBER" "projects/${PROJECT}/roles/${PLAN_ROLE}"
project_binding "$PR_MEMBER" roles/firebasehosting.viewer
ensure_binding "project ${PROJECT}" "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${SQL_INSTANCE_ROLE}" \
  "resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'" \
  gcloud projects get-iam-policy "$PROJECT" --format=json -- \
  gcloud projects add-iam-policy-binding "$PROJECT" \
    "--condition=title=newsletter-sql-admin,expression=resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'"
ensure_binding "project ${PROJECT}" "serviceAccount:iyi-newsletter@${PROJECT}.iam.gserviceaccount.com" roles/cloudsql.client \
  "resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'" \
  gcloud projects get-iam-policy "$PROJECT" --format=json -- \
  gcloud projects add-iam-policy-binding "$PROJECT" \
    "--condition=title=newsletter-sql,expression=resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'"


for name in iyi-packs iyi-packs-catalog iyi-docs iyi-docs-worker; do
  ensure_binding "project ${PROJECT}" "serviceAccount:${name}@${PROJECT}.iam.gserviceaccount.com" roles/cloudsql.client \
    "resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'" \
    gcloud projects get-iam-policy "$PROJECT" --format=json -- \
    gcloud projects add-iam-policy-binding "$PROJECT" \
      "--condition=title=packs-sql,expression=resource.name == 'projects/${PROJECT}/instances/${NEWSLETTER_INSTANCE}' && resource.service == 'sqladmin.googleapis.com'"
done
# Live Cloud Run job IAM condition support remains unproven.
ensure_binding "project ${PROJECT}" "serviceAccount:iyi-packs-catalog@${PROJECT}.iam.gserviceaccount.com" roles/run.invoker \
  "resource.service == 'run.googleapis.com' && resource.name == 'projects/${PROJECT}/locations/${REGION}/jobs/iyi-packs-catalog'" \
  gcloud projects get-iam-policy "$PROJECT" --format=json -- \
  gcloud projects add-iam-policy-binding "$PROJECT" \
    "--condition=title=packs-catalog-invoker,expression=resource.service == 'run.googleapis.com' && resource.name == 'projects/${PROJECT}/locations/${REGION}/jobs/iyi-packs-catalog'"

if ((state_present)); then
  bucket_binding "$STATE_BUCKET" "$DEPLOYER_MEMBER" roles/storage.objectAdmin
  bucket_binding "$STATE_BUCKET" "$PR_MEMBER" roles/storage.objectViewer
fi
if ((proxy_present)); then
  bucket_binding "$PROXY_BUCKET" "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$PROXY_BUCKET" "$PR_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$PROXY_BUCKET" "serviceAccount:iyi-proxy@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
  bucket_binding "$PROXY_BUCKET" "serviceAccount:iyi-ingest@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectCreator
  bucket_binding "$PROXY_BUCKET" "serviceAccount:iyi-ingest@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
fi
if ((sum_present)); then
  bucket_binding "$SUM_BUCKET" "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$SUM_BUCKET" "$PR_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$SUM_BUCKET" "serviceAccount:iyi-sum-reader@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
  bucket_binding "$SUM_BUCKET" "serviceAccount:iyi-sum-sequencer@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
  bucket_binding "$SUM_BUCKET" "serviceAccount:iyi-sum-sequencer@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectCreator
  bucket_binding "$SUM_BUCKET" "serviceAccount:iyi-sum-sequencer@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectUser \
    "resource.name == \"projects/_/buckets/${SUM_BUCKET}/objects/latest\""
fi
if ((docs_present)); then
  bucket_binding "$DOCS_BUCKET" "$DEPLOYER_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$DOCS_BUCKET" "$PR_MEMBER" "projects/${PROJECT}/roles/${BUCKET_READ_ROLE}"
  bucket_binding "$DOCS_BUCKET" "$DEPLOYER_MEMBER" roles/storage.objectViewer
  bucket_binding "$DOCS_BUCKET" "$DEPLOYER_MEMBER" roles/storage.objectCreator \
    "resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/attest/\")"
  bucket_binding "$DOCS_BUCKET" "serviceAccount:iyi-docs@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
  bucket_binding "$DOCS_BUCKET" "serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectViewer
  bucket_binding "$DOCS_BUCKET" "serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectCreator \
    "resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/index/\") || resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/exports/\") || resource.name.startsWith(\"projects/_/buckets/${DOCS_BUCKET}/objects/builds/\")"
  bucket_binding "$DOCS_BUCKET" "serviceAccount:iyi-docs-worker@${PROJECT}.iam.gserviceaccount.com" roles/storage.objectUser \
    "resource.name == \"projects/_/buckets/${DOCS_BUCKET}/objects/current\""
fi
if ((docs_present)); then
  docs_direct_policy_check bucket "gs://${DOCS_BUCKET}" gcloud storage buckets get-iam-policy "gs://${DOCS_BUCKET}" --project="$PROJECT"
fi
for docs_secret in "$DOCS_WORKER_SECRET" "$DOCS_WEB_SECRET"; do
  docs_direct_policy_check secret "$docs_secret" gcloud secrets get-iam-policy "$docs_secret" --project="$PROJECT"
done
for docs_service in iyi-docs-worker-b iyi-docs-builder-c; do
  docs_direct_policy_check service "$docs_service" gcloud run services get-iam-policy "$docs_service" --project="$PROJECT" --region="$REGION"
done
echo 'Direct IAM inspection does not cover inherited access, group membership, or custom-role effective permissions.'

if ((registry_present)); then
  registry_binding "$DEPLOYER_MEMBER" roles/artifactregistry.writer
  registry_binding "$PR_MEMBER" "projects/${PROJECT}/roles/${REGISTRY_READ_ROLE}"
  for name in iyi-proxy iyi-sum-reader iyi-sum-sequencer iyi-ingest iyi-probe; do
    registry_binding "serviceAccount:${name}@${PROJECT}.iam.gserviceaccount.com" roles/artifactregistry.reader
  done
fi
if ((secret_present)); then
  secret_binding "$SECRET" "$DEPLOYER_MEMBER" roles/secretmanager.secretVersionAdder
  secret_binding "$SECRET" "$DEPLOYER_MEMBER" roles/secretmanager.viewer
  secret_binding "$SECRET" "$PR_MEMBER" "projects/${PROJECT}/roles/${SECRET_READ_ROLE}"
  secret_binding "$SECRET" "serviceAccount:iyi-sum-sequencer@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
fi
if ((newsletter_secret_present)); then
  secret_binding "$NEWSLETTER_SECRET" "serviceAccount:iyi-newsletter@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
fi
if ((database_secret_present)); then
  secret_binding "$NEWSLETTER_DATABASE_SECRET" "$DEPLOYER_MEMBER" roles/secretmanager.secretVersionAdder
  secret_binding "$NEWSLETTER_DATABASE_SECRET" "$DEPLOYER_MEMBER" roles/secretmanager.viewer
  secret_binding "$NEWSLETTER_DATABASE_SECRET" "serviceAccount:iyi-newsletter@${PROJECT}.iam.gserviceaccount.com" roles/secretmanager.secretAccessor
fi

cat <<EOF
Repository variables (commands are not run by this script):
gh variable set IYI_PROJECT_ID --repo ${REPOSITORY} --body ${PROJECT}
gh variable set IYI_WIF_PROVIDER --repo ${REPOSITORY} --body ${PROVIDER_NAME}
gh variable set IYI_DEPLOYER_SERVICE_ACCOUNT --repo ${REPOSITORY} --body ${DEPLOYER}
The billing account is supplied only to the human bootstrap, never to the CI plan or apply jobs.

The PR principal is direct WIF with metadata and state-object read access, not the deployer.
Principal-set grants trust the whole pool. A provider added or enabled later could match these attributes; restrict pool administration.
Artifact Registry writer is granted only on ${REGISTRY} after it exists, never project-wide.
Registry cleanup deletes versions older than 30 days except the five most recent per package; an active older image may be deleted. Apply activates it only with --activate-registry-cleanup.
No production sum bucket, production secret, secret value, or key version is created.
No newsletter database password is generated by bootstrap; the trusted main CI job creates the credential outside Terraform state.
Firebase Hosting Admin can modify and delete every Hosting site in the project, including the default site.
run.services.setIamPolicy applies project-wide and can change access on any Cloud Run service.
API enablement, Cloud Run creation/updates, and log exclusions are project-wide.
Deploying code as the individually authorized runtime identities can exercise their data and staging-key access.
PR access to state may expose any sensitive values stored there. Group membership and IAM policies outside the inspected resources are not checked for builder grants.
EOF
if [[ "$MODE" == check ]]; then
  if ((STATUS == 0)); then
    echo 'Bootstrap check: all required resources are present and compatible.'
  else
    echo 'Bootstrap check: one or more resources are missing or incompatible.' >&2
  fi
fi
exit "$STATUS"
