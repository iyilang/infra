#!/usr/bin/env python3
"""Check workflow trust boundaries without cloud credentials or extra packages."""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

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

def step(body, name):
    matches = re.findall(
        rf"(?ms)^      - name: {re.escape(name)}\n(.*?)(?=^      - (?:name|uses):|\Z)", body
    )
    return matches[0] if len(matches) == 1 else ""


def public_release_contract(body):
    gate = step(body, "Read the Try and Guides public gate")
    opened = step(body, "Open Try and Guides to anonymous callers")
    smoked = step(body, "Smoke anonymous Try and Guides")
    expected_if = "if: ${{ success() && steps.public_gate.outputs.public == 'true' }}"
    reads = re.findall(r"(?m)^\s*public=\$\(jq -r '\.public' ([^)]+)\)$", gate)
    schema = "jq -e 'keys == [\"public\"] and (.public | type == \"boolean\")' deploy/try-guides.json"
    names = (
        "Resolve pinned image digests",
        "Close Try and Guides to anonymous callers before deploy",
        "Apply checked plan",
        "Prove private Try previews",
        "Deploy Hosting",
        "Run configured ingestion jobs",
        "Smoke deployed services",
        "Limit retained Hosting versions",
        "Provision newsletter database credential",
        "Open Try and Guides to anonymous callers",
        "Smoke anonymous Try and Guides",
        "Close Try after failed or cancelled release",
    )
    positions = [body.find(f"      - name: {name}\n") for name in names]
    return (
        "id: public_gate" in gate and schema in gate and reads == ["deploy/try-guides.json"] and
        'TF_VAR_custom_domains_enabled' in gate and 'deploy/custom-domains.json' in gate and
        'bash scripts/public-bases.sh)' in gate and 'bash scripts/public-bases.sh active' in gate and
        "stoop run --allow-network -- terraform -chdir=terraform test" in validate and "stoop run -- python3 scripts/test-public-bases.py" in validate and
        "scripts/public-bases.sh" in validate and
        expected_if in opened and expected_if in smoked and
        "IYI_TRY_PUBLIC: ${{ steps.public_gate.outputs.public }}" in opened and
        "IYI_TRY_PUBLIC: ${{ steps.public_gate.outputs.public }}" in smoked and
        "run: bash scripts/try-public.sh open" in opened and
        "run: bash scripts/try-public.sh smoke" in smoked and
        all(position >= 0 for position in positions) and positions == sorted(positions)
    )


validate = job("validate")
plan = job("plan")
build = job("build")
apply = job("apply")

def validation_stoop_contract(body):
    action = ("      - uses: jwaldrip/stoop@283a11f4239a37a1ed1336e71d19e3a6e6c236f6 # v0.5.1\n"
              "        with:\n          scope: validate\n")
    script = step(body, "Validate without cloud credentials")
    if body.count(action) != 1 or not script or body.index(action) > body.index("      - name: Validate without cloud credentials\n"):
        return False
    commands = [line.strip() for line in script.splitlines()
                if line.startswith("          ") and not line.lstrip().startswith("#")]
    return commands == [
        "stoop run -- terraform -chdir=terraform fmt -check -diff -recursive",
        "terraform -chdir=terraform init -backend=false -input=false",
        "stoop run --allow-network -- terraform -chdir=terraform test",
        "stoop run --allow-network -- terraform -chdir=terraform validate",
        "stoop run --allow-network -- python3 scripts/test-docs-plan.py",
        *[f"stoop run -- python3 scripts/{name}" for name in (
            "test-plan-gate.py", "test-images.py", "test-check-docs.py",
            "test-catalog-guard.py", "test-workflow-gate.py",
            "check-bootstrap-gcloud-help.py", "test-bootstrap-check.py",
            "test-sanitized-log.py", "test-public-bases.py", "test-try-readiness.py",
            "test-try-private-proof.py", "test-docs-private-proof.py", "test-docs-gate.py",
            "test-try-quarantine.py", "test-try-public.py",
            "test-try-preview.py", "test-try-smoke.py", "test-try-probes.py",
            "test-try-recovery-live.py", "test-runner-recovery-bootstrap.py",
            "test-terraform-state.py", "test-newsletter-credential.py",
            "test-try-rollout.py", "test-measure-try-platform.py", "test-try-recover.py",
        )],
        "stoop run -- shellcheck bootstrap/bootstrap.sh scripts/deploy.sh scripts/set-hosting-retention.sh scripts/main-tip.sh scripts/public-bases.sh scripts/try-public.sh scripts/try-quarantine.sh scripts/docs-private-proof.sh scripts/try-recover.sh",
    ]


require(validation_stoop_contract(validate), "validate must wrap every check with the pinned stoop action")
require(workflow.count("jwaldrip/stoop@") == 1, "stoop must only be installed in credential-free validation")
require(not validation_stoop_contract(validate.replace(
    "stoop run -- python3 scripts/test-images.py", "python3 scripts/test-images.py", 1)),
    "stoop gate must reject an unwrapped validation check")
require(not validation_stoop_contract(validate.replace("scope: validate", "scope: other", 1)),
        "stoop gate must reject a different proof scope")
require(not validation_stoop_contract(validate.replace(
    "terraform -chdir=terraform init -backend=false -input=false",
    "stoop run -- terraform -chdir=terraform init -backend=false -input=false", 1)),
    "stoop gate must reject skipping provider initialization")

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
require("stoop run -- python3 scripts/test-sanitized-log.py" in validate and "stoop run -- python3 scripts/test-terraform-state.py" in validate,
        "credential-free validation must exercise log redaction and state preflight")
require("stoop run -- python3 scripts/test-check-docs.py" in validate,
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
    require(re.fullmatch(r"[^@\s]+@[0-9a-f]{40} # v[0-9]+", action) is not None or
            action == "jwaldrip/stoop@283a11f4239a37a1ed1336e71d19e3a6e6c236f6 # v0.5.1",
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
require(public_release_contract(apply), "public gate, success conditions, or proof order is unsafe")

def token_argv_safe(body):
    run_lines, in_run = [], False
    for line in body.splitlines():
        if line.startswith("        run:"):
            in_run = line.endswith("|")
            run_lines.append(line)
        elif in_run and line.startswith("          "):
            run_lines.append(line)
        else:
            in_run = False
    commands = "\n".join(run_lines)
    return not any(token in commands for token in (
        "IYI_MEASURE_TAG_TOKEN", "IYI_MEASURE_SERVICE_TOKEN", ".outputs.id_token"))


def token_argv_replay(body):
    proof = step(body, "Measure Try proof audiences")
    match = re.search(r"(?m)^        run: (.+)$", proof)
    if not match:
        return False
    with tempfile.TemporaryDirectory() as directory:
        executable = Path(directory) / "python3"
        executable.write_text('#!/bin/bash\nfor arg in "$@"; do [[ "$arg" != *sensitive-canary* ]] || exit 19; done\n', encoding="utf-8")
        executable.chmod(0o755)
        env = os.environ | {"PATH": directory + ":" + os.environ["PATH"],
                            "IYI_MEASURE_TAG_TOKEN": "tag-sensitive-canary",
                            "IYI_MEASURE_SERVICE_TOKEN": "service-sensitive-canary"}
        result = subprocess.run(["bash", "-e", "-c", match.group(1)], env=env, capture_output=True, text=True)
        return result.returncode == 0


def measurement_contract(body, measurement):
    apply_names = ("Pin Try platform probes", "Create and check plan", "Perturb Try platform probes",
                   "Apply checked plan", "Open Try and Guides to anonymous callers")
    positions = [body.find(f"      - name: {name}\n") for name in apply_names]
    if any(position < 0 for position in positions) or positions != sorted(positions):
        return False
    pin, perturb = (step(body, name) for name in ("Pin Try platform probes", "Perturb Try platform probes"))
    names = ("Observe and restore Try platform probes", "Measure internal probe", "Measure public probe",
             "Prepare private proof measurement", "Mint tag audience measurement token",
             "Mint service audience measurement token", "Measure Try proof audiences",
             "Prepare Try platform measurement artifact", "Upload Try platform measurements",
             "Restore Try platform probes")
    positions = [measurement.find(f"      - name: {name}\n") for name in names]
    if any(position < 0 for position in positions) or positions != sorted(positions):
        return False
    observe, internal, public, prepare, tag_auth, service_auth, proof, report, upload, restore = (
        step(measurement, name) for name in names)
    return all((
        body.count("scripts/measure-try-platform.py") == 2,
        "if: ${{ hashFiles('deploy/try-measure.json') != '' }}" in pin,
        "steps.measure_pin.outputs.run == 'true'" in perturb and "steps.measure_pin.outcome == 'success'" in perturb,
        all("continue-on-error: true" in part and "timeout-minutes: 2" in part for part in (pin, perturb)),
        "id: measure_reopen" in step(body, "Open Try and Guides to anonymous callers"),
        "needs: [apply]" in measurement and "needs.apply.outputs.measure_run == 'true'" in measurement,
        "timeout-minutes: 20" in measurement,
        "needs.apply.result == 'success' && needs.apply.outputs.measure_reopen == 'success'" in measurement,
        "needs.apply.outputs.measure_pin_outcome == 'success'" in measurement,
        "needs.apply.result == 'success' && 'iyi-terraform-apply' || format('iyi-measure-cleanup-{0}', github.run_id)" in measurement,
        "id-token: write" in measurement,
        "python3 scripts/measure-try-platform.py observe" in observe and
        "python3 scripts/measure-try-platform.py restore" in observe and "if: ${{ always() }}" in observe,
        all("env.IYI_MEASURE_EXPECT_RESULTS == 'true'" in part and "always()" in part
            for part in (internal, public, prepare, tag_auth, service_auth, proof)),
        all("continue-on-error: true" in part for part in
            (observe, internal, public, prepare, tag_auth, service_auth, proof, report, upload)),
        "id_token_audience: ${{ steps.measure_prepare.outputs.tag }}" in tag_auth,
        "id_token_audience: ${{ steps.measure_prepare.outputs.service }}" in service_auth,
        "IYI_MEASURE_TAG_TOKEN: ${{ steps.measure_tag_auth.outputs.id_token }}" in proof,
        "IYI_MEASURE_SERVICE_TOKEN: ${{ steps.measure_service_auth.outputs.id_token }}" in proof,
        "path: ${{ runner.temp }}/iyi-try-measure-results.json" in upload,
        all(f"steps.{name}.outcome" in restore for name in
            ("measure_observe", "measure_internal", "measure_public", "measure_prepare",
             "measure_tag_auth", "measure_service_auth", "measure_proof", "measure_report", "measure_upload")),
        all(name in restore for name in ("needs.apply.outputs.measure_pin_outcome",
                                         "needs.apply.outputs.measure_perturb_outcome")),
        "if: ${{ always() }}" in restore and "continue-on-error: true" not in restore,
        measurement.rstrip().endswith("run: python3 scripts/measure-try-platform.py finish"),
        token_argv_safe(measurement),
    ))


measurement = job("measure")
require(measurement_contract(apply, measurement), "measurement must be bounded, isolated, gated, and restored")
for target, old, new in (
    ("apply", "hashFiles('deploy/try-measure.json') != ''", "true"),
    ("apply", "steps.measure_pin.outcome == 'success'", "true"),
    ("apply", "timeout-minutes: 2", "timeout-minutes: 30"),
    ("measure", "timeout-minutes: 20", "timeout-minutes: 90"),
    ("measure", "needs.apply.outputs.measure_run == 'true'", "true"),
    ("measure", "id_token_audience: ${{ steps.measure_prepare.outputs.tag }}", "id_token_audience: wrong"),
    ("measure", "internal:${{ steps.measure_internal.outcome }}", "internal:success"),
    ("measure", "if: ${{ always() }}\n        env:\n          IYI_MEASURE_STEP_OUTCOMES:",
     "if: ${{ success() }}\n        env:\n          IYI_MEASURE_STEP_OUTCOMES:"),
    ("measure", "run: python3 scripts/measure-try-platform.py measure\n",
     'run: python3 scripts/measure-try-platform.py measure "$IYI_MEASURE_TAG_TOKEN"\n'),
):
    original = apply if target == "apply" else measurement
    mutant = original.replace(old, new, 1)
    require(mutant != original and not measurement_contract(mutant if target == "apply" else apply,
                                                            mutant if target == "measure" else measurement),
            f"measurement workflow must reject {old}")
token_mutant = measurement.replace("run: python3 scripts/measure-try-platform.py measure\n",
                                   'run: python3 scripts/measure-try-platform.py measure "$IYI_MEASURE_TAG_TOKEN"\n', 1)
require(token_argv_replay(measurement) and not token_argv_replay(token_mutant),
        "workflow replay must reject a token expanded into process arguments")

# Exercise the actual workflow step with both valid gate states and bad inputs.
gate_step = step(apply, "Read the Try and Guides public gate")
gate_lines = gate_step.splitlines()
run_at = gate_lines.index("        run: |")
gate_script = "\n".join(line[10:] if line.startswith("          ") else line
                        for line in gate_lines[run_at + 1:]) + "\n"
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / "deploy").mkdir()
    (root / "scripts").mkdir()
    (root / "bin").mkdir()
    (root / "scripts/public-bases.sh").write_text(Path("scripts/public-bases.sh").read_text(encoding="utf-8"), encoding="utf-8")
    fake = root / "bin/fake"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
cmd, args = Path(sys.argv[0]).name, sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as f: f.write(json.dumps([cmd, *args]) + "\\n")
if cmd == "timeout": os.execvp(args[1], args[1:])
if cmd == "gcloud": print("fake-access-token"); sys.exit(0)
if cmd == "curl":
    if "Authorization: Bearer fake-access-token" not in sys.stdin.read(): sys.exit(2)
    if os.environ.get("FAKE_API_FAIL") == "true": sys.exit(22)
    parts = urlsplit(args[-1]).path.split("/")
    print(json.dumps({"name": "projects/iyi-lang/sites/" + parts[5] + "/customDomains/" + parts[7],
                      "ownershipState": os.environ.get("FAKE_OWNERSHIP", "OWNERSHIP_ACTIVE"),
                      "hostState": "HOST_ACTIVE", "cert": {"state": "CERT_ACTIVE"}}))
    sys.exit(0)
sys.exit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    for name in ("timeout", "gcloud", "curl"):
        (root / "bin" / name).symlink_to(fake)
    output, calls = root / "output", root / "calls"
    env = os.environ | {
        "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
        "CALLS": str(calls), "GITHUB_OUTPUT": str(output), "TF_VAR_try_accounts_ready": "true",
        "TF_VAR_custom_domains_enabled": "false", "TF_VAR_public_base_urls": "{}",
    }
    domains = root / "deploy/custom-domains.json"
    pair = json.dumps({"iyi-guides": "https://guides.iyi.dev", "iyi-try": "https://try.iyi.dev"})

    def gate(value, *, overrides=None, script=gate_script, selection=None, unset_bases=False):
        (root / "deploy/try-guides.json").write_text(json.dumps(value), encoding="utf-8")
        if selection is None:
            domains.unlink(missing_ok=True)
        else:
            domains.write_text(json.dumps(selection), encoding="utf-8")
        output.write_text("", encoding="utf-8")
        calls.write_text("", encoding="utf-8")
        case_env = env | (overrides or {})
        if unset_bases:
            case_env.pop("TF_VAR_public_base_urls", None)
        result = subprocess.run(["bash", "-e", "-c", script], cwd=root, env=case_env,
                                capture_output=True, text=True)
        return result, output.read_text(encoding="utf-8").strip(), calls.read_text(encoding="utf-8")

    for value, expected, success in (
        ({"public": False}, "public=false", True), ({"public": True}, "public=true", True),
        ({"public": "true"}, "", False), ({"public": True, "extra": 1}, "", False), ({}, "", False),
    ):
        result, written, log = gate(value)
        require((result.returncode == 0) == success and (not success or written == expected) and not log,
                f"gate rejected or accepted the wrong value: {value}: {result.stderr}")
    result, written, log = gate({"public": True}, unset_bases=True)
    require(result.returncode == 0 and written == "public=true" and not log, "unset bases must use Hosting defaults")
    for bad in ('{\"iyi-guides\":\"https://guides.iyi.dev\"}', 'null', '{} {}'):
        result, _, _ = gate({"public": True}, overrides={"TF_VAR_public_base_urls": bad})
        require(result.returncode != 0, "malformed or incomplete bases must be rejected")

    selected = {"sites": ["iyi-guides", "iyi-try"]}
    custom = {"TF_VAR_public_base_urls": pair}
    result, written, log = gate({"public": True}, overrides=custom, selection=selected)
    require(result.returncode == 0 and written == "public=true" and log.count('\"curl\"') == 2,
            f"selected active custom domains must pass: {result.stderr}")
    result, _, _ = gate({"public": True}, overrides=custom | {"TF_VAR_custom_domains_enabled": "true"})
    require(result.returncode == 0, "legacy domain selection must also permit active custom domains")
    for selection in (None, {"sites": ["iyi-guides"]}, {"sites": []}, {"sites": "iyi-guides"}, {}):
        result, _, log = gate({"public": True}, overrides=custom, selection=selection)
        require(result.returncode != 0 and not log, f"incomplete custom selection must fail before API calls: {selection}")
    for condition in ({"FAKE_OWNERSHIP": "OWNERSHIP_MISSING"}, {"FAKE_API_FAIL": "true"}):
        result, _, _ = gate({"public": True}, overrides=custom | condition, selection=selected)
        require(result.returncode != 0, f"inactive or unreadable custom domain must fail: {condition}")

    for old, replacement, overrides, selection in (
        ("bash scripts/public-bases.sh active", "true", custom | {"FAKE_OWNERSHIP": "OWNERSHIP_MISSING"}, selected),
        ('if [[ "$base_mode" == custom ]]; then', "if false; then", custom, None),
    ):
        mutant = gate_script.replace(old, replacement)
        require(mutant != gate_script, "gate mutation must alter the script")
        real, _, _ = gate({"public": True}, overrides=overrides, selection=selection)
        broken, _, _ = gate({"public": True}, overrides=overrides, selection=selection, script=mutant)
        require(real.returncode != 0 and broken.returncode == 0, f"gate mutation escaped: {old}")
        print(f"mutation detected: {old}")
    bad_selector = gate_script.replace("deploy/custom-domains.json", "deploy/other-domains.json")
    require(bad_selector != gate_script, "selector mutation must change the script")
    result, _, _ = gate({"public": True}, overrides=custom, selection=selected, script=bad_selector)
    require(result.returncode != 0, "the gate must refuse when its expected selection file is absent")
    print("mutation refused: gate reads a different domain selection")
    result, _, log = gate({"public": False}, overrides=custom | {"FAKE_OWNERSHIP": "OWNERSHIP_MISSING"}, selection=selected)
    require(result.returncode != 0 and log.count('"curl"') >= 1,
            "a closed gate must still refuse an inactive custom origin before Terraform")
    result, written, log = gate({"public": False}, overrides=custom, selection=selected)
    require(result.returncode == 0 and written == "public=false" and log.count('"curl"') == 2,
            f"a closed gate with active custom origins must pass: {result.stderr}")
    result, _, log = gate({"public": False}, overrides=custom, selection=None)
    require(result.returncode != 0 and not log,
            "a closed gate must refuse incomplete custom selection before any API call")
    closed_mutant = gate_script.replace('if [[ "$base_mode" == custom ]]; then',
                                        'if [[ "$base_mode" == custom && "$public" == true ]]; then')
    require(closed_mutant != gate_script, "closed-gate mutation must alter the script")
    real, _, _ = gate({"public": False}, overrides=custom | {"FAKE_OWNERSHIP": "OWNERSHIP_MISSING"}, selection=selected)
    broken, _, _ = gate({"public": False}, overrides=custom | {"FAKE_OWNERSHIP": "OWNERSHIP_MISSING"},
                        selection=selected, script=closed_mutant)
    require(real.returncode != 0 and broken.returncode == 0,
            "the readiness check must run whatever the public gate says")
    print("mutation detected: custom readiness check gated on public=true")
    apply_order = (apply.find("      - name: Read the Try and Guides public gate\n"),
                   apply.find("      - name: Create and check plan\n"),
                   apply.find("      - name: Apply checked plan\n"))
    require(all(position >= 0 for position in apply_order) and list(apply_order) == sorted(apply_order),
            "the custom-origin readiness check must run before Terraform planning and apply")
    print("closed gate still checks custom origins before Terraform")
    print("public gate accepts default hosts and requires selected, active custom domains")

gate_read = "public=$(jq -r '.public' deploy/try-guides.json)"
bad_gate = apply.replace(gate_read, "public=$(jq -r '.public' deploy/other.json)", 1)
require(bad_gate != apply and not public_release_contract(bad_gate),
        "a gate that validates one file and reads another must be refused")
print("mutation refused: gate reads a different file")

safe_if = "if: ${{ success() && steps.public_gate.outputs.public == 'true' }}"
bad_condition = apply.replace(safe_if, "if: ${{ always() && steps.public_gate.outputs.public == 'true' }}", 1)
require(bad_condition != apply and not public_release_contract(bad_condition),
        "an open step that can run after failure must be refused")
print("mutation refused: open runs after failed proof")

deployed_smoke = re.search(r"(?ms)^      - name: Smoke deployed services\n.*?(?=^      - (?:name|uses):|\Z)", apply)
require(deployed_smoke is not None, "deployed smoke step is absent")
without_smoke = apply[:deployed_smoke.start()] + apply[deployed_smoke.end():]
open_block = re.search(r"(?ms)^      - name: Open Try and Guides to anonymous callers\n.*?(?=^      - (?:name|uses):|\Z)", without_smoke)
require(open_block is not None, "open step is absent")
bad_order = without_smoke[:open_block.end()] + deployed_smoke.group(0) + without_smoke[open_block.end():]
require(not public_release_contract(bad_order), "deployed smoke after the grant must be refused")
print("mutation refused: deployed smoke follows the grant")

admit = step(apply, "Admit only the current main revision")
require("id: admit" in admit and 'bash scripts/main-tip.sh --require "$GITHUB_SHA"' in admit and
        apply.find("      - name: Admit only the current main revision") <
        apply.find("      - uses: google-github-actions/auth@"),
        "the current main revision must be admitted before cloud authentication")
for name in ("Close Try and Guides to anonymous callers before deploy", "Apply checked plan", "Deploy Hosting"):
    require('bash scripts/main-tip.sh --require "$GITHUB_SHA"' in step(apply, name),
            f"{name} must recheck the main tip before it changes public access")
require("GH_TOKEN: ${{ github.token }}" in step(apply, "Open Try and Guides to anonymous callers"),
        "the grant step must be able to recheck main")

recover = job("recover-failed-apply")
recovery_guard = ("always() && github.repository == 'iyilang/infra' && github.event_name == 'push' && "
                  "github.ref == 'refs/heads/main' && (needs.validate.result != 'success' || "
                  "needs.build.result != 'success' || needs.apply.result != 'success')")


def recovery_contract(body):
    return (
        guard(body) == recovery_guard and "needs: [validate, build, apply]" in body and
        "group: iyi-terraform-apply" in body and "queue: max" in body and
        "cancel-in-progress: false" in body and "TF_VAR_try_accounts_ready: 'true'" in body and
        job_permissions(body) == {"contents": "read", "id-token": "write"} and
        "bash scripts/try-quarantine.sh" in step(body, "Close Try and Guides after failed apply") and
        'bash scripts/main-tip.sh --require "$GITHUB_SHA"' in step(body, "Admit only current main recovery") and
        'bash scripts/main-tip.sh --require "$GITHUB_SHA"' in step(body, "Close Try and Guides after failed apply") and
        body.find("      - name: Admit only current main recovery") <
        body.find("      - uses: google-github-actions/auth@") <
        body.find("      - name: Close Try and Guides after failed apply")
    )


queue = "concurrency:\n      group: iyi-terraform-apply\n      cancel-in-progress: false\n      queue: max"
require(recovery_contract(recover) and queue in apply and queue in recover,
        "failed main runs must close on an independent runner serialized with apply")


def recovery_runs(body, validate_result, build_result, apply_result):
    expression = guard(body)
    values = {
        "always()": True, "github.repository": "iyilang/infra", "github.event_name": "push",
        "github.ref": "refs/heads/main", "needs.validate.result": validate_result,
        "needs.build.result": build_result, "needs.apply.result": apply_result, "false": False,
    }
    for name, value in values.items():
        expression = expression.replace(name, repr(value))
    expression = expression.replace("&&", "and").replace("||", "or")

    def interpret(node):
        if isinstance(node, ast.Expression):
            return interpret(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (bool, str)):
            return node.value
        if isinstance(node, ast.BoolOp):
            values = [interpret(item) for item in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            if isinstance(node.op, ast.Or):
                return any(values)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            left, right = interpret(node.left), interpret(node.comparators[0])
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            if isinstance(node.ops[0], ast.NotEq):
                return left != right
        raise ValueError("unsupported workflow condition")

    return interpret(ast.parse(expression, mode="eval"))


for results, expected in (
    (("success", "success", "success"), False),
    (("failure", "success", "skipped"), True),
    (("success", "failure", "skipped"), True),
    (("success", "success", "failure"), True),
    (("success", "success", "cancelled"), True),
):
    require(recovery_runs(recover, *results) == expected, f"incorrect recovery decision for {results}")
for dependency, results in (
    ("validate", ("failure", "success", "success")),
    ("build", ("success", "failure", "success")),
    ("apply", ("success", "success", "failure")),
):
    mutant = recover.replace(f"needs.{dependency}.result != 'success'", "false", 1)
    require(mutant != recover and not recovery_contract(mutant) and not recovery_runs(mutant, *results),
            f"recovery must detect a failed {dependency} job")
    print(f"mutation refused: recovery ignores failed {dependency}")
require("IYI_TRY_PROOF_TOKEN:" in apply and "IYI_GUIDES_PROOF_TOKEN:" in apply,
        "private preview proof must use scoped service identities")
require("hosting/try-public.firebase.json" in deploy and "hosting/guides.firebase.json" in deploy and
        "hosting/try.firebase.json" not in deploy and "IYI_TRY_PUBLIC" in deploy,
        "live Try and Guides Hosting must ship only behind the public gate, with Try's root redirect")
recovery_preflight = apply.find('python3 scripts/check-try-recovery-live.py "$RUNNER_TEMP/iyi-plan.json"')
require(apply.find('python3 scripts/check-plan.py "$RUNNER_TEMP/iyi-plan.json"') < recovery_preflight <
        apply.find("terraform -chdir=terraform apply"),
        "live runner recovery preflight must follow the policy and precede apply")
containment_if = ("if: ${{ always() && (failure() || cancelled()) && "
                  "steps.admit.outcome == 'success' && env.TF_VAR_try_accounts_ready == 'true' }}")


def containment_contract(body):
    auth = re.findall(r"(?ms)^      - uses: google-github-actions/auth@.*?(?=^      - (?:name|uses):|\Z)", body)
    close = step(body, "Close Try after failed or cancelled release")
    return bool(auth and containment_if in auth[-1] and containment_if in close and
                "run: bash scripts/try-quarantine.sh" in close and
                body.rstrip().endswith("run: bash scripts/try-quarantine.sh"))


require(containment_contract(apply), "final authentication and containment must cover failed and cancelled runs")
weakened = apply.replace(containment_if, "if: ${{ always() }}", 1)
require(weakened != apply and not containment_contract(weakened),
        "containment authentication must reject a weakened condition")
print("mutation refused: containment authentication bypasses admission")
print("Workflow guards reject fork and non-main applies and isolate PR plans from the deployer.")


def job_in(text, name):
    match = re.search(rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)", text)
    if not match:
        raise ValueError(f"missing job: {name}")
    return match.group(1)


def docs_result_contract(text):
    body = job_in(text, "docs-proof")
    block = step(body, "Require the private Docs proof")
    return (guard(body) == guard(apply) and "    needs: [apply]\n" in body and
            "    permissions: {}\n" in body and "uses:" not in body and "secrets" not in body and
            len(re.findall(r"(?m)^      - ", body)) == 1 and
            all(f"{name}: ${{{{ needs.apply.outputs.{output} }}}}" in block for name, output in (
                ("DOCS_READY", "docs_ready"), ("DOCS_AUDIENCE", "docs_audience"),
                ("DOCS_ENABLED", "docs_enabled"), ("DOCS_AUTH", "docs_auth"), ("DOCS_PROOF", "docs_proof"))))


def docs_result(text, outputs):
    # Run the job's actual shell block with its actual output bindings, no credentials.
    block = step(job_in(text, "docs-proof"), "Require the private Docs proof")
    lines = block.splitlines()
    env_at, run_at = lines.index("        env:"), lines.index("        run: |")
    env = {"PATH": os.environ["PATH"]}
    for line in lines[env_at + 1:run_at]:
        match = re.fullmatch(r"          ([A-Z_]+): \$\{\{ needs\.apply\.outputs\.([a-z_]+) \}\}", line)
        if not match:
            raise ValueError(f"unsupported Docs output binding: {line}")
        env[match.group(1)] = outputs.get(match.group(2), "")
    script = "\n".join(line[10:] for line in lines[run_at + 1:]) + "\n"
    return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script],
                          env=env, capture_output=True, text=True).returncode == 0


require(docs_result_contract(workflow), "Docs result job must be credentialless and depend only on apply")
for values, expected in (
    (("false", "skipped", "", "skipped", "skipped"), True),
    (("true", "success", "false", "skipped", "skipped"), True),
    (("true", "success", "true", "success", "success"), True),
    (("true", "failure", "", "skipped", "skipped"), False),
    (("true", "failure", "true", "success", "success"), False),
    (("true", "success", "true", "failure", "success"), False),
    (("true", "success", "true", "success", "failure"), False),
    (("true", "success", "true", "skipped", "success"), False),
    (("true", "success", "true", "success", "skipped"), False),
    (("true", "success", "", "success", "success"), False),
    (("true", "cancelled", "", "skipped", "skipped"), False),
    (("", "", "", "", ""), False),
):
    output = dict(zip(("docs_ready", "docs_audience", "docs_enabled", "docs_auth", "docs_proof"), values))
    require(docs_result(workflow, output) == expected, f"incorrect Docs verdict: {values}")


STATUS = re.compile(r"\b(?:success|failure|cancelled|always)\(\)")
REFERENCE = re.compile(r"\bhashFiles\('deploy/try-measure\.json'\)|\b(?:success|failure|cancelled|always)\(\)|\b(?:env|steps|github|needs)\.[A-Za-z0-9_.-]+|\b[A-Za-z]+\(")


def step_condition(expression, values):
    # GitHub applies an implicit success() to step conditions without a status function.
    if not STATUS.search(expression):
        expression = f"success() && ({expression})"

    def ref(match):
        token = match.group(0)
        if token not in values:
            raise ValueError(f"unsupported workflow condition reference {token}: {expression}")
        return repr(values[token])

    tree = ast.parse(REFERENCE.sub(ref, expression).replace("&&", " and ").replace("||", " or "), mode="eval")

    def interpret(node):
        if isinstance(node, ast.Expression):
            return interpret(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (bool, str)):
            return node.value
        if isinstance(node, ast.BoolOp):
            items = [interpret(item) for item in node.values]
            if isinstance(node.op, ast.And):
                return all(items)
            if isinstance(node.op, ast.Or):
                return any(items)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
            left, right = interpret(node.left), interpret(node.comparators[0])
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            if isinstance(node.ops[0], ast.NotEq):
                return left != right
        raise ValueError(f"unsupported workflow condition: {expression}")

    return interpret(tree)


def replay_apply(body, failing=(), *, ready="true", enabled="true", public="true",
                 try_ready="true", outputs_on_failure=(), measure="true", measure_file="present"):
    """Replay actual YAML step guards and outcome masking with injected step results."""
    failed, outcomes, outputs, ran = False, {}, {}, []
    env = {"TF_VAR_try_accounts_ready": try_ready, "TF_VAR_docs_accounts_ready": ready}
    produced = {
        "public_gate": {"public": public},
        "docs_gate": {"public": "false"},
        "measure_pin": {"run": measure, "old": "probe-old", "before_latest": "probe-old"},
        "measure_perturb": {"plan_ok": "true", "tagged": "true"},
        "docs_audience": {"enabled": enabled, "url": "https://iyi-docs-example-uc.a.run.app"},
        "docs_proof_auth": {"id_token": "fake-token"},
    }
    blocks = re.findall(r"(?ms)^      - (.*?)(?=^      - |\Z)", body.split("\n    steps:\n", 1)[1])
    for block in blocks:
        name = re.search(r"(?m)^(?:name|uses): (.+)$", block).group(1)
        ident = re.search(r"(?m)^        id: (\S+)$", block)
        ident = ident.group(1) if ident else None
        guards = re.findall(r"(?m)^        if: \$\{\{ (.*) \}\}$", block)
        masked = re.findall(r"(?m)^        continue-on-error: (\S+)$", block)
        require(len(guards) <= 1 and masked in ([], ["true"]), f"unsupported step: {name}")
        values = {"success()": not failed, "failure()": failed, "cancelled()": False, "always()": True}
        values.update({f"env.{key}": value for key, value in env.items()})
        values.update({f"steps.{key}.outcome": value for key, value in outcomes.items()})
        values["hashFiles('deploy/try-measure.json')"] = measure_file
        for key, items in produced.items():
            values.setdefault(f"steps.{key}.outcome", "skipped")
            for item in items:
                values[f"steps.{key}.outputs.{item}"] = outputs.get(key, {}).get(item, "")
        if not (step_condition(guards[0], values) if guards else not failed):
            if ident:
                outcomes[ident] = "skipped"
            continue
        ran.append(name)
        outcome = "failure" if name in failing or ident in failing else "success"
        if ident:
            outcomes[ident] = outcome
            if outcome == "success" or ident in outputs_on_failure:
                outputs[ident] = produced.get(ident, {})
        failed = failed or (outcome == "failure" and not masked)
    header = body.split("\n    steps:\n", 1)[0]
    declared = re.search(r"(?ms)^    outputs:\n((?:^      [^\n]+\n)+)", header)
    job_outputs = {}
    for line in declared.group(1).splitlines() if declared else []:
        key, _, expression = line.strip().partition(": ")
        match = re.fullmatch(r"\$\{\{ ([A-Za-z0-9_.]+) \}\}", expression)
        if not match:
            raise ValueError(f"unsupported apply output: {line}")
        parts = match.group(1).split(".")
        if parts[0] == "env" and len(parts) == 2:
            job_outputs[key] = env.get(parts[1], "")
        elif parts[0] == "steps" and len(parts) == 3 and parts[2] == "outcome":
            job_outputs[key] = outcomes.get(parts[1], "skipped")
        elif parts[0] == "steps" and len(parts) == 4 and parts[2] == "outputs":
            job_outputs[key] = outputs.get(parts[1], {}).get(parts[3], "")
        else:
            raise ValueError(f"unsupported apply output: {line}")
    return "failure" if failed else "success", ran, job_outputs


OPEN = "Open Try and Guides to anonymous callers"
CLOSE = "Close Try after failed or cancelled release"


def replay(text, failing=(), **kwargs):
    result, ran, outputs = replay_apply(job_in(text, "apply"), failing, **kwargs)
    docs = docs_result(text, outputs) if result == "success" else None
    state = {"opened": OPEN in ran, "closed": CLOSE in ran, "apply": result,
             "recovery": recovery_runs(job_in(text, "recover-failed-apply"), "success", "success", result),
             "docs": docs}
    return state, outputs


OK = dict(opened=True, closed=False, apply="success", recovery=False, docs=True)
DOCS_FAILED = dict(opened=True, closed=False, apply="success", recovery=False, docs=False)
TRY_FAILED = dict(opened=False, closed=True, apply="failure", recovery=True, docs=None)
SCENARIOS = (
    ((), {}, OK),
    (("docs_audience",), {}, DOCS_FAILED),
    (("docs_audience",), {"outputs_on_failure": ("docs_audience",)}, DOCS_FAILED),
    (("docs_proof_auth",), {"outputs_on_failure": ("docs_proof_auth",)}, DOCS_FAILED),
    (("docs_proof",), {}, DOCS_FAILED),
    ((), {"ready": "false"}, OK),
    ((), {"enabled": "false"}, OK),
    (("docs_proof",), {"public": "false"},
     dict(opened=False, closed=False, apply="success", recovery=False, docs=False)),
    (("try_proof_auth",), {}, TRY_FAILED),
    (("guides_proof_auth",), {}, TRY_FAILED),
    (("Prove private Try previews",), {}, TRY_FAILED),
    (("docs_gate",), {}, TRY_FAILED),
    (("Deploy Hosting",), {}, TRY_FAILED),
    (("docs_proof", "Smoke anonymous Try and Guides"), {},
     dict(opened=True, closed=True, apply="failure", recovery=True, docs=None)),
)


def scenarios_hold(text):
    return all(replay(text, failing, **kwargs)[0] == expected for failing, kwargs, expected in SCENARIOS)


require(scenarios_hold(workflow), "Docs and Try workflow failure isolation replay failed")

def replay_measure(body, failing=(), *, expect="true"):
    failed, outcomes, ran = False, {}, []
    produced = ("measure_observe", "measure_internal", "measure_public", "measure_prepare",
                "measure_tag_auth", "measure_service_auth", "measure_proof", "measure_report", "measure_upload")
    mapped = re.findall(r":\$\{\{ steps\.([a-z_]+)\.outcome \}\}", step(body, "Restore Try platform probes"))
    blocks = re.findall(r"(?ms)^      - (.*?)(?=^      - |\Z)", body.split("\n    steps:\n", 1)[1])
    for block in blocks:
        name = re.search(r"(?m)^(?:name|uses): (.+)$", block).group(1)
        ident = re.search(r"(?m)^        id: (\S+)$", block)
        ident = ident.group(1) if ident else None
        guards = re.findall(r"(?m)^        if: \$\{\{ (.*) \}\}$", block)
        masked = re.findall(r"(?m)^        continue-on-error: (\S+)$", block)
        values = {"success()": not failed, "failure()": failed, "cancelled()": False, "always()": True,
                  "env.IYI_MEASURE_EXPECT_RESULTS": expect}
        values.update({f"steps.{key}.outcome": outcomes.get(key, "skipped") for key in produced})
        if not (step_condition(guards[0], values) if guards else not failed):
            if ident:
                outcomes[ident] = "skipped"
            continue
        ran.append(name)
        outcome = "failure" if name in failing or ident in failing else "success"
        if ident == "measure_restore" and any(outcomes.get(key) == "failure" for key in mapped):
            outcome = "failure"
        if ident:
            outcomes[ident] = outcome
        failed = failed or (outcome == "failure" and not masked)
    return ("failure" if failed else "success"), ran


for failure in ("measure_pin", "measure_perturb"):
    outcome, ran, _ = replay_apply(apply, (failure,))
    require(outcome == "success" and OPEN in ran, f"measurement preparation affected the release: {failure}")
for failure in ("measure_observe", "measure_internal", "measure_public", "measure_prepare",
                "measure_tag_auth", "measure_service_auth", "measure_proof", "measure_restore"):
    release, _ = replay(workflow)
    result, ran = replay_measure(measurement, (failure,))
    require(release == OK and result == "failure" and "Restore Try platform probes" in ran,
            f"measurement failure must be red without closing or recovering Try: {failure}")
missing_verdict = measurement.replace("internal:${{ steps.measure_internal.outcome }}", "internal:success", 1)
mutant_result, _ = replay_measure(missing_verdict, ("measure_internal",))
require(mutant_result == "success" and not measurement_contract(apply, missing_verdict),
        "replay must expose a missing measurement failure in the final verdict")
outcome, ran, _ = replay_apply(apply, ("Apply checked plan",))
result, measured = replay_measure(measurement, expect="false")
require(outcome == "failure" and OPEN not in ran and result == "success" and
        "Restore Try platform probes" in measured and "Measure internal probe" not in measured,
        "failed apply must run cleanup without measuring before reopen")
for failed, kwargs in ((("measure_pin",), {}), ((), {"measure": "false"}), ((), {"measure_file": ""})):
    outcome, ran, outputs = replay_apply(apply, failed, **kwargs)
    require(outcome == "success" and "Perturb Try platform probes" not in ran and
            outputs.get("measure_run") != "true", "disabled or malformed gate must not admit the measurement job")
state, output = replay(workflow, ("docs_proof_auth",), outputs_on_failure=("docs_proof_auth",))
require(state == DOCS_FAILED and output["docs_auth"] == "failure" and output["docs_proof"] == "success",
        "an auth failure remains fatal to Docs even if it wrote a token and the proof succeeded")
print("replay: Docs audience, auth and proof failures keep Try open but fail Docs; Try failures close it")

# Every mutant changes the real YAML and must break an actual replay scenario.
for description, old, new in (
    ("unmasked Docs audience", "        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' }}\n"),
    ("unmasked Docs auth", "        id: docs_proof_auth\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_proof_auth\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n"),
    ("unmasked Docs proof", "        id: docs_proof\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_proof\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n"),
    ("masked Try proof", "      - name: Prove private Try previews\n",
     "      - name: Prove private Try previews\n        continue-on-error: true\n"),
    ("masked public Docs gate", "      - name: Read the Docs public gate\n        id: docs_gate\n",
     "      - name: Read the Docs public gate\n        id: docs_gate\n        continue-on-error: true\n"),
    ("auth outcome replaced by proof outcome", "docs_auth: ${{ steps.docs_proof_auth.outcome }}",
     "docs_auth: ${{ steps.docs_proof.outcome }}"),
    ("proof outcome replaced by audience outcome", "docs_proof: ${{ steps.docs_proof.outcome }}",
     "docs_proof: ${{ steps.docs_audience.outcome }}"),
    ("verdict accepts failed auth", "true/success/true/success/success)",
     "true/success/true/*/success)"),
    ("verdict accepts failed proof", "true/success/true/success/success)",
     "true/success/true/success/*)"),
):
    mutant = workflow.replace(old, new, 1)
    require(mutant != workflow and not scenarios_hold(mutant), f"undetected workflow mutant: {description}")
    print(f"mutation detected: {description}")
