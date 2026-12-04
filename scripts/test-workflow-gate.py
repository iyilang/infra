#!/usr/bin/env python3
"""Check workflow trust boundaries without cloud credentials or extra packages."""
from pathlib import Path
import re

workflow = Path(".github/workflows/terraform.yml").read_text(encoding="utf-8")
deploy = Path("scripts/deploy.sh").read_text(encoding="utf-8")


def job(name):
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)", workflow)
    if not match:
        raise SystemExit(f"{name} job is absent")
    return match.group(1)


def guard(body):
    match = re.search(r"(?m)^    if: \$\{\{ (.*?) \}\}$", body)
    if not match:
        raise SystemExit("job guard is absent")
    return match.group(1)


def require(condition, message):
    if not condition:
        raise SystemExit(message)


validate = job("validate")
plan = job("plan")
build = job("build")
apply = job("apply")
require(not re.search(r"(?m)^\s*(pull_request_target|workflow_dispatch):", workflow),
        "privileged PR or manual dispatch trigger is forbidden")
require(guard(plan) == "github.repository == 'iyilang/infra' && github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository",
        "plan must be restricted to same-repository pull requests in iyilang/infra")
require(guard(apply) == "github.repository == 'iyilang/infra' && github.event_name == 'push' && github.ref == 'refs/heads/main'",
        "apply must be restricted to pushes to main in iyilang/infra")

# The exact guard above must refuse fork repositories, PRs and non-main events.
for repo, event, ref, allowed in (
    ("iyilang/infra", "pull_request", "refs/heads/main", False),
    ("iyilang/infra", "pull_request", "refs/pull/1/merge", False),
    ("iyilang/infra", "workflow_dispatch", "refs/heads/main", False),
    ("iyilang/infra", "push", "refs/heads/feature", False),
    ("someone/infra", "push", "refs/heads/main", False),
    ("iyilang/infra", "push", "refs/heads/main", True),
):
    require((repo == "iyilang/infra" and event == "push" and ref == "refs/heads/main") == allowed,
            f"apply guard truth table failed for {repo} {event} {ref}")
for repo, event, head_repo, allowed in (
    ("iyilang/infra", "pull_request", "someone/infra", False),
    ("someone/infra", "pull_request", "someone/infra", False),
    ("iyilang/infra", "pull_request", "iyilang/infra", True),
    ("iyilang/infra", "push", "iyilang/infra", False),
):
    require((repo == "iyilang/infra" and event == "pull_request" and head_repo == repo) == allowed,
            f"plan guard truth table failed for {repo} {event} {head_repo}")

require("id-token: write" not in validate and "google-github-actions/auth" not in validate,
        "credential-free validation must not request a cloud identity")
require("id-token" not in build and "google-github-actions/auth" not in build,
        "image builds must not request a cloud identity")

BUILD_PERMISSIONS = {"contents": "read"}


def job_permissions(body):
    # The job's `permissions:` block parsed as a map; None when absent or duplicated.
    match = re.search(r"(?m)^    permissions:[ \t]*\n((?:^      [^\n]+\n)+)", body)
    if not match:
        return None
    perms = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.strip().partition(":")
        if not sep or key in perms:
            return None
        perms[key] = value.strip()
    return perms


require(job_permissions(build) == BUILD_PERMISSIONS,
        "image build must hold exactly the permissions {contents: read}")
# Inert negative fixtures: each must fail the same exact-map check.
require(job_permissions(build.replace("      contents: read\n", "      contents: read\n      issues: write\n", 1)) != BUILD_PERMISSIONS,
        "permission gate must reject an extra permission")
require(job_permissions(build.replace("      contents: read\n", "      contents: write\n", 1)) != BUILD_PERMISSIONS,
        "permission gate must reject a broadened permission")
require(job_permissions(build.replace("    permissions:\n      contents: read\n", "", 1)) != BUILD_PERMISSIONS,
        "permission gate must reject an absent permissions block")
def build_token_is_scoped(body, full_workflow):
    step = re.search(r"(?ms)^      - name: Build changed pinned images\n(.*?)(?=^      - |\Z)", body)
    checkout = re.search(r"(?ms)^      - uses: actions/checkout@[^\n]+\n(.*?)(?=^      - |\Z)", body)
    expected = "          IMAGE_BUILD_GITHUB_TOKEN: ${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && github.token || '' }}"
    prefix = full_workflow.split("\njobs:", 1)[0]
    workflow_env = re.findall(r"(?ms)^env:\n(.*?)(?=^[^ \n]|\Z)", prefix)
    if not step or not checkout or len(workflow_env) != 1:
        return False
    if workflow_env[0].strip() != "TF_IN_AUTOMATION: 'true'":
        return False
    if not re.search(r"(?m)^          persist-credentials: false$", checkout.group(1)):
        return False
    if re.findall(r"(?m)^[ \t]*env:[ \t]*$", body) != ["        env:"]:
        return False
    if expected not in step.group(1) or body.count(expected) != 1:
        return False
    env_block = re.search(r"(?ms)^        env:\n(.*?)(?=^        [A-Za-z_-]+:|\Z)", step.group(1))
    if not env_block or env_block.group(1).strip() != expected.strip():
        return False
    # No other context references or environment keys in the build step.
    without = body.replace(expected, "")
    return not re.search(r"(?i)github\s*(?:\.|\[)\s*['\"]?token|secrets\s*(?:\.|\[)|(?:^|\n)\s*[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)\s*:", without)


require(build_token_is_scoped(build, workflow), "build must receive only its step-scoped GitHub token")
require(not build_token_is_scoped(build.replace("IMAGE_BUILD_GITHUB_TOKEN: ${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && github.token || '' }}", "IMAGE_BUILD_GITHUB_TOKEN: ${{ github.token }}"), workflow),
        "build gate must reject the token without the push-to-main condition")
require(not build_token_is_scoped(build.replace("persist-credentials: false", "persist-credentials: true"), workflow),
        "build gate must reject persistent checkout credentials")
require(not build_token_is_scoped(build.replace("fetch-depth: 0", "fetch-depth: 0\n        env:\n          SECOND: ${{ secrets['EXTRA'] }}"), workflow),
        "build gate must reject credentials on another step")
require(not build_token_is_scoped(build, workflow.replace("TF_IN_AUTOMATION: 'true'", "TF_IN_AUTOMATION: 'true'\n  EXTRA: ${{ secrets['EXTRA'] }}")),
        "build gate must reject inherited workflow credentials")
require(not build_token_is_scoped(build.replace("IMAGE_BUILD_GITHUB_TOKEN:", "SECOND: ${{ secrets['EXTRA'] }}\n          IMAGE_BUILD_GITHUB_TOKEN:"), workflow),
        "build gate must reject a second credential on the build step")
require("scripts/images.py build" in build and "actions/upload-artifact@" in build,
        "image build must publish its artifact")
require("id-token: write" in plan and "pull-requests: write" in plan,
        "plan needs OIDC and pull request comment permissions")
require("google-github-actions/auth@" in plan and "service_account:" not in plan,
        "plan must authenticate directly through workload identity")
require("workload_identity_provider: ${{ vars.IYI_WIF_PROVIDER }}" in plan,
        "plan must use the shared provider")
require("service_account: ${{ vars.IYI_DEPLOYER_SERVICE_ACCOUNT }}" in apply,
        "apply must impersonate the deployer")
require("workload_identity_provider: ${{ vars.IYI_WIF_PROVIDER }}" in apply,
        "apply must use the shared provider")
require("IYI_APPLY_ENABLED" not in workflow, "main apply must not silently skip")
require("terraform_wrapper: false" in plan and "terraform_wrapper: false" in apply,
        "Terraform wrapper must be disabled")
require('-chdir=terraform plan -input=false -lock=false' in plan,
        "plan must use the read-only state path without a lock")

# Every captured Terraform failure must print only its sanitized diagnostic.
def checked_failure_logs(body, expected):
    branches = re.findall(
        r'(?ms)^[ \t]*if ! terraform -chdir=terraform (init|validate|plan|show|apply) '
        r'[^\n]*>"\$RUNNER_TEMP/iyi-(init|validate|plan|show|apply)\.log"[^\n]*; then\n'
        r'(.*?)(?=^[ \t]*fi[ \t]*$)', body)
    return (len(branches) == len(expected) and {name for name, _, _ in branches} == set(expected) and
            all(name == log and f'python3 scripts/print-sanitized-log.py "$RUNNER_TEMP/iyi-{log}.log"' in branch
                and "exit 1" in branch for name, log, branch in branches))


require(checked_failure_logs(plan, ("init", "validate", "plan", "show")),
        "every PR Terraform failure must print its sanitized diagnostic and fail")
require(checked_failure_logs(apply, ("init", "validate", "plan", "show", "apply")),
        "every apply Terraform failure must print its sanitized diagnostic and fail")
require(not checked_failure_logs(plan.replace(
    'python3 scripts/print-sanitized-log.py "$RUNNER_TEMP/iyi-init.log"', "true", 1),
    ("init", "validate", "plan", "show")), "failure-log guard must detect a missing sanitizer")
require(not re.search(r'\b(?:cat|head|tail|tee|less)\b[^\n]*\$RUNNER_TEMP/iyi-(?:init|validate|plan|show|apply)\.log', workflow),
        "raw Terraform diagnostic files must not be printed")
require(not re.search(r'\b(?:cat|head|tail|tee|less)\b[^\n]*\$RUNNER_TEMP/iyi(?:-plan\.json|\.tfplan)', workflow),
        "saved plans and JSON plans must not be printed")
require("TF_LOG" not in workflow, "Terraform debug logging may expose credentials")
require("python3 scripts/test-sanitized-log.py" in validate and "python3 scripts/test-terraform-state.py" in validate,
        "credential-free validation must exercise log redaction and state preflight")
require("python3 scripts/test-check-docs.py" in validate,
        "credential-free validation must exercise the docs page check")
require("python3 scripts/check-terraform-state.py" in plan and
        "IYI_STATE_TOKEN: ${{ steps.preinit_auth.outputs.auth_token }}" in plan,
        "PR state preflight must use the existing direct-WIF identity")
for body in (plan, apply):
    require('IYI_WIF_PROVIDER is missing' in body,
            "missing provider must fail explicitly")
    require('terraform -chdir=terraform show -json' in body and '\"$RUNNER_TEMP/iyi-plan.json\"' in body,
            "plan JSON must stay in RUNNER_TEMP")
    require('python3 scripts/check-plan.py \"$RUNNER_TEMP/iyi-plan.json\"' in body,
            "saved plan must pass the policy gate")
    for block in re.findall(r"(?ms)^        run: \|\n(.*?)(?=^      - |\Z)", body):
        require("${{" not in block, "workflow expressions must not be interpolated into shell code")
require("gh api --method POST" in plan and 'body=\"$message\"' in plan,
        "plan must post a quoted verdict comment")
require("gcloud " not in plan, "PR plan must not run gcloud commands")
require('python3 scripts/check-try-recovery-live.py "$RUNNER_TEMP/iyi-plan.json" --advisory' in plan,
        "PR plan must report a missing recovery grant without blocking review")
require('IYI_BILLING_ACCOUNT' not in workflow and 'TF_VAR_billing_account' not in workflow,
        "CI must not receive the billing account identifier")

action_lines = re.findall(r"(?m)^\s*- uses: ([^\n]+)$", workflow)
require(action_lines, "workflow has no actions")
for action in action_lines:
    require(re.fullmatch(r"[^@\s]+@[0-9a-f]{40} # v[0-9]+", action) is not None,
            f"action is not pinned to a commit with a version comment: {action}")
require("scripts/images.py plan" in plan and "scripts/images.py plan" in apply,
        "both plan and apply must use pinned images")
require("IYI_SERVICE_IMAGES" not in workflow, "legacy image variable must be absent")
require("docker load" in apply and "value(image_summary.digest)" in apply,
        "apply must load images and resolve immutable digests")

key_step = re.search(r"(?ms)^      - name: Ensure staging signing key exists\n(.*?)(?=^      - |\Z)", apply)
require(key_step is not None, "staging signing key initialization is absent")
key_step = key_step.group(1)
require("genpkey" not in plan and "genpkey" not in validate,
        "staging key generation must run only in the guarded apply job")
require("set -o pipefail" in key_step and "secret=iyi-sum-staging-signing-key" in key_step,
        "key initialization must use pipefail and the staging secret")
require('if ! enabled=$(gcloud secrets versions list "$secret"' in key_step and
        "--filter='state=ENABLED'" in key_step and 'if [[ -n "$enabled" ]]' in key_step,
        "key initialization must check enabled versions and fail on list errors")
key_operations = (
    '["openssl", "genpkey", "-algorithm", "ED25519"]',
    '["openssl", "pkey", "-check", "-noout"]',
    '["gcloud", "secrets", "versions", "add", "iyi-sum-staging-signing-key"',
)
key_positions = [key_step.find(operation) for operation in key_operations]
require(all(position >= 0 for position in key_positions) and key_positions == sorted(key_positions),
        "key generation and validation must precede the Secret Manager write")
require("key = subprocess.run(" in key_step and "stdout=subprocess.PIPE" in key_step and
        key_step.count("check=True") == 3 and key_step.count("input=key") == 2 and
        "stderr=subprocess.DEVNULL" in key_step and '"--data-file=-"' in key_step and
        "tee " not in key_step and "set -x" not in key_step,
        "validated key bytes must stay in memory and pass to Secret Manager over stdin")
require('gcloud_env["CLOUDSDK_CORE_DISABLE_FILE_LOGGING"] = "true"' in key_step and
        'gcloud_env["CLOUDSDK_CORE_LOG_HTTP"] = "false"' in key_step and
        key_step.find("env=gcloud_env") > key_positions[2],
        "gcloud secret upload must disable file and HTTP logging")

ordered = (
    "google-github-actions/auth@",
    "google-github-actions/setup-gcloud@",
    "gcloud secrets versions list",
    "docker load",
    "gcloud artifacts docker images describe",
    "docker push",
    "terraform -chdir=terraform plan",
    "python3 scripts/check-plan.py",
    "terraform -chdir=terraform apply",
    "bash scripts/deploy.sh",
    "bash scripts/set-hosting-retention.sh",
)
positions = [apply.find(phrase) for phrase in ordered]
require(all(position >= 0 for position in positions) and positions == sorted(positions),
        "apply must push the probe image, gate and apply Terraform, then deploy Hosting and retention")
require("firebase-tools@15.36.0" in deploy and "hosting:sites:list" in deploy,
        "Hosting deployment must use the pinned CLI and check site existence")
require("GITHUB_REPOSITORY" in deploy and "iyilang/infra" in deploy and
        "GITHUB_EVENT_NAME" in deploy and "refs/heads/main" in deploy,
        "Hosting script must refuse forks and non-main or non-push execution")
for required in ("iyi-probe-public", "probe/firebase.json", "hosting/packs.firebase.json",
                 "hosting/newsletter.firebase.json", "hosting/proxy.firebase.json", "hosting/sum.firebase.json", "noindex"):
    require(required in deploy, f"Hosting deployment is missing {required}")
proof_order = (
    "bash scripts/try-quarantine.sh",
    "terraform -chdir=terraform plan",
    "terraform -chdir=terraform apply",
    "bash scripts/try-private-proof.sh",
    "bash scripts/deploy.sh",
)
proof_positions = [apply.find(phrase) for phrase in proof_order]
require(all(position >= 0 for position in proof_positions) and proof_positions == sorted(proof_positions),
        "Try must be quarantined, privately deployed and proven before other Hosting deploys")
require("deploy/try-guides.json" in workflow and "id: public_gate" in apply and
        "steps.public_gate.outputs.public == 'true'" in apply,
        "the public release must be gated by the committed public flag")
open_step = apply.find("bash scripts/try-public.sh open")
smoke_step = apply.find("bash scripts/try-public.sh smoke")
newsletter_step = apply.find("python3 scripts/provision-newsletter-db.py\n")
containment_step = apply.find("      - name: Close Try after failed or cancelled release")
require(0 < newsletter_step < open_step < smoke_step < containment_step,
        "anonymous access must open only after every other apply step and before containment")
require("IYI_TRY_PROOF_TOKEN:" in apply and "IYI_GUIDES_PROOF_TOKEN:" in apply,
        "private preview proof must use scoped service identities")
require("hosting/try-public.firebase.json" in deploy and "hosting/guides.firebase.json" in deploy and
        "hosting/try.firebase.json" not in deploy and "IYI_TRY_PUBLIC" in deploy,
        "live Try and Guides Hosting must ship only behind the public gate, with Try's root redirect")
recovery_preflight = apply.find('python3 scripts/check-try-recovery-live.py "$RUNNER_TEMP/iyi-plan.json"')
require(apply.find('python3 scripts/check-plan.py "$RUNNER_TEMP/iyi-plan.json"') < recovery_preflight <
        apply.find("terraform -chdir=terraform apply"),
        "live runner recovery preflight must follow the policy and precede apply")
containment = re.search(r"(?ms)^      - name: Close Try after failed or cancelled release\n(.*?)(?=^      - |\Z)", apply)
require(containment is not None and
        "if: ${{ always() && (failure() || cancelled()) && env.TF_VAR_try_accounts_ready == 'true' }}" in containment.group(1),
        "final containment must cover failed and cancelled runs")
require(apply.rfind("      - name: Close Try after failed or cancelled release") >
        apply.rfind("      - name: Provision newsletter database credential") and
        not re.search(r"(?m)^      - (?:name|uses):", apply[containment.end():]),
        "containment must be the final apply step")
print("Workflow guards reject fork and non-main applies and isolate PR plans from the deployer.")
