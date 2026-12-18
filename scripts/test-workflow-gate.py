#!/usr/bin/env python3
"""Check workflow trust boundaries without cloud credentials or extra packages."""
import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from unittest.mock import patch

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


# Workflow YAML is parsed by Ruby's standard Psych in a subprocess, so the gate needs no Python
# package. Psych keeps each scalar's style and drops comments; the gate applies YAML 1.2 typing on
# top, so plain true, false and null resolve to values and everything else stays text.
require(shutil.which("ruby") is not None, "the workflow gate parses YAML with ruby on PATH")
YAML_NODES = r'''
require "json"
require "yaml"

def node_json(node)
  case node
  when Psych::Nodes::Mapping
    {"kind" => "mapping", "anchor" => node.anchor, "tag" => node.tag,
     "children" => node.children.map { |child| node_json(child) }}
  when Psych::Nodes::Sequence
    {"kind" => "sequence", "anchor" => node.anchor, "tag" => node.tag,
     "children" => node.children.map { |child| node_json(child) }}
  when Psych::Nodes::Scalar
    {"kind" => "scalar", "anchor" => node.anchor, "tag" => node.tag, "plain" => node.plain, "value" => node.value}
  when Psych::Nodes::Alias
    {"kind" => "alias", "anchor" => nil, "tag" => nil}
  else
    raise "unsupported YAML node: #{node.class}"
  end
end

documents = Psych.parse_stream(STDIN.binmode.read.force_encoding("UTF-8")).children
raise "expected exactly one YAML document" unless documents.length == 1
puts JSON.generate(node_json(documents[0].root))
'''
YAML_CORE_BOOLEANS = {"true": True, "True": True, "TRUE": True, "false": False, "False": False, "FALSE": False}
YAML_CORE_NULLS = ("", "~", "null", "Null", "NULL")
_YAML_MODELS = {}


def _typed_yaml(node):
    if node["kind"] == "alias" or node["anchor"] is not None or node["tag"] is not None:
        raise ValueError("YAML aliases, anchors and explicit tags are not modeled")
    if node["kind"] == "scalar":
        if node["plain"] and node["value"] in YAML_CORE_BOOLEANS:
            return YAML_CORE_BOOLEANS[node["value"]]
        if node["plain"] and node["value"] in YAML_CORE_NULLS:
            return None
        return node["value"]
    if node["kind"] == "sequence":
        return [_typed_yaml(child) for child in node["children"]]
    result, children = {}, node["children"]
    for key_node, value_node in zip(children[0::2], children[1::2]):
        if key_node["kind"] != "scalar" or key_node["anchor"] is not None or key_node["tag"] is not None:
            raise ValueError("mapping keys must be plain or quoted scalars")
        key = key_node["value"]
        if key in result or key == "<<":
            raise ValueError(f"duplicate or merge key is ambiguous: {key}")
        result[key] = _typed_yaml(value_node)
    return result


def yaml_model(text):
    """The YAML text as typed data. Raises ValueError when Psych or the typing refuses it."""
    if text not in _YAML_MODELS:
        result = subprocess.run(["ruby", "-e", YAML_NODES], input=text.encode("utf-8"), capture_output=True)
        if result.returncode != 0:
            raise ValueError("YAML did not parse: " + result.stderr.decode("utf-8", "replace").strip())
        _YAML_MODELS[text] = _typed_yaml(json.loads(result.stdout))
    return _YAML_MODELS[text]


def yaml_valid(text):
    try:
        yaml_model(text)
    except ValueError:
        return False
    return True


def job_model(body, name):
    """A job body copied from the workflow text, parsed as YAML."""
    return yaml_model(f"jobs:\n  {name}:\n{body}")["jobs"][name]


def step_model(job, name):
    """The one parsed step with this name."""
    matches = [item for item in job["steps"] if item.get("name") == name]
    require(len(matches) == 1, f"step must be unique within its job: {name}")
    return matches[0]


def step_from_fragment(name, body):
    """One step copied from the workflow text. step() returns the body under the name line, so the name is restored here."""
    return yaml_model(f"jobs:\n  fragment:\n    steps:\n      - name: {name}\n" + body)["jobs"]["fragment"]["steps"][0]


def masks_failure(item):
    # Only an absent or YAML false continue-on-error lets a failure stop the job. Anything else,
    # including a true followed by a comment, a YAML 1.1 yes, or a quoted string, counts as masking.
    return item.get("continue-on-error", False) is not False


def actions_shell_argv(path, shell=None):
    """The command line Actions runs a step with: bash -e, with pipefail only when the step names bash."""
    if shell is None:
        return ["bash", "-e", str(path)]
    if shell == "bash":
        return ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(path)]
    raise ValueError(f"unmodeled shell: {shell}")


def run_actions_script(script, *, env, cwd, shell=None):
    """Run a decoded run body as a file under the shell Actions would give its step."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "step.sh"
        path.write_text(script, encoding="utf-8")
        return subprocess.run(actions_shell_argv(path, shell), cwd=cwd, env=env, capture_output=True, text=True)


def run_scalars_clean(text):
    """Every run scalar as Actions decodes it: no Actions expression may reach a shell."""
    for job in yaml_model(text)["jobs"].values():
        for item in job.get("steps", []):
            if "run" in item and (not isinstance(item["run"], str) or "${{" in item["run"]):
                return False
    return True


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)

def public_release_contract(body):
    gate = step(body, "Read the Try and Guides public gate")
    closed = step(body, "Close Try and Guides to anonymous callers before deploy")
    unpin = step(body, "Release Try traffic pins")
    begin = step(body, "Pin Try traffic")
    staged = step(body, "Stage Try release candidates")
    previews = step(body, "Prove private Try previews")
    runner = step(body, "Release Try runner")
    front = step(body, "Release Try front")
    guides = step(body, "Release Guides")
    commit = step(body, "Commit Try release")
    hosting_smoke = step(body, "Smoke published Try and Guides routes")
    opened = step(body, "Open Try and Guides to anonymous callers")
    smoked = step(body, "Smoke anonymous Try and Guides")
    reconcile = step(body, "Reconcile and classify Try release")
    plan_step = step(body, "Create and check plan")
    audiences = step(body, "Read Try proof audiences")
    compat_match = re.search(
        r"(?ms)^      - uses: google-github-actions/auth@[^\n]+\n"
        r"        id: try_compat_auth\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    compat = compat_match.group(1) if compat_match else ""
    expected_if = ("if: ${{ success() && steps.public_gate.outputs.public == 'true' && "
                   "steps.try_release.outputs.mode != 'zero-downtime' }}")
    zd_if = "if: ${{ steps.try_release.outputs.mode == 'zero-downtime' }}"
    closed_if = "if: ${{ steps.try_release.outputs.mode != 'zero-downtime' }}"
    packs_credentials = step(body, "Provision packs database credentials")
    reads = re.findall(r"(?m)^\s*public=\$\(jq -r '\.public' ([^)]+)\)$", gate)
    schema = "jq -e 'keys == [\"public\"] and (.public | type == \"boolean\")' deploy/try-guides.json"
    names = (
        "Resolve pinned image digests", "Check newsletter credential before activation",
        "Read the Docs public gate",
        "Reconcile and classify Try release", "Close Try and Guides to anonymous callers before deploy",
        "Release Try traffic pins", "Pin Try traffic", "Create and check plan",
        "Provision packs database credentials", "Verify live runner recovery", "Apply checked plan", "Run updated Packs catalog job",
        "Stage Try release candidates",
        "Read Try proof audiences", "Prove private Try previews", "Release Try runner",
        "Release Try front", "Release Guides", "Commit Try release",
        "Read Docs proof audience", "Prove private Docs", "Deploy Hosting",
        "Smoke published Try and Guides routes", "Run configured ingestion jobs",
        "Smoke deployed services", "Limit retained Hosting versions",
        "Provision newsletter database credential", "Open Try and Guides to anonymous callers",
        "Smoke anonymous Try and Guides", "Recover Try release after failed or cancelled run",
    )
    positions = [body.find(f"      - name: {name}\n") for name in names]
    main_tip = 'bash scripts/main-tip.sh --require "$GITHUB_SHA"'
    return all((
        "id: public_gate" in gate and schema in gate and reads == ["deploy/try-guides.json"],
        "TF_VAR_custom_domains_enabled" in gate and "deploy/custom-domains.json" in gate,
        "bash scripts/public-bases.sh)" in gate and "bash scripts/public-bases.sh active" in gate,
        "terraform -chdir=terraform test" in validate,
        "python3 scripts/test-public-bases.py" in validate and "scripts/public-bases.sh" in validate,
        all(position >= 0 for position in positions) and positions == sorted(positions),
        "run: python3 scripts/provision-packs-db.py" in packs_credentials and "if:" not in packs_credentials,
        "id: try_release" in reconcile and "python3 scripts/try-rollout.py reconcile --verdict" in reconcile,
        "python3 scripts/try-rollout.py classify" in reconcile,
        closed_if in closed and closed_if in unpin and "python3 scripts/try-rollout.py unpin" in unpin,
        all(zd_if in item for item in (begin, staged, runner, front, guides, commit)),
        "python3 scripts/try-rollout.py begin" in begin and "python3 scripts/try-rollout.py stage" in staged,
        "python3 scripts/try-rollout.py release iyi-try-runner" in runner,
        "python3 scripts/try-rollout.py release iyi-try" in front,
        "python3 scripts/try-rollout.py release iyi-guides" in guides,
        commit.find("bash scripts/try-public.sh smoke-direct\n") >= 0 and
        commit.find("bash scripts/try-public.sh smoke-direct\n") < commit.find("python3 scripts/try-rollout.py commit"),
        zd_if in hosting_smoke and "run: bash scripts/try-public.sh smoke-hosting" in hosting_smoke and
        "IYI_TRY_PUBLIC: ${{ steps.public_gate.outputs.public }}" in hosting_smoke,
        all(main_tip in item and "GH_TOKEN: ${{ github.token }}" in item
            for item in (reconcile, closed, unpin, begin, staged, runner)),
        reconcile.count(main_tip) == 2 and reconcile.find(main_tip) <
        reconcile.find("python3 scripts/try-rollout.py reconcile --verdict") <
        reconcile.rfind(main_tip) < reconcile.find("bash scripts/try-quarantine.sh"),
        all(main_tip not in item and "main-tip.sh" not in item for item in (front, guides, commit)),
        "steps.try_release.outputs.mode != 'zero-downtime'" in previews and
        "bash scripts/try-private-proof.sh" in previews,
        "IYI_TRY_MODE: ${{ steps.try_release.outputs.mode }}" in plan_step and
        "zero-downtime) traffic=pinned ;;" in plan_step and "closed|disabled) traffic=any ;;" in plan_step and
        'python3 scripts/check-plan.py "$RUNNER_TEMP/iyi-plan.json" --try-traffic "$traffic"' in plan_step,
        expected_if in opened and expected_if in smoked,
        "IYI_TRY_PUBLIC: ${{ steps.public_gate.outputs.public }}" in opened and
        "IYI_TRY_PUBLIC: ${{ steps.public_gate.outputs.public }}" in smoked,
        "run: bash scripts/try-public.sh open" in opened and "run: bash scripts/try-public.sh smoke" in smoked,
        "try_mode: ${{ steps.try_release.outputs.mode }}" in body,
        "IYI_TRY_MODE: ${{ steps.try_release.outputs.mode }}" in audiences and
        'if [[ "$IYI_TRY_MODE" == zero-downtime ]]; then' in audiences and
        "gcloud run services describe iyi-try-proof" in audiences and "proof=%s" in audiences,
        zd_if in compat and "id_token_audience: ${{ steps.try_audiences.outputs.proof }}" in compat and
        "id_token_include_email: true" in compat and
        body.find("      - name: Read Try proof audiences") < body.find("        id: try_compat_auth") <
        body.find("      - name: Release Try runner"),
        "IYI_TRY_COMPAT_TOKEN: ${{ steps.try_compat_auth.outputs.id_token }}" in runner,
    ))


validate = job("validate")
plan = job("plan")
build = job("build")
apply = job("apply")
require(yaml_valid(workflow), "the workflow must parse as YAML with unique keys, no aliases and no explicit tags")
apply_model = job_model(apply, "apply")


def exercise_catalog_step(tags, exit_code=0):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        images = root / "iyi-images"
        images.mkdir()
        (images / "tags.json").write_text(tags, encoding="utf-8")
        command = root / "gcloud"
        command.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" > "$RUNNER_TEMP/catalog-call"\nexit "$GCLOUD_EXIT"\n',
            encoding="utf-8",
        )
        command.chmod(0o755)
        env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", RUNNER_TEMP=str(root),
                   IYI_PROJECT_ID="iyi-lang", GCLOUD_EXIT=str(exit_code))
        item = step_model(apply_model, "Run updated Packs catalog job")
        result = run_actions_script(item["run"], env=env, cwd=root, shell=item.get("shell"))
        call = (root / "catalog-call").read_text(encoding="utf-8") if (root / "catalog-call").exists() else ""
        return result.returncode, call


catalog_step = step_model(apply_model, "Run updated Packs catalog job")
require("if" not in catalog_step and not masks_failure(catalog_step),
        "catalog execution must follow a successful apply and must not mask failures")
catalog_image = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog:abc"
other_image = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs:abc"
status, call = exercise_catalog_step(json.dumps([other_image, catalog_image]))
require(status == 0 and call.strip() == "run jobs execute iyi-packs-catalog --project=iyi-lang --region=us-central1 --wait",
        "a changed catalog image must execute the catalog job and wait")
status, call = exercise_catalog_step(json.dumps([other_image]))
require(status == 0 and not call, "an unchanged catalog image must not execute the job")
status, call = exercise_catalog_step(json.dumps([catalog_image]), exit_code=7)
require(status != 0 and call, "catalog job failure must fail the apply job")
for invalid in ("{", "{}", '[12]'):
    status, call = exercise_catalog_step(invalid)
    require(status != 0 and not call, "invalid image artifacts must fail closed")


def validation_stoop_contract(body):
    actions = [f"      - uses: jwaldrip/stoop@{ref}\n        with:\n          scope: validate\n"
               for ref in ("v0", "fa95fd8daf56ee4ce8a46ba8b9eb71eb43e8dfa3 # v0.17.1")]
    action = next((candidate for candidate in actions if candidate in body), "")
    script = step(body, "Validate without cloud credentials")
    init = step(body, "Initialize Terraform without cloud credentials")
    if (body.count(action) != 1 or not script or not init or
            body.index(action) > body.index("      - name: Validate without cloud credentials\n") or
            "shell: stoop sh {0}" not in script or
            "run: terraform -chdir=terraform init -backend=false -input=false" not in init or
            "stoop sh" in init):
        return False
    commands = [line.strip() for line in script.split("        run: |\n", 1)[1].splitlines()
                if line.startswith("          ") and not line.lstrip().startswith("#")]
    return commands == [
        "./node_modules/.bin/firebase --version",
        "terraform -chdir=terraform fmt -check -diff -recursive",
        "terraform -chdir=terraform test",
        "terraform -chdir=terraform validate",
        "python3 scripts/test-docs-plan.py",
        "python3 scripts/test-packs-terraform.py",
        "python3 scripts/test-packs-monitoring.py",
        *[f"python3 scripts/{name}" for name in (
            "test-plan-gate.py", "test-packs-plan.py", "test-images.py", "test-check-docs.py",
            "test-catalog-guard.py", "test-workflow-gate.py",
            "check-bootstrap-gcloud-help.py", "test-bootstrap-check.py",
            "test-sanitized-log.py", "test-public-bases.py", "test-try-readiness.py",
            "test-try-private-proof.py", "test-docs-proof.py", "test-docs-domain.py", "test-docs-gate.py",
            "test-docs-public-plan.py", "test-docs-release.py", "test-try-quarantine.py", "test-try-public.py",
            "test-try-preview.py", "test-try-smoke.py", "test-try-probes.py",
            "test-try-recovery-live.py", "test-runner-recovery-bootstrap.py",
            "test-terraform-state.py", "test-newsletter-credential.py", "test-packs-credential.py",
            "test-docs-credential.py", "test-docs-builder-probes.py", "test-docs-builder-proof.py",
            "test-docs-auth.py", "test-docs-worker-smoke.py", "test-docs-store-proof.py", "test-docs-catalog-coverage.py", "test-docs-public-smoke.py", "test-docs-activation.py", "test-docs-on-demand-smoke.py",
            "test-docs-store-mirror.py", "test-docs-preapply.py", "test-docs-recovery-order.py", "test-docs-origin-check.py", "test-docs-wif-auth.py",
            "test-docs-mounted-plan.py", "test-docs-pipeline-plan.py", "test-docs-real-plan.py", "test-docs-failed-builder-forget.py", "test-docs-plan-scope.py",
            "test-docs-pipeline-worker.py",
            "test-try-rollout.py", "test-try-rollout-progress.py", "test-try-proof-lib.py",
            "test-try-compat-proof.py", "test-try-live-smoke.py",
            "test-try-recover.py",
        )],
        "shellcheck bootstrap/bootstrap.sh scripts/deploy.sh scripts/deploy-docs.sh scripts/rollback-docs.sh scripts/docs-domain-ready.sh scripts/set-hosting-retention.sh scripts/main-tip.sh scripts/public-bases.sh scripts/smoke.sh scripts/try-public.sh scripts/try-quarantine.sh scripts/docs-proof.sh scripts/try-recover.sh scripts/try-proof-lib.sh scripts/try-compat-proof.sh scripts/try-live-smoke.sh scripts/docs-builder-proof.sh scripts/docs-worker-smoke.sh scripts/docs-store-proof.sh scripts/docs-auth-retry.sh",
    ]


require(validation_stoop_contract(validate), "validate must wrap every check with the approved stoop action")
require(workflow.count("jwaldrip/stoop@") == 1, "stoop must only be installed in credential-free validation")
require(not validation_stoop_contract(validate.replace(
    "shell: stoop sh {0}", "shell: bash", 1)),
    "stoop gate must reject an unwrapped validation check")
require(not validation_stoop_contract(validate.replace("scope: validate", "scope: other", 1)),
        "stoop gate must reject a different proof scope")
require(not validation_stoop_contract(validate.replace(
    "run: terraform -chdir=terraform init -backend=false -input=false",
    "shell: stoop sh {0}\n        run: terraform -chdir=terraform init -backend=false -input=false", 1)),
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
def build_is_credential_free(body, full_workflow):
    checkout = re.search(r"(?ms)^      - uses: actions/checkout@[^\n]+\n(.*?)(?=^      - |\Z)", body)
    prefix = full_workflow.split("\njobs:", 1)[0]
    workflow_env = re.findall(r"(?ms)^env:\n(.*?)(?=^[^ \n]|\Z)", prefix)
    if not checkout or len(workflow_env) != 1 or workflow_env[0].strip() != "TF_IN_AUTOMATION: 'true'":
        return False
    if not re.search(r"(?m)^          persist-credentials: false$", checkout.group(1)):
        return False
    return not re.search(r"(?i)github\s*(?:\.|\[)\s*['\"]?token|secrets\s*(?:\.|\[)|(?:^|\n)\s*[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD)\s*:", body)


require(build_is_credential_free(build, workflow), "image build must not receive credentials")
require(not build_is_credential_free(build.replace("persist-credentials: false", "persist-credentials: true"), workflow),
        "build gate must reject persistent checkout credentials")
require(not build_is_credential_free(build.replace("fetch-depth: 0", "fetch-depth: 0\n        env:\n          SECOND: ${{ secrets['EXTRA'] }}"), workflow),
        "build gate must reject credentials on another step")
require(not build_is_credential_free(build, workflow.replace("TF_IN_AUTOMATION: 'true'", "TF_IN_AUTOMATION: 'true'\n  EXTRA: ${{ secrets['EXTRA'] }}")),
        "build gate must reject inherited workflow credentials")
require(not build_is_credential_free(build.replace("run: python3 scripts/images.py build", "env:\n          API_TOKEN: ${{ github.token }}\n        run: python3 scripts/images.py build"), workflow),
        "build gate must reject a build credential")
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
    require(action == "jwaldrip/stoop@v0" or re.fullmatch(r"[^@\s]+@[0-9a-f]{40} # v[0-9]+(?:\.[0-9]+)*", action) is not None,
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
firebase_manifest = json.loads(Path("package.json").read_text(encoding="utf-8"))
firebase_lock = json.loads(Path("package-lock.json").read_text(encoding="utf-8"))
require(firebase_manifest["devDependencies"]["firebase-tools"] == "15.36.0" and
        firebase_lock["packages"]["node_modules/firebase-tools"]["version"] == "15.36.0" and
        firebase_lock["packages"]["node_modules/googleapis-common"]["version"] == "9.3.1" and
        "IYI_FIREBASE_CLI: ./node_modules/.bin/firebase" in apply and
        '${IYI_FIREBASE_CLI:-./node_modules/.bin/firebase}' in deploy and "hosting:sites:list" in deploy,
        "Hosting deployment must use the locked CLI and check site existence")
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

# The exact credential step must allow an emergency pause without cloud reads.
credential_spec = importlib.util.spec_from_file_location("packs_credentials", "scripts/provision-packs-db.py")
credential = importlib.util.module_from_spec(credential_spec)
credential_spec.loader.exec_module(credential)
paused = json.dumps({"database_provision": True, "database_ready": True, "catalog_paused": True})
with patch("builtins.open", return_value=io.StringIO(paused)), \
        patch.object(credential, "api", side_effect=AssertionError("pause queried SQL")), \
        patch.object(credential, "gcloud", side_effect=AssertionError("pause queried secrets")):
    credential.provision()
packs_step = "      - name: Provision packs database credentials\n        run: python3 scripts/provision-packs-db.py\n"
earlier = apply.replace(packs_step, "", 1).replace("      - name: Create and check plan\n", packs_step + "      - name: Create and check plan\n", 1)
require(not public_release_contract(earlier), "credential writes before the plan gate must be refused")
skipped = apply.replace(packs_step, packs_step.replace("        run:", "        if: false\n        run:"), 1)
require(not public_release_contract(skipped), "credential step bypass must be refused")
print("Packs pause skips cloud prerequisites; credentials follow the admitted plan.")


# Exercise the actual workflow step with both valid gate states and bad inputs.
gate_item = step_model(apply_model, "Read the Try and Guides public gate")
gate_script = gate_item["run"]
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
        result = run_actions_script(script, env=case_env, cwd=root)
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

safe_if = ("if: ${{ success() && steps.public_gate.outputs.public == 'true' && "
           "steps.try_release.outputs.mode != 'zero-downtime' }}")
bad_condition = apply.replace(safe_if, safe_if.replace("success()", "always()"), 1)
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
    recovery = step(body, "Recover Try release after failed apply")
    return (
        guard(body) == recovery_guard and "needs: [validate, build, apply]" in body and
        "group: iyi-terraform-apply" in body and "queue: max" in body and
        "cancel-in-progress: false" in body and "TF_VAR_try_accounts_ready: 'true'" in body and
        "IYI_TRY_MODE: ${{ needs.apply.outputs.try_mode }}" in body and
        job_permissions(body) == {"contents": "read", "id-token": "write"} and
        "run: bash scripts/try-recover.sh --job" in recovery and
        "GH_TOKEN: ${{ github.token }}" in recovery and "main-tip.sh" not in body and
        body.find("      - uses: google-github-actions/auth@") <
        body.find("      - name: Recover Try release after failed apply")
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
        "live Try and Guides Hosting must ship only behind the public gate, with the Try playground")
recovery_preflight = apply.find('python3 scripts/check-try-recovery-live.py "$RUNNER_TEMP/iyi-plan.json"')
require(apply.find('python3 scripts/check-plan.py "$RUNNER_TEMP/iyi-plan.json"') < recovery_preflight <
        apply.find("terraform -chdir=terraform apply"),
        "live runner recovery preflight must follow the policy and precede apply")
containment_if = ("if: ${{ always() && (failure() || cancelled()) && "
                  "steps.admit.outcome == 'success' && env.TF_VAR_try_accounts_ready == 'true' }}")


def containment_contract(body):
    auth = re.findall(r"(?ms)^      - uses: google-github-actions/auth@.*?(?=^      - (?:name|uses):|\Z)", body)
    recovery = step(body, "Recover Try release after failed or cancelled run")
    return bool(auth and containment_if in auth[-1] and containment_if in recovery and
                "IYI_TRY_MODE: ${{ steps.try_release.outputs.mode }}" in recovery and
                "GH_TOKEN: ${{ github.token }}" in recovery and
                "run: bash scripts/try-recover.sh" in recovery and "main-tip.sh" not in recovery and
                body.rstrip().endswith("run: bash scripts/try-recover.sh"))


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
    block = step(body, "Require the Docs proof")
    bindings = (
        ("DOCS_PUBLIC", "docs_public"), ("DOCS_READY", "docs_ready"),
        ("DOCS_AUDIENCE", "docs_audience"), ("DOCS_ENABLED", "docs_enabled"),
        ("DOCS_AUTH", "docs_auth"), ("DOCS_PROOF", "docs_proof"),
        ("DOCS_PUBLIC_ORIGIN", "docs_public_origin"), ("DOCS_PUBLIC_DEPLOY", "docs_public_deploy"),
        ("DOCS_PUBLIC_PROOF", "docs_public_proof"), ("DOCS_ROLLBACK", "docs_rollback"),
        ("DOCS_PRIVATE_WITHDRAW", "docs_private_withdraw"),
    )
    return (guard(body) == "always() && " + guard(apply) and "    needs: [apply]\n" in body and
            "    permissions: {}\n" in body and "uses:" not in body and "secrets" not in body and
            len(re.findall(r"(?m)^      - ", body)) == 1 and
            "APPLY_RESULT: ${{ needs.apply.result }}" in block and
            all(f"{name}: ${{{{ needs.apply.outputs.{output} }}}}" in block for name, output in bindings))


def docs_result(text, outputs, apply_result="success"):
    # Execute the actual verdict script with the actual job-output bindings.
    item = step_model(job_model(job_in(text, "docs-proof"), "docs-proof"), "Require the Docs proof")
    env = {"PATH": os.environ["PATH"]}
    for name, value in item["env"].items():
        if value == "${{ needs.apply.result }}":
            env[name] = apply_result
            continue
        match = re.fullmatch(r"\$\{\{ needs\.apply\.outputs\.([a-z_]+) \}\}", value)
        if not match:
            raise ValueError(f"unsupported Docs output binding: {name}")
        env[name] = outputs.get(match.group(1), "")
    return run_actions_script(item["run"], env=env, cwd=None, shell=item.get("shell")).returncode == 0


require(docs_result_contract(workflow), "Docs result job must be credentialless and depend only on apply")
private_result = dict(docs_public="false", docs_ready="true", docs_audience="success", docs_enabled="true",
                      docs_auth="success", docs_proof="success", docs_public_origin="skipped",
                      docs_public_deploy="skipped", docs_public_proof="skipped", docs_rollback="skipped",
                      docs_private_withdraw="success")
public_result = dict(docs_public="true", docs_ready="true", docs_audience="skipped", docs_enabled="",
                     docs_auth="skipped", docs_proof="skipped", docs_public_origin="success",
                     docs_public_deploy="success", docs_public_proof="success", docs_rollback="skipped",
                     docs_private_withdraw="skipped")
for output, expected in (
    (private_result, True),
    (private_result | dict(docs_ready="false", docs_audience="skipped", docs_enabled="",
                           docs_auth="skipped", docs_proof="skipped", docs_private_withdraw="skipped"), True),
    (private_result | dict(docs_enabled="false", docs_auth="skipped", docs_proof="skipped",
                           docs_private_withdraw="skipped"), True),
    (private_result | dict(docs_auth="failure"), False),
    (private_result | dict(docs_proof="failure"), False),
    (private_result | dict(docs_private_withdraw="failure"), False),
    (private_result | dict(docs_private_withdraw="skipped"), False),
    (public_result, True),
    (public_result | dict(docs_public_origin="failure", docs_public_deploy="skipped",
                          docs_public_proof="skipped", docs_rollback="success"), False),
    (public_result | dict(docs_public_deploy="failure", docs_public_proof="skipped", docs_rollback="success"), False),
    (public_result | dict(docs_public_proof="failure", docs_rollback="success"), False),
    (public_result | dict(docs_public_proof="failure", docs_rollback="failure"), False),
    (public_result | dict(docs_rollback="failure"), False),
    ({}, False),
):
    require(docs_result(workflow, output) == expected, f"incorrect Docs verdict: {output}")
require(not docs_result(workflow, public_result, "failure"), "failed apply cannot yield a successful Docs verdict")


STATUS = re.compile(r"\b(?:success|failure|cancelled|always)\(\)")
REFERENCE = re.compile(r"\b(?:success|failure|cancelled|always)\(\)|\b(?:env|steps|github|needs)\.[A-Za-z0-9_.-]+|\b[A-Za-z]+\(")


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


def replay_apply(body, failing=(), *, ready="true", enabled="true", public="true", docs_public="false",
                 try_ready="true", outputs_on_failure=(), mode="closed", docs_pipeline="off", docs_on_demand="false",
                 docs_pin_generation="", docs_terraform="changed"):
    """Replay the parsed apply job with injected step results: guards, masking and outputs."""
    job = job_model(body, "apply")
    failed, outcomes, outputs, ran = False, {}, {}, []
    env = {"TF_VAR_try_accounts_ready": try_ready, "TF_VAR_docs_accounts_ready": ready,
           "TF_VAR_docs_pin_generation": docs_pin_generation}
    produced = {
        "public_gate": {"public": public},
        "docs_gate": {"public": docs_public, "has_image": enabled, "pipeline": docs_pipeline, "on_demand": docs_on_demand},
        "docs_pipeline_audiences": {"builder": "https://builder.run.app", "worker": "https://worker.run.app"},
        "docs_builder_auth": {"id_token": "fake-builder-token"},
        "docs_worker_auth": {"id_token": "fake-worker-token"},
        "docs_preapply_audience": {"worker": "https://worker.run.app"},
        "docs_preapply_auth": {"id_token": "fake-worker-token"},
        "docs_ondemand_auth": {"id_token": "fake-worker-token"},
        "docs_activation": {"activation": "false"},
        "docs_scope": {"terraform": docs_terraform},
        "checked_apply": {"started": "true"},
        "try_release": {"mode": mode, "quarantine": "false" if mode == "zero-downtime" else "true"},
        "try_audiences": {"front": "https://iyi-try.example.run.app",
                          "guides": "https://iyi-guides.example.run.app",
                          "proof": "https://iyi-try-proof.example.run.app" if mode == "zero-downtime" else ""},
        "try_proof_auth": {"id_token": "fake-try-token"},
        "guides_proof_auth": {"id_token": "fake-guides-token"},
        "try_compat_auth": {"id_token": "fake-compat-token"},
        "docs_audience": {"enabled": enabled, "url": "https://iyi-docs-example-uc.a.run.app"},
        "docs_proof_auth": {"id_token": "fake-token"},
        "docs_public_origin": {"url": "https://iyi-docs-example-uc.a.run.app"},
        "docs_public_origin_check": {},
        "docs_public_deploy": {},
        "docs_public_proof": {},
        "docs_containment_auth": {},
        "docs_rollback": {},
        "docs_private_withdraw": {},
    }
    for item in job["steps"]:
        name = item.get("name") or item.get("uses")
        ident = item.get("id")
        expression = item.get("if")
        if expression is not None:
            expression = re.sub(r"\A\$\{\{ (.*) \}\}\Z", r"\1", expression, flags=re.S)
        values = {"success()": not failed, "failure()": failed, "cancelled()": False, "always()": True}
        values.update({f"env.{key}": value for key, value in env.items()})
        values.update({f"steps.{key}.outcome": value for key, value in outcomes.items()})
        for key, fields in produced.items():
            values.setdefault(f"steps.{key}.outcome", "skipped")
            for field in fields:
                values[f"steps.{key}.outputs.{field}"] = outputs.get(key, {}).get(field, "")
        if not (step_condition(expression, values) if expression is not None else not failed):
            if ident:
                outcomes[ident] = "skipped"
            continue
        ran.append(name)
        bindings = "\n".join(_strings({key: value for key, value in item.items() if key != "if"}))
        refs = re.findall(r"\$\{\{ (steps\.[A-Za-z0-9_]+\.outputs\.[A-Za-z0-9_]+) \}\}", bindings)
        optional = {
            ("Recover Try release after failed or cancelled run", "steps.try_release.outputs.mode"),
            ("Roll back unproved Docs", "steps.docs_public_origin.outputs.url"),
            ("Restore private Docs Hosting", "steps.docs_audience.outputs.url"),
        }
        missing = any(not values.get(ref) and (name, ref) not in optional for ref in refs)
        outcome = "failure" if name in failing or ident in failing or missing else "success"
        if ident:
            outcomes[ident] = outcome
            if outcome == "success" or ident in outputs_on_failure or (ident == "checked_apply" and outcome == "failure"):
                outputs[ident] = produced.get(ident, {})
        failed = failed or (outcome == "failure" and not masks_failure(item))
    job_outputs = {}
    for key, expression in job.get("outputs", {}).items():
        match = re.fullmatch(r"\$\{\{ ([A-Za-z0-9_.]+) \}\}", expression)
        if not match:
            raise ValueError(f"unsupported apply output: {key}")
        parts = match.group(1).split(".")
        if parts[0] == "env" and len(parts) == 2:
            job_outputs[key] = env.get(parts[1], "")
        elif parts[0] == "steps" and len(parts) == 3 and parts[2] == "outcome":
            job_outputs[key] = outcomes.get(parts[1], "skipped")
        elif parts[0] == "steps" and len(parts) == 4 and parts[2] == "outputs":
            job_outputs[key] = outputs.get(parts[1], {}).get(parts[3], "")
        else:
            raise ValueError(f"unsupported apply output: {key}")
    return "failure" if failed else "success", ran, job_outputs


OPEN = "Open Try and Guides to anonymous callers"
CLOSE = "Recover Try release after failed or cancelled run"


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
    ((), {"docs_pipeline": "dark"}, OK),
    (("Attest docs builder revision",), {"docs_pipeline": "dark"}, TRY_FAILED),
    (("Check docs worker publication",), {"docs_pipeline": "dark"}, TRY_FAILED),
    (("docs_worker_auth",), {"docs_pipeline": "dark"}, TRY_FAILED),
    (("docs_preapply_auth",), {"docs_pipeline": "on"}, TRY_FAILED),
    ((), {"docs_public": "true"}, OK),
    (("docs_public_origin",), {"docs_public": "true"}, DOCS_FAILED),
    (("docs_public_origin_check",), {"docs_public": "true"}, DOCS_FAILED),
    (("docs_public_deploy",), {"docs_public": "true"}, DOCS_FAILED),
    (("docs_public_proof",), {"docs_public": "true"}, DOCS_FAILED),
    (("docs_public_proof", "docs_rollback"), {"docs_public": "true"}, DOCS_FAILED),
    (("docs_private_withdraw",), {}, DOCS_FAILED),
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
    if not all(replay(text, failing, **kwargs)[0] == expected for failing, kwargs, expected in SCENARIOS):
        return False
    body = job_in(text, "apply")
    _, ran, _ = replay_apply(body, ("docs_gate",))
    if "Reconcile and classify Try release" in ran or "Roll back unproved Docs" in ran:
        return False
    for mode in ("closed", "zero-downtime"):
        result, ran, outputs = replay_apply(body, docs_public="true", mode=mode)
        if result != "success" or "Roll back unproved Docs" in ran or outputs["docs_public_proof"] != "success":
            return False
        for failure in ("docs_public_origin", "docs_public_deploy", "docs_public_proof", "checked_apply"):
            result, ran, outputs = replay_apply(body, (failure,), docs_public="true", mode=mode)
            if "Roll back unproved Docs" not in ran or outputs["docs_rollback"] != "success":
                return False
            if failure != "checked_apply" and (result != "success" or CLOSE in ran or "Deploy Hosting" not in ran):
                return False
        for failures in (("docs_public_proof", "docs_rollback"),
                         ("docs_public_proof", "docs_containment_auth")):
            result, ran, outputs = replay_apply(body, failures, docs_public="true", mode=mode)
            expected_rollback = "failure" if "docs_rollback" in failures else "success"
            if (result != "success" or CLOSE in ran or "Roll back unproved Docs" not in ran or
                    outputs["docs_rollback"] != expected_rollback):
                return False
        for failure in ("checked_apply", "Run updated Packs catalog job", "Deploy Hosting",
                        "docs_public_origin", "docs_public_origin_check"):
            _, ran, outputs = replay_apply(body, (failure,), docs_public="true",
                                           docs_terraform="unchanged", mode=mode)
            if "Roll back unproved Docs" in ran or outputs["docs_rollback"] != "skipped":
                return False
            for scope in ("changed", ""):
                _, ran, outputs = replay_apply(body, (failure,), docs_public="true",
                                               docs_terraform=scope, mode=mode)
                if "Roll back unproved Docs" not in ran or outputs["docs_rollback"] != "success":
                    return False
        for failure in ("docs_public_deploy", "docs_public_proof"):
            result, ran, outputs = replay_apply(body, (failure,), docs_public="true",
                                                docs_terraform="unchanged", mode=mode)
            if result != "success" or "Roll back unproved Docs" not in ran or outputs["docs_rollback"] != "success":
                return False
        result, ran, _ = replay_apply(body, ("docs_scope",), docs_public="true", mode=mode)
        if result != "failure" or "Apply checked plan" in ran or "Roll back unproved Docs" in ran:
            return False
        result, ran, outputs = replay_apply(body, ("docs_private_withdraw",), mode=mode)
        if (result != "success" or CLOSE in ran or "Restore private Docs Hosting" not in ran or
                outputs["docs_private_withdraw"] != "failure"):
            return False
    return True

require(scenarios_hold(workflow), "Docs and Try workflow failure isolation replay failed")
# A dark pipeline may only create its worker after DB credential provisioning.
scope_body = job_in(workflow, "apply")
provision = scope_body.index("- name: Provision docs database credentials")
apply_at = scope_body.index("- name: Apply checked plan")
require(provision < apply_at and
        "steps.docs_gate.outputs.pipeline != 'off'" in scope_body[provision:apply_at],
        "Docs DB provisioning must precede dark pipeline apply")
_, ran, outputs = replay_apply(scope_body, ("Provision docs database credentials",),
                               docs_public="true", docs_pipeline="dark", docs_terraform="unchanged")
require("Apply checked plan" not in ran and "Roll back unproved Docs" not in ran,
        "failed Docs DB provisioning must stop apply without withdrawing public Docs")
for old, new in (
    (" && (steps.docs_scope.outputs.terraform != 'unchanged' || steps.docs_public_deploy.outcome != 'skipped')", ""),
    ("steps.docs_scope.outputs.terraform != 'unchanged'", "steps.docs_scope.outputs.terraform == 'changed'"),
    (" || steps.docs_public_deploy.outcome != 'skipped'", ""),
):
    mutant = workflow.replace(old, new, 1)
    require(mutant != workflow and not scenarios_hold(mutant), "undetected containment mutant: " + old)

# After rollback Hosting has no rewrite. A normal deploy must verify the origin,
# restore Hosting, and only then call the public host.
_, ran, outputs = replay_apply(job_in(workflow, "apply"), docs_public="true", docs_pipeline="on")
recovery_steps = ("Verify Docs origin before Hosting", "Deploy public Docs Hosting", "Check public docs routes", "Prove public Docs")
require(all(name in ran for name in recovery_steps) and
        [ran.index(name) for name in recovery_steps] == sorted(ran.index(name) for name in recovery_steps) and
        outputs["docs_public_proof"] == "success", "Docs Hosting recovery order failed")
_, ran, _ = replay_apply(job_in(workflow, "apply"), ("docs_public_origin_check",), docs_public="true", docs_pipeline="on")
require("Deploy public Docs Hosting" not in ran and "Roll back unproved Docs" in ran,
        "unhealthy authenticated origin must not restore the rewrite")
result, ran, _ = replay_apply(job_in(workflow, "apply"), docs_public="true", docs_pipeline="on", docs_on_demand="true")
require(result == "success" and "Check on-demand documentation" in ran,
        "on-demand smoke must receive its WIF action token")
result, ran, _ = replay_apply(job_in(workflow, "apply"), ("docs_ondemand_auth",),
                              docs_public="true", docs_pipeline="on", docs_on_demand="true")
require(result == "failure" and "Check on-demand documentation" not in ran,
        "on-demand smoke must not run without a minted token")
result, ran, _ = replay_apply(job_in(workflow, "apply"), docs_public="true", docs_pipeline="on",
                              docs_pin_generation="previous")
require(result == "success" and "Check published docs before apply" in ran and
        "Check pre-apply docs worker" not in ran,
        "pinned recovery must validate the selected store without requiring the old worker")

state, output = replay(workflow, ("docs_proof_auth",), outputs_on_failure=("docs_proof_auth",))
require(state == DOCS_FAILED and output["docs_auth"] == "failure" and output["docs_proof"] == "success",
        "an auth failure remains fatal to Docs even if it wrote a token and the proof succeeded")
print("replay: Docs audience, auth and proof failures keep Try open but fail Docs; Try failures close it")

# Every mutant changes the real YAML and must break an actual replay scenario.
for description, old, new in (
    ("unmasked Docs audience", "        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}\n        continue-on-error: true\n",
     "        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}\n"),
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
    ("verdict accepts failed auth", "false/true/success/true/success/success/skipped/skipped/skipped/skipped/success)",
     "false/true/success/true/*/success/skipped/skipped/skipped/skipped/success)"),
    ("verdict accepts failed proof", "false/true/success/true/success/success/skipped/skipped/skipped/skipped/success)",
     "false/true/success/true/success/*/skipped/skipped/skipped/skipped/success)"),
    ("rollback skips failed apply",
     "always() && steps.docs_gate.outputs.public == 'true' && steps.checked_apply.outputs.started == 'true'",
     "success() && steps.docs_gate.outputs.public == 'true' && steps.checked_apply.outputs.started == 'true'"),
    ("rollback reverses proof condition", "steps.docs_public_proof.outcome != 'success' }}\n        timeout-minutes:",
     "steps.docs_public_proof.outcome == 'success' }}\n        timeout-minutes:"),
    ("public verdict accepts failed proof", "true/true/skipped//skipped/skipped/success/success/success/skipped/skipped)",
     "true/true/skipped//skipped/skipped/success/success/*/success/skipped)"),
    ("private verdict accepts failed withdrawal", "false/true/success/true/success/success/skipped/skipped/skipped/skipped/success)",
     "false/true/success/true/success/success/skipped/skipped/skipped/skipped/*)"),
):
    mutant = workflow.replace(old, new, 1)
    require(mutant != workflow and not scenarios_hold(mutant), f"undetected workflow mutant: {description}")
    print(f"mutation detected: {description}")


def no_run_expressions(text):
    """Accept only canonical workflow keys and inspect all run scalars."""
    # Only the credential-free validation step may select the pinned stoop shell.
    text = re.sub(r"(?ms)(^      - name: Validate without cloud credentials\n(?:(?!      - )[^\n]*\n)*?)        shell: stoop sh \{0\}\n", r"\1", text, count=1)
    block_indent, block_key = None, None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if block_indent is not None and indent > block_indent:
            if block_key == "run" and "${{" in line:
                return False
            continue
        block_indent, block_key = None, None
        if stripped.startswith("#"):
            continue
        if "\t" in line[:len(line) - len(line.lstrip())]:
            return False
        match = re.fullmatch(r"( *)(- )?([A-Za-z_][A-Za-z0-9_-]*):(?: +(.*))?", line)
        if not match:
            return False
        spaces, dash, key, value = match.groups()
        value = value or ""
        if key in ("shell", "defaults") or value.startswith(("&", "*", "!", "?", "%", "@", "`")):
            return False
        if value.startswith("{") and value != "{}":
            return False
        if value.startswith("[") and not re.fullmatch(r"\[[A-Za-z0-9_., -]*\]", value):
            return False
        if key == "run" and "${{" in value:
            return False
        if re.fullmatch(r"[|>][+-]?[1-9]?[+-]?(?: +#.*)?", value):
            block_indent = len(spaces) + (2 if dash else 0)
            block_key = key
    return True


def mode_paths_hold(body):
    legacy = ("Close Try and Guides to anonymous callers before deploy", "Release Try traffic pins",
              "Prove private Try previews", OPEN, "Smoke anonymous Try and Guides")
    staged = ("Pin Try traffic", "Stage Try release candidates", "Release Try runner",
              "Release Try front", "Release Guides", "Commit Try release", "Smoke published Try and Guides routes")
    for mode in ("closed", "zero-downtime"):
        result, ran, outputs = replay_apply(body, mode=mode)
        expected, excluded = (legacy, staged) if mode == "closed" else (staged, legacy)
        if (result != "success" or outputs.get("try_mode") != mode or
                any(name not in ran for name in expected) or any(name in ran for name in excluded) or
                [ran.index(name) for name in expected] != sorted(ran.index(name) for name in expected)):
            return False
    return True


require(no_run_expressions(workflow), "workflow expressions cannot be interpolated inside shell commands")
require(run_scalars_clean(workflow), "decoded run scripts must not carry Actions expressions")
require(mode_paths_hold(apply), "closed and zero-downtime release paths differ from their contracts")
for mode in ("closed", "zero-downtime"):
    expected_open = mode == "closed"
    for failure in ("docs_audience", "docs_proof_auth", "docs_proof"):
        state, _ = replay(workflow, (failure,), mode=mode)
        require(state == dict(opened=expected_open, closed=False, apply="success", recovery=False, docs=False),
                f"Docs failure affected Try in {mode}: {failure}")
    for failure in ("Apply checked plan", "Deploy Hosting"):
        state, _ = replay(workflow, (failure,), mode=mode)
        require(state == TRY_FAILED, f"Try failure skipped recovery in {mode}: {failure}")
    print(f"replay: {mode} release order and Docs isolation")


def changed_step(text, name, old, new):
    pattern = rf"(?ms)^      - name: {re.escape(name)}\n.*?(?=^      - (?:name|uses):|\Z)"
    match = re.search(pattern, text)
    require(match is not None and old in match.group(0), f"mutation anchor missing in {name}: {old}")
    return text[:match.start()] + match.group(0).replace(old, new, 1) + text[match.end():]


def move_before(text, name, target):
    pattern = rf"(?ms)^      - name: {re.escape(name)}\n.*?(?=^      - (?:name|uses):|\Z)"
    match = re.search(pattern, text)
    require(match is not None, f"missing step to move: {name}")
    block = match.group(0)
    text = text[:match.start()] + text[match.end():]
    point = text.find(f"      - name: {target}\n")
    require(point >= 0, f"missing step target: {target}")
    return text[:point] + block + text[point:]


closed_if = "if: ${{ steps.try_release.outputs.mode != 'zero-downtime' }}"
open_if = ("if: ${{ success() && steps.public_gate.outputs.public == 'true' && "
           "steps.try_release.outputs.mode != 'zero-downtime' }}")
main_tip = 'bash scripts/main-tip.sh --require "$GITHUB_SHA"'
mutants = []
for name, guard_text in (
    ("Close Try and Guides to anonymous callers before deploy", closed_if),
    (OPEN, open_if), ("Smoke anonymous Try and Guides", open_if),
):
    mutant = changed_step(workflow, name, guard_text, "if: ${{ success() }}")
    mutants.append((f"{name} reachable in zero-downtime mode", mutant))
    require(not mode_paths_hold(job_in(mutant, "apply")), f"replay missed reachable step: {name}")

for name, target in (
    ("Create and check plan", "Pin Try traffic"),
    ("Stage Try release candidates", "Apply checked plan"),
    ("Release Try front", "Release Try runner"),
    ("Deploy Hosting", "Commit Try release"),
    ("Smoke published Try and Guides routes", "Deploy Hosting"),
    ("Create and check plan", "Release Try traffic pins"),
    ("Read Docs proof audience", "Prove private Try previews"),
):
    mutants.append((f"{name} moved before {target}", move_before(workflow, name, target)))
mutants.append(("unpin omitted", changed_step(workflow, "Release Try traffic pins",
                                               "python3 scripts/try-rollout.py unpin", "true")))
for name in ("Reconcile and classify Try release", "Close Try and Guides to anonymous callers before deploy",
             "Release Try traffic pins", "Pin Try traffic", "Stage Try release candidates", "Release Try runner"):
    mutants.append((f"main-tip check removed from {name}", changed_step(workflow, name, main_tip, "true")))
mutants.append(("main-tip check removed from reconciliation quarantine",
                changed_step(workflow, "Reconcile and classify Try release",
                             'if [[ "$quarantine" == true ]]; then\n            ' + main_tip,
                             'if [[ "$quarantine" == true ]]; then\n            true')))
for name in ("Release Try front", "Release Guides", "Commit Try release"):
    block = step(apply, name)
    run_line = re.search(r"(?m)^        run: (.+)$", block).group(0)
    replacement = ("        run: |\n          " + main_tip + "\n" +
                   ("          " + run_line.removeprefix("        run: ") if run_line != "        run: |" else ""))
    mutants.append((f"main-tip check added to {name}", changed_step(workflow, name, run_line, replacement)))
for old, new in (("zero-downtime) traffic=pinned", "zero-downtime) traffic=any"),
                 ("closed|disabled) traffic=any", "closed|disabled) traffic=pinned")):
    mutants.append((f"wrong plan traffic: {old}", changed_step(workflow, "Create and check plan", old, new)))
mutants.append(("compatibility token scoped to wrong service",
                workflow.replace("id_token_audience: ${{ steps.try_audiences.outputs.proof }}",
                                 "id_token_audience: ${{ steps.try_audiences.outputs.front }}", 1)))
mutants.append(("precommit smoke checks Hosting",
                changed_step(workflow, "Commit Try release", "try-public.sh smoke-direct", "try-public.sh smoke")))
mutants.append(("published route smoke omitted",
                changed_step(workflow, "Smoke published Try and Guides routes",
                             "bash scripts/try-public.sh smoke-hosting", "true")))
mutants.append(("published route smoke runs in closed mode",
                changed_step(workflow, "Smoke published Try and Guides routes",
                             "mode == 'zero-downtime'", "mode != 'zero-downtime'")))

for description, mutant in mutants:
    require(mutant != workflow and not public_release_contract(job_in(mutant, "apply")),
            f"undetected rollout mutant: {description}")
    print(f"mutation detected: {description}")

for name in ("Recover Try release after failed or cancelled run", "Recover Try release after failed apply"):
    mutant = changed_step(workflow, name, "bash scripts/try-recover.sh", "bash scripts/try-quarantine.sh")
    contract = containment_contract if name.endswith("cancelled run") else recovery_contract
    mutated_job = job_in(mutant, "apply" if name.endswith("cancelled run") else "recover-failed-apply")
    require(not contract(mutated_job), f"recovery helper substitution survived: {name}")
    print(f"mutation detected: recovery helper removed from {name}")
    original = "run: bash scripts/try-recover.sh" + (" --job" if name.endswith("failed apply") else "")
    replacement = "run: |\n          " + main_tip + "\n          bash scripts/try-recover.sh"
    if name.endswith("failed apply"):
        replacement += " --job"
    mutant = changed_step(workflow, name, original, replacement)
    mutated_job = job_in(mutant, "apply" if name.endswith("cancelled run") else "recover-failed-apply")
    require(not contract(mutated_job), f"main-tip check must not block owned rollback: {name}")
    print(f"mutation detected: main-tip check added before {name}")

interpolated = changed_step(workflow, "Release Try front", "release iyi-try",
                            "release ${{ github.event.head_commit.message }}")
require(not no_run_expressions(interpolated), "inline workflow interpolation escaped the run check")
interpolated = changed_step(workflow, "Pin Try traffic", "python3 scripts/try-rollout.py begin",
                            "echo '${{ github.event.head_commit.message }}'")
require(not no_run_expressions(interpolated), "multiline workflow interpolation escaped the run check")
print("mutation detected: workflow expression in inline and multiline commands")


def try_mode_binding(expression, *, produced, outputs_lost):
    """IYI_TRY_MODE as Actions binds it: classify's output, unless the apply job's outputs were lost."""
    if expression == "${{ steps.try_release.outputs.mode }}":
        return produced
    if expression == "${{ needs.apply.outputs.try_mode }}":
        return "" if outputs_lost else produced
    require("${{" not in expression, f"unmodeled IYI_TRY_MODE binding: {expression}")
    return expression


def exercise_reconciliation(script, *, flag='{"zero_downtime": false}', status=0,
                            quarantine=False, reason="no active release", bad_verdict=False, tip_fail_at=0,
                            fault_stage="", fault="", missing_mode=False, recovery_entry=None,
                            classify_raw="", lose_outputs=False, recover_body=None):
    """Execute the workflow shell with a fake driver and the real flag parser."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "deploy").mkdir()
        (root / "scripts").mkdir()
        (root / "deploy/try-release.json").write_text(flag, encoding="utf-8")
        log, output = root / "calls", root / "output"
        output.write_text("", encoding="utf-8")
        log.write_text("", encoding="utf-8")
        (root / "scripts/main-tip.sh").write_text('''#!/bin/bash
echo main-tip >> "$CALLS"
count=$(grep -cx main-tip "$CALLS")
[[ "$count" != "$TIP_FAIL_AT" ]]
''', encoding="utf-8")
        (root / "scripts/try-quarantine.sh").write_text('echo quarantine >> "$CALLS"\n', encoding="utf-8")
        (root / "scripts/try-rollout.py").write_text('''\
import json, os, runpy, sys
from pathlib import Path
with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
    calls.write(sys.argv[1] + "\\n")
rollout = runpy.run_path(os.environ["REAL_ROLLOUT"])
if sys.argv[1] == os.environ["CASE_FAULT_STAGE"]:
    fixture = runpy.run_path(os.environ["ROLLOUT_TEST"])
    r = fixture["r"]
    class FaultCloud(fixture["FakeCloud"]):
        def get_object(self, name):
            if name == r.ACTIVE:
                real = r.Cloud()
                def request(method, url, body=None):
                    with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
                        calls.write("gcs-" + os.environ["CASE_FAULT"] + "\\n")
                    if os.environ["CASE_FAULT"] == "503":
                        raise r.CloudError("injected 503", 503)
                    return {"x-goog-generation": "1"}, b"not JSON"
                real.request = request
                return real.get_object(name)
            return super().get_object(name)
    sys.exit(r.main(sys.argv[1:], cloud=FaultCloud(), env=os.environ, root=Path.cwd()))
if sys.argv[1] == "classify" and os.environ["CASE_MISSING_MODE"] == "true":
    sys.exit(0)
try:
    enabled = rollout["read_flag"](Path.cwd())
except Exception:
    enabled = False
    status = 1
    reason = "state unknown"
    quarantine = False
else:
    status = int(os.environ["CASE_STATUS"])
    reason = os.environ["CASE_REASON"]
    quarantine = os.environ["CASE_QUARANTINE"] == "true"
if sys.argv[1] == "reconcile":
    value = {"quarantine": quarantine, "reason": reason, "unverifiable": ["failed"] if status else []}
    if os.environ["CASE_BAD_VERDICT"] == "true":
        value = {"quarantine": "yes"}
    Path(sys.argv[-1]).write_text(json.dumps(value), encoding="utf-8")
    sys.exit(status)
if sys.argv[1] == "recover":
    with open(os.environ["CALLS"], "a", encoding="utf-8") as calls:
        calls.write("mode=" + os.environ.get("IYI_TRY_MODE", "") + "\\n")
    fixture = runpy.run_path(os.environ["ROLLOUT_TEST"])
    sys.exit(rollout["main"](sys.argv[1:], cloud=fixture["FakeCloud"](), env=os.environ, root=Path.cwd()))
if sys.argv[1] == "classify":
    mode = "zero-downtime" if enabled else "closed"
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(os.environ["CASE_CLASSIFY_RAW"] or ("mode=" + mode + "\\n"))
    sys.exit(0)
sys.exit(2)
''', encoding="utf-8")
        env = os.environ | {
            "CALLS": str(log), "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(root),
            "GITHUB_SHA": "a" * 40, "REAL_ROLLOUT": str(Path("scripts/try-rollout.py").resolve()),
            "CASE_STATUS": str(status), "CASE_QUARANTINE": str(quarantine).lower(),
            "TIP_FAIL_AT": str(tip_fail_at),
            "CASE_REASON": reason, "CASE_BAD_VERDICT": str(bad_verdict).lower(),
            "ROLLOUT_TEST": str(Path("scripts/test-try-rollout.py").resolve()),
            "CASE_FAULT_STAGE": fault_stage, "CASE_FAULT": fault,
            "CASE_MISSING_MODE": str(missing_mode).lower(),
            "CASE_CLASSIFY_RAW": classify_raw,
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
            "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
            "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PUBLIC": "true",
            "TF_VAR_try_accounts_ready": "true",
        }
        result = run_actions_script(script, env=env, cwd=root)
        calls = log.read_text(encoding="utf-8").splitlines()
        produced = output.read_text(encoding="utf-8")
        if recovery_entry is None:
            return result.returncode, calls, produced

        (root / "deploy/try-guides.json").write_text('{"public": true}', encoding="utf-8")
        (root / "scripts/try-recover.sh").symlink_to(Path("scripts/try-recover.sh").resolve())
        (root / "bin").mkdir()
        for name in ("gcloud", "gsutil", "curl"):
            command = root / "bin" / name
            command.write_text('#!/bin/bash\necho forbidden-cloud >> "$CALLS"\nexit 97\n', encoding="utf-8")
            command.chmod(0o755)
        env["PATH"] = str(root / "bin") + os.pathsep + os.environ["PATH"]
        produced_modes = [line[5:] for line in produced.splitlines() if line.startswith("mode=")]
        produced_mode = produced_modes[-1] if produced_modes else ""
        if recovery_entry == "in-job":
            job_env = apply_model.get("env", {})
            steps = [step_model(apply_model, "Recover Try release after failed or cancelled run")]
        else:
            job = job_model(recover if recover_body is None else recover_body, "recover-failed-apply")
            job_env = job.get("env", {})
            steps = job["steps"]
        recovery_output = ""
        recovery_status = None
        for item in steps:
            if "run" not in item:
                continue
            bound = {**job_env, **item.get("env", {})}
            step_env = {key: value for key, value in env.items() if key != "IYI_TRY_MODE"}
            if "IYI_TRY_MODE" in bound:
                step_env["IYI_TRY_MODE"] = try_mode_binding(bound["IYI_TRY_MODE"], produced=produced_mode,
                                                            outputs_lost=lose_outputs)
            recovery_result = run_actions_script(item["run"], env=step_env, cwd=root, shell=item.get("shell"))
            recovery_output += recovery_result.stdout
            recovery_status = recovery_result.returncode
            if recovery_status:
                break
        after = log.read_text(encoding="utf-8").splitlines()[len(calls):]
        return result.returncode, calls, produced, recovery_status, recovery_output, after


reconcile_script = step_model(apply_model, "Reconcile and classify Try release")["run"]
def reconcile_tip_contract(script):
    status, calls, _ = exercise_reconciliation(script, tip_fail_at=1)
    if status == 0 or calls != ["main-tip"]:
        return False
    status, calls, _ = exercise_reconciliation(script, flag='{"zero_downtime": true}',
                                               quarantine=True, tip_fail_at=2)
    return status != 0 and calls == ["main-tip", "reconcile", "main-tip"]


require(reconcile_tip_contract(reconcile_script), "reconciliation must stop on either stale main check")
tip_command = 'bash scripts/main-tip.sh --require "$GITHUB_SHA"'
first_ignored = reconcile_script.replace(tip_command, tip_command + " || true", 1)
second_anchor = 'if [[ "$quarantine" == true ]]; then\n  ' + tip_command
second_ignored = reconcile_script.replace(second_anchor, second_anchor + " || true", 1)
require(first_ignored != reconcile_script and not reconcile_tip_contract(first_ignored),
        "ignored first reconciliation main-tip failure must be rejected")
require(second_ignored != reconcile_script and not reconcile_tip_contract(second_ignored),
        "ignored quarantine main-tip failure must be rejected")
print("mutation detected: ignored reconciliation main-tip failures")
# Actions runs an unconfigured run step as `bash -e` without pipefail, so a pipe after a failing
# main-tip check reports cat's status and the step carries on into reconciliation or quarantine.
first_piped = reconcile_script.replace(tip_command, tip_command + " | cat", 1)
require(first_piped != reconcile_script and not reconcile_tip_contract(first_piped),
        "pipeline after the first reconciliation main-tip check survived")
second_piped = reconcile_script.replace(second_anchor, second_anchor + " | cat", 1)
require(second_piped != reconcile_script and not reconcile_tip_contract(second_piped),
        "pipeline after the quarantine main-tip check survived")
print("mutation detected: pipelines after failing reconciliation main-tip checks")
# The run shell itself: an unconfigured step is bash -e without pipefail, so a pipe hides the failing
# command, while a step that names bash keeps pipefail and stops at it.
piped = run_actions_script("false | true\necho reached\n", env=os.environ, cwd=None)
named = run_actions_script("false | true\necho reached\n", env=os.environ, cwd=None, shell="bash")
require(piped.returncode == 0 and "reached" in piped.stdout and named.returncode != 0 and "reached" not in named.stdout,
        "unconfigured run steps must use bash -e without pipefail, and shell: bash must keep pipefail")
print("replay: unconfigured run steps use bash -e without pipefail")
status, calls, output = exercise_reconciliation(reconcile_script)
require(status == 0 and calls == ["main-tip", "reconcile", "classify"] and output == "mode=closed\n",
        "the first closed reconciliation must make no quarantine write")
status, calls, _ = exercise_reconciliation(reconcile_script, flag='{"zero_downtime": true}', status=1,
                                            quarantine=True, reason="rollback incomplete")
require(status == 1 and calls == ["main-tip", "reconcile", "main-tip", "quarantine"],
        "a failed rollback's quarantine verdict must be consumed before refusing")
discarded = reconcile_script.replace(' || status=$?', '', 1)
status, calls, _ = exercise_reconciliation(discarded, flag='{"zero_downtime": true}', status=1,
                                          quarantine=True, reason="rollback incomplete")
require(status != 0 and "quarantine" not in calls, "the discarded-verdict mutant must expose the omission")
print("mutation detected: failed reconciliation exits before consuming its quarantine verdict")
status, calls, output = exercise_reconciliation(reconcile_script, status=1, quarantine=False,
                                                reason="rollback unverifiable")
require(status == 0 and calls == ["main-tip", "reconcile", "main-tip", "quarantine", "classify"] and
        output == "mode=closed\n", "a disabled flag must quarantine before closed convergence")
for flag, reason, bad_verdict in (
    ('{"zero_downtime": true}', "rollback unverifiable", False),
    ('{"zero_downtime": false}', "state unknown", False),
    ('{"zero_downtime": false}', "rollback incomplete", True),
    ('{"zero_downtime": "true"}', "no active release", False),
    ('{"zero_downtime": false, "zero_downtime": true}', "no active release", False),
):
    status, calls, _ = exercise_reconciliation(reconcile_script, flag=flag, status=1,
                                              reason=reason, bad_verdict=bad_verdict)
    require(status != 0 and "classify" not in calls, f"unsafe reconciliation continued: {flag}, {reason}")

def pre_release_failure_holds(body):
    result, ran, outputs = replay_apply(body, ("try_release",), mode="")
    return (result == "failure" and outputs["try_mode"] == "" and
            CLOSE in ran and "Apply checked plan" not in ran and
            "Close Try and Guides to anonymous callers before deploy" not in ran and
            "Release Try traffic pins" not in ran and "Pin Try traffic" not in ran)


expected_verdict = {"quarantine": False, "reason": "no transaction started by this run", "unverifiable": []}
for stage in ("reconcile", "classify"):
    for fault in ("503", "malformed"):
        for entry in ("in-job", "standalone"):
            status, calls, output, recover_status, recover_output, after = exercise_reconciliation(
                reconcile_script, flag='{"zero_downtime": true}', fault_stage=stage, fault=fault,
                recovery_entry=entry)
            require(status != 0 and output == "" and calls[-1] == "gcs-" + fault,
                    f"{stage} {fault} must fail with an empty mode before later steps: {calls}, {output}")
            require(pre_release_failure_holds(apply),
                    f"{stage} {fault} must route to recovery without a deploy mutation")
            if entry == "in-job":
                as_expected = recover_status == 0 and json.loads(recover_output) == expected_verdict and not after
            else:
                as_expected = recover_status == 0 and after == ["recover", "mode="]
            require(as_expected,
                    f"{entry} recovery after {stage} {fault} was not as expected: {after}, {recover_output}")

for dependency in ("validate", "build"):
    results = ("failure", "success", "skipped") if dependency == "validate" else ("success", "failure", "skipped")
    require(recovery_runs(recover, *results), f"{dependency} failure must schedule standalone recovery")
    status, calls, output, recover_status, recover_output, after = exercise_reconciliation(
        "exit 1", flag='{"zero_downtime": true}', recovery_entry="standalone")
    require(status != 0 and output == "" and recover_status == 0 and after == ["recover", "mode="],
            f"standalone recovery after {dependency} failure must consult the driver: {after}")

def refuses_missing_mode(script):
    status, calls, output = exercise_reconciliation(script, flag='{"zero_downtime": true}', missing_mode=True)
    return status != 0 and output == "" and calls == ["main-tip", "reconcile", "classify"]


require(refuses_missing_mode(reconcile_script),
        "a successful classify command without a mode must fail before deploy mutations")
mode_check = reconcile_script.index("mode=$(grep '^mode=' \"$GITHUB_OUTPUT\" || true)")
without_check = (reconcile_script[:mode_check] +
                 reconcile_script[reconcile_script.index("esac\n", mode_check) + len("esac\n"):])
require(without_check != reconcile_script and not refuses_missing_mode(without_check),
        "a classify step that accepts a missing mode must be detected")
print("mutation detected: classify step accepts a missing mode")


def classify_refused(script, raw):
    status, calls, _ = exercise_reconciliation(script, flag='{"zero_downtime": true}', classify_raw=raw)
    return status != 0 and calls == ["main-tip", "reconcile", "classify"]


def classify_accepted(script, raw):
    status, calls, _ = exercise_reconciliation(script, flag='{"zero_downtime": true}', classify_raw=raw)
    return status == 0 and calls == ["main-tip", "reconcile", "classify"]


for raw in ("mode=closed\n", "mode=disabled\n", "mode=zero-downtime\n"):
    require(classify_accepted(reconcile_script, raw), f"a classified mode must pass reconciliation: {raw!r}")
for raw in ("mode=bogus\n", "mode=Zero-Downtime\n", "mode=zero-downtime \n", "mode=\n",
            "mode=closed\nmode=zero-downtime\n"):
    require(classify_refused(reconcile_script, raw), f"a mode outside the allow-list must be refused: {raw!r}")
accepts_any = reconcile_script.replace("mode=closed|mode=disabled|mode=zero-downtime) ;;", "mode=*) ;;", 1)
require(accepts_any != reconcile_script and not classify_refused(accepts_any, "mode=bogus\n"),
        "a classifier allow-list that accepts any nonempty mode must be detected")
print("mutation detected: classifier allow-list accepts any nonempty mode")


def lost_standalone_holds(body=None):
    """Classify wrote zero-downtime and the apply outputs were lost: standalone recovery consults the driver."""
    status, calls, output, recover_status, recover_output, after = exercise_reconciliation(
        reconcile_script, flag='{"zero_downtime": true}', recovery_entry="standalone", lose_outputs=True,
        recover_body=body)
    return status == 0 and recover_status == 0 and after == ["recover", "mode="]


def closed_standalone_holds(body=None):
    """Classify wrote closed: standalone recovery quarantines and never consults the driver."""
    status, calls, output, recover_status, recover_output, after = exercise_reconciliation(
        reconcile_script, flag='{"zero_downtime": true}', classify_raw="mode=closed\n",
        recovery_entry="standalone", recover_body=body)
    return (status == 0 and output == "mode=closed\n" and recover_status == 0 and
            "quarantine" in after and "recover" not in after)


require(lost_standalone_holds() and closed_standalone_holds(),
        "standalone recovery must follow the classified mode, and consult the driver when outputs are lost")
job_blank = recover.replace("IYI_TRY_MODE: ${{ needs.apply.outputs.try_mode }}", "IYI_TRY_MODE: ''", 1)
require(job_blank != recover and not closed_standalone_holds(job_blank),
        "a blank job-level IYI_TRY_MODE must be detected by the closed standalone contract")
step_closed = recover.replace("        run: bash scripts/try-recover.sh --job",
                              "          IYI_TRY_MODE: closed\n        run: bash scripts/try-recover.sh --job", 1)
require(step_closed != recover and not lost_standalone_holds(step_closed),
        "a closed step-level IYI_TRY_MODE must be detected by the lost-output standalone contract")
print("mutation detected: standalone recovery binding changed")

apply_always = changed_step(workflow, "Apply checked plan", "- name: Apply checked plan\n",
                            "- name: Apply checked plan\n        if: ${{ always() }}\n")
require(apply_always != workflow and not pre_release_failure_holds(job_in(apply_always, "apply")),
        "the gate must reject an apply that runs after an empty-mode classification failure")
print("mutation detected: apply runs after an empty-mode classification failure")


def exercise_plan(script, mode):
    """Execute the actual plan shell with fake Terraform and policy commands."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "bin").mkdir()
        (root / "bin/terraform").write_text('#!/bin/bash\nprintf "{}\\n"\n', encoding="utf-8")
        (root / "bin/python3").write_text(
            '#!/bin/bash\nprintf "%s\\n" "$@" > "$CALLS"\n', encoding="utf-8")
        for name in ("terraform", "python3"):
            (root / "bin" / name).chmod(0o755)
        env = os.environ | {"PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
                            "RUNNER_TEMP": str(root), "CALLS": str(root / "calls"),
                            "IYI_TRY_MODE": mode}
        result = run_actions_script(script, env=env, cwd=root)
        calls = (root / "calls").read_text(encoding="utf-8").splitlines() if (root / "calls").exists() else []
        return result.returncode, calls


plan_script = step_model(apply_model, "Create and check plan")["run"]
for mode, expected in (("closed", "any"), ("disabled", "any"), ("zero-downtime", "pinned")):
    status, args = exercise_plan(plan_script, mode)
    require(status == 0 and args[-2:] == ["--try-traffic", expected],
            f"incorrect plan traffic argument in {mode}: {args}")
status, args = exercise_plan(plan_script, "unknown")
require(status != 0 and not args, "an unknown mode must fail before the plan gate")
bad_plan = plan_script.replace("zero-downtime) traffic=pinned", "zero-downtime) traffic=any", 1)
require(exercise_plan(bad_plan, "zero-downtime")[1][-1] != "pinned",
        "plan argument replay must expose an incorrect zero-downtime mapping")
print("mutation detected: the plan receives the wrong traffic mode")


def read_flag_test():
    import runpy
    driver = runpy.run_path("scripts/try-rollout.py")
    fixture = runpy.run_path("scripts/test-try-rollout.py")
    require(Path("deploy/try-release.json").read_text(encoding="utf-8").strip() == '{"zero_downtime": true}',
            "the committed zero-downtime flag must be exactly the intended true value")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "deploy").mkdir()
        flag = root / "deploy/try-release.json"
        flag.write_text('{"zero_downtime": true}', encoding="utf-8")
        require(driver["read_flag"](root) is True and
                flag.read_text(encoding="utf-8").strip() == '{"zero_downtime": true}',
                "the flag reader must return the written true value verbatim")
        print("replay: flag reader returns the committed true value verbatim")
        for value in ('{}', '{"zero_downtime": "false"}', '{"zero_downtime": 0}',
                      '{"zero_downtime": false, "other": false}',
                      '{"zero_downtime": false, "zero_downtime": true}', '{'):
            flag.write_text(value, encoding="utf-8")
            try:
                driver["read_flag"](root)
            except Exception:
                pass
            else:
                raise SystemExit(f"malformed release flag accepted: {value}")
        flag.write_text('{"zero_downtime": false}', encoding="utf-8")
        cloud = fixture["FakeCloud"]()
        for name in driver["FRONTS"]:
            cloud.policies[name] = {"bindings": []}
        env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
               "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "a" * 40,
               "IYI_PROJECT_ID": "iyi-lang", "IYI_TRY_PUBLIC": "true",
               "TF_VAR_try_accounts_ready": "true"}
        rollout = fixture["r"].Rollout(cloud, env, root)
        require(rollout.reconcile() == fixture["r"].verdict(reason="no active release") and
                rollout.classify() == ("closed", True), "initial closed classification is wrong")
        rollout.unpin()
        require(not cloud.calls and fixture["r"].ACTIVE not in cloud.objects,
                "initial reconciliation and unpin must not mutate state or create active.json")
        source = Path("scripts/try-rollout.py").read_text(encoding="utf-8")
        old = ' or type(value["zero_downtime"]) is not bool'
        mutant = source.replace(old, "", 1)
        require(mutant != source, "flag mutation did not alter the parser")
        mutant_path = root / "mutant.py"
        mutant_path.write_text(mutant, encoding="utf-8")
        flag.write_text('{"zero_downtime": "false"}', encoding="utf-8")
        require(runpy.run_path(str(mutant_path))["read_flag"](root) == "false",
                "flag mutant did not demonstrate the invalid value being accepted")
    print("replay: flag false reconciles and unpins without writes or active.json")
    print("mutation detected: malformed release flag accepted")


read_flag_test()

# Reject alternate YAML spellings before trusting the run-block scanner.
for spelling in ("run :", '"run":', "'run':"):
    alternate = workflow.replace("run: python3 scripts/provision-newsletter-db.py",
                                 spelling + " echo '${{ github.event.head_commit.message }}'", 1)
    require(alternate != workflow and not no_run_expressions(alternate),
            f"workflow run key alias accepted: {spelling}")
dash_run = workflow.replace("      - name: Check apply prerequisites\n",
                            "      - run: echo '${{ github.event.head_commit.message }}'\n"
                            "      - name: Check apply prerequisites\n", 1)
require(dash_run != workflow and not no_run_expressions(dash_run), "dash-first run interpolation accepted")
for bad in (
    "jobs:\n  plan:\n    steps:\n      - run: >-\n          echo '${{ github.event.head_commit.message }}'\n",
    "jobs:\n  plan:\n    steps:\n      - {name: x, run: echo}\n",
    "jobs:\n  plan:\n    steps:\n      - run:echo\n",
    "jobs:\n  plan:\n    steps:\n      - continue-on-error : true\n",
    "jobs:\n  plan:\n    steps:\n      - \"if\": ${{ always() }}\n",
):
    require(not no_run_expressions(bad), "unsupported or interpolated YAML form was accepted")
print("mutation detected: alternate YAML keys and folded run expressions")
# A YAML double-quoted scalar decodes its escapes before Actions reads the run text, so the
# raw line holds no literal "${{" while Actions still interpolates it.
escaped_run = changed_step(workflow, "Smoke deployed services", "run: bash scripts/smoke.sh",
                           'run: "bash scripts/smoke.sh \\x24\\x7B\\x7B github.sha }}"')
require(escaped_run != workflow and not run_scalars_clean(escaped_run),
        "hex-escaped Actions expression in a run scalar survived")
unicode_run = changed_step(workflow, "Limit retained Hosting versions", "run: bash scripts/set-hosting-retention.sh",
                           'run: "bash scripts/set-hosting-retention.sh \\u0024\\u007B\\u007B github.sha }}"')
require(unicode_run != workflow and not run_scalars_clean(unicode_run),
        "unicode-escaped Actions expression in a run scalar survived")
print("mutation detected: escaped Actions expressions in run scalars")


def zero_failures_hold(body):
    result, ran, _ = replay_apply(body, mode="zero-downtime")
    if result != "success" or "Read Try proof audiences" not in ran:
        return False
    auth = "google-github-actions/auth@c200f3691d83b41bf9bbd8638997a462592937ed"
    for failure, name in (
        ("try_release", "Reconcile and classify Try release"),
        ("Pin Try traffic", "Pin Try traffic"),
        ("Apply checked plan", "Apply checked plan"),
        ("Stage Try release candidates", "Stage Try release candidates"),
        ("try_audiences", "Read Try proof audiences"),
        ("Release Try runner", "Release Try runner"),
        ("Release Try front", "Release Try front"),
        ("Release Guides", "Release Guides"),
        ("Commit Try release", "Commit Try release"),
        ("Deploy Hosting", "Deploy Hosting"),
        ("Smoke published Try and Guides routes", "Smoke published Try and Guides routes"),
    ):
        result, ran, _ = replay_apply(body, (failure,), mode="zero-downtime")
        after_failure = ran[ran.index(name) + 1:] if name in ran else []
        if (result != "failure" or name not in ran or after_failure not in
                ([auth, CLOSE], [auth, "Restore private Docs Hosting", auth, CLOSE])):
            return False
    return True

require(zero_failures_hold(apply), "zero-downtime failures must reach recovery")
for name in ("Reconcile and classify Try release", "Pin Try traffic", "Apply checked plan",
             "Stage Try release candidates", "Read Try proof audiences", "Release Try runner",
             "Release Try front", "Release Guides", "Commit Try release", "Deploy Hosting",
             "Smoke published Try and Guides routes"):
    mutant = changed_step(workflow, name, f"- name: {name}\n",
                          f"- name: {name}\n        continue-on-error: true\n")
    require(not zero_failures_hold(job_in(mutant, "apply")), f"masked release failure survived: {name}")
    print(f"mutation detected: masked {name}")
mutant = changed_step(workflow, "Read Try proof audiences",
                      "env.TF_VAR_try_accounts_ready == 'true'",
                      "env.TF_VAR_try_accounts_ready == 'false'")
require(not zero_failures_hold(job_in(mutant, "apply")), "skipped compatibility audience survived")
# A YAML comment after a boolean does not change it: Actions still masks the failure.
masked_by_comment = changed_step(workflow, "Deploy Hosting", "- name: Deploy Hosting\n",
                                 "- name: Deploy Hosting\n        continue-on-error: true # keep the job going\n")
require(masked_by_comment != workflow and not zero_failures_hold(job_in(masked_by_comment, "apply")),
        "commented continue-on-error true on Deploy Hosting survived the zero-downtime replay")
require(masked_by_comment != workflow and not scenarios_hold(masked_by_comment),
        "commented continue-on-error true on Deploy Hosting survived the scenario replay")
print("mutation detected: commented continue-on-error on Deploy Hosting")
# A commented false keeps Deploy Hosting failures fatal: the typed value decides, never the comment.
kept_fatal = changed_step(workflow, "Deploy Hosting", "- name: Deploy Hosting\n",
                          "- name: Deploy Hosting\n        continue-on-error: false # keep failures fatal\n")
require(kept_fatal != workflow and scenarios_hold(kept_fatal) and zero_failures_hold(job_in(kept_fatal, "apply")),
        "a commented continue-on-error false must keep Deploy Hosting failures fatal")
for source, expected in (
    ("true # keep the job going", True), ("True", True), ("false # keep failures fatal", False),
    ("yes # YAML 1.1 spelling", "yes"), ('"true"', "true"),
):
    typed = yaml_model(f"jobs:\n  j:\n    steps:\n      - continue-on-error: {source}\n")["jobs"]["j"]["steps"][0]
    require(typed["continue-on-error"] == expected and type(typed["continue-on-error"]) is type(expected)
            and masks_failure(typed) is (expected is not False),
            f"continue-on-error typing is wrong for {source!r}")
require(not yaml_valid("jobs:\n  j:\n    steps:\n      - continue-on-error: false\n        continue-on-error: true\n"),
        "a duplicated continue-on-error key must be refused rather than resolved by position")
print("replay: continue-on-error follows YAML typing and ignores comments")


def closed_failures_hold(body):
    auth = "google-github-actions/auth@c200f3691d83b41bf9bbd8638997a462592937ed"
    for failure, name in (
        ("try_release", "Reconcile and classify Try release"),
        ("Close Try and Guides to anonymous callers before deploy", "Close Try and Guides to anonymous callers before deploy"),
        ("Release Try traffic pins", "Release Try traffic pins"),
        ("try_audiences", "Read Try proof audiences"),
        ("Prove private Try previews", "Prove private Try previews"),
        ("Deploy Hosting", "Deploy Hosting"),
        (OPEN, OPEN),
        ("Smoke anonymous Try and Guides", "Smoke anonymous Try and Guides"),
    ):
        result, ran, _ = replay_apply(body, (failure,), mode="closed")
        after_failure = ran[ran.index(name) + 1:] if name in ran else []
        if (result != "failure" or name not in ran or after_failure not in
                ([auth, CLOSE], [auth, "Restore private Docs Hosting", auth, CLOSE])):
            return False
    return True


require(closed_failures_hold(apply), "closed-mode failures must stop and reach recovery")
for name in ("Close Try and Guides to anonymous callers before deploy", "Release Try traffic pins",
             "Prove private Try previews", OPEN, "Smoke anonymous Try and Guides"):
    mutant = changed_step(workflow, name, f"- name: {name}\n",
                          f"- name: {name}\n        continue-on-error: true\n")
    require(not closed_failures_hold(job_in(mutant, "apply")), f"masked closed failure survived: {name}")
    print(f"mutation detected: masked closed {name}")


def run_step_script(item, fail_at=0):
    """Run a parsed step's run: body against fail-at-call local command stubs."""
    if "run" not in item:
        return None, []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "scripts").mkdir()
        (root / "bin").mkdir()
        record = root / "bin/record"
        record.write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
count=$(wc -l < "$CALLS" | tr -d '[:space:]')
if [[ "$count" == "$FAIL_AT" ]]; then exit 19; fi
''', encoding="utf-8")
        record.chmod(0o755)
        for filename, label in (("main-tip.sh", "tip"), ("try-quarantine.sh", "quarantine"),
                                ("try-public.sh", "public"), ("deploy.sh", "deploy"),
                                ("try-private-proof.sh", "preview"), ("try-recover.sh", "recover")):
            (root / "scripts" / filename).write_text(
                f'#!/bin/bash\nexec "$STUB_RECORD" {label} "$@"\n', encoding="utf-8")
        python = root / "bin/python3"
        python.write_text('''#!/bin/bash
case "$1" in
  scripts/try-rollout.py) shift; exec "$STUB_RECORD" rollout "$@" ;;
  scripts/print-sanitized-log.py) shift; exec "$STUB_RECORD" sanitized "$@" ;;
  *) exit 2 ;;
esac
''', encoding="utf-8")
        python.chmod(0o755)
        terraform = root / "bin/terraform"
        terraform.write_text('#!/bin/bash\nexec "$STUB_RECORD" terraform "$@"\n', encoding="utf-8")
        terraform.chmod(0o755)
        calls = root / "calls"
        calls.write_text("", encoding="utf-8")
        env = os.environ | {"PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
                            "STUB_RECORD": str(record), "CALLS": str(calls),
                            "FAIL_AT": str(fail_at), "GITHUB_SHA": "a" * 40,
                            "RUNNER_TEMP": str(root), "IYI_TRY_MODE": "zero-downtime"}
        result = run_actions_script(item["run"], env=env, cwd=root, shell=item.get("shell"))
        return result.returncode, calls.read_text(encoding="utf-8").splitlines()


def shell_guards_hold(body):
    tip = "tip --require " + "a" * 40
    expected = {
        "Close Try and Guides to anonymous callers before deploy": [tip, "quarantine"],
        "Release Try traffic pins": [tip, "rollout unpin"],
        "Pin Try traffic": [tip, "rollout begin"],
        "Stage Try release candidates": [tip, "rollout stage"],
        "Release Try runner": [tip, "rollout release iyi-try-runner"],
        "Release Try front": ["rollout release iyi-try"],
        "Release Guides": ["rollout release iyi-guides"],
        "Commit Try release": ["public smoke-direct", "rollout commit"],
        "Deploy Hosting": [tip, "deploy"],
        "Smoke published Try and Guides routes": ["public smoke-hosting"],
        "Open Try and Guides to anonymous callers": ["public open"],
        "Smoke anonymous Try and Guides": ["public smoke"],
        "Recover Try release after failed or cancelled run": ["recover"],
    }
    job = job_model(body, "apply")
    for name, calls in expected.items():
        block = step_model(job, name)
        code, observed = run_step_script(block)
        if code != 0 or observed != calls:
            return False
        for index in range(len(calls)):
            code, observed = run_step_script(block, index + 1)
            if code == 0 or observed != calls[:index + 1]:
                return False
    return True


require(shell_guards_hold(apply), "release step shell order or failure propagation is unsafe")
runner_name = "Release Try runner"
tip_line = 'bash scripts/main-tip.sh --require "$GITHUB_SHA"'
runner_release = "python3 scripts/try-rollout.py release iyi-try-runner"
for description, name, old, new in (
    ("runner tip follows release", runner_name, tip_line + "\n          " + runner_release,
     runner_release + "\n          " + tip_line),
    ("runner ignores stale main", runner_name, tip_line, tip_line + " || true"),
    ("closed quarantine disabled", "Close Try and Guides to anonymous callers before deploy",
     "bash scripts/try-quarantine.sh", "true"),
    ("precommit direct smoke disabled", "Commit Try release", "bash scripts/try-public.sh smoke-direct", ":"),
    ("precommit smoke failure ignored", "Commit Try release", "bash scripts/try-public.sh smoke-direct",
     "bash scripts/try-public.sh smoke-direct || true"),
):
    mutant = changed_step(workflow, name, old, new)
    require(not shell_guards_hold(job_in(mutant, "apply")), f"shell guard mutant survived: {description}")
    print(f"mutation detected: {description}")

def standalone_recovery_steps_hold(body):
    """Check the parsed job and every step on the failed-main-push recovery path."""
    parsed = job_model(body, "recover-failed-apply")
    env = parsed.get("env")
    if (not isinstance(env, dict) or env.get("IYI_TRY_MODE") != "${{ needs.apply.outputs.try_mode }}" or
            env.get("IYI_FIREBASE_CLI") != "./node_modules/.bin/firebase" or
            parsed.get("needs") != ["validate", "build", "apply"] or
            parsed.get("if") != "${{ " + recovery_guard + " }}" or masks_failure(parsed)):
        return False
    expected = (
        ("uses", "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"),
        ("name", "Admit closed recovery"),
        ("uses", "google-github-actions/auth@c200f3691d83b41bf9bbd8638997a462592937ed"),
        ("uses", "google-github-actions/setup-gcloud@e427ad8a34f8676edf47cf7d7925499adf3eb74f"),
        ("uses", "actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020"),
        ("name", "Install locked Firebase CLI for recovery"),
        ("name", "Recover Try release after failed apply"),
    )
    steps = parsed.get("steps", [])
    if len(steps) != len(expected):
        return False
    if any(item.get(key) != value or "if" in item or masks_failure(item) or
           not isinstance(item.get("env", {}), dict) or "IYI_TRY_MODE" in item.get("env", {})
           for item, (key, value) in zip(steps, expected)):
        return False
    admission, install, recovery = steps[1], steps[-2], steps[-1]
    expected_install = ("if ! timeout --kill-after=5s 60s npm ci --ignore-scripts --no-audit --no-fund --include=dev; then\n"
                        "  echo '::warning::Firebase CLI installation failed; recovery will still attempt containment.'\n"
                        "fi\n")
    return (admission.get("run") == "bash scripts/try-recover.sh --admit-closed" and
            admission.get("env", {}).get("GH_TOKEN") == "${{ github.token }}" and
            install.get("run") == expected_install and
            recovery.get("run") == "bash scripts/try-recover.sh --job" and
            recovery.get("env", {}).get("GH_TOKEN") == "${{ github.token }}")


def in_job_recovery_steps_hold(body):
    parsed = job_model(body, "apply")
    auth = [item for item in parsed["steps"]
            if item.get("uses", "").startswith("google-github-actions/auth@")]
    recovery = step_model(parsed, "Recover Try release after failed or cancelled run")
    condition = containment_if.removeprefix("if: ")
    if any(not isinstance(item.get("env", {}), dict) for item in parsed["steps"]):
        return False
    mode_steps = [(item.get("name"), item["env"]["IYI_TRY_MODE"]) for item in parsed["steps"]
                  if "IYI_TRY_MODE" in item.get("env", {})]
    expected = ("Create and check plan", "Read Try proof audiences", "Recover Try release after failed or cancelled run")
    return (mode_steps == [(name, "${{ steps.try_release.outputs.mode }}") for name in expected] and
            bool(auth and all(item.get("if") == condition and not masks_failure(item)
                              for item in (auth[-1], recovery))))

mode_binding = "IYI_TRY_MODE: ${{ needs.apply.outputs.try_mode }}"
bad_job_mode = recover.replace(mode_binding, "IYI_TRY_MODE: zero-downtime", 1)
require(bad_job_mode != recover and not standalone_recovery_steps_hold(bad_job_mode),
        "standalone recovery must bind its job mode to the apply output")
for step_name, marker in (
    ("admission", "        run: bash scripts/try-recover.sh --admit-closed"),
    ("recovery", "        run: bash scripts/try-recover.sh --job"),
):
    mutant = recover.replace(marker, "          IYI_TRY_MODE: zero-downtime\n" + marker, 1)
    require(mutant != recover and not standalone_recovery_steps_hold(mutant),
            f"standalone {step_name} must not override the job mode")
checkout_marker = "      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
bad_checkout_mode = recover.replace(checkout_marker, checkout_marker + "\n        env:\n"
                                    "          IYI_TRY_MODE: zero-downtime", 1)
require(bad_checkout_mode != recover and not standalone_recovery_steps_hold(bad_checkout_mode),
        "unrelated standalone steps must not override the job mode")
print("mutation detected: standalone job mode binding and step overrides")


require(standalone_recovery_steps_hold(recover),
        "standalone recovery must run every fatal step on a failed main push")
require(in_job_recovery_steps_hold(apply),
        "in-job recovery authentication and recovery must run without masking failures")

# Execute the workflow steps with a hung installer. Shorten only the deadline,
# while retaining GNU timeout's TERM-then-KILL behavior.
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    bin_dir = root / "bin"
    bin_dir.mkdir()
    (root / "scripts").mkdir()
    calls = root / "calls"
    timeout_binary = shutil.which("timeout")
    require(timeout_binary is not None, "GNU timeout must be available for recovery")
    (bin_dir / "timeout").write_text('''#!/bin/sh
if [ "$1" != "--kill-after=5s" ] || [ "$2" != "60s" ]; then exit 99; fi
shift 2
exec "$REAL_TIMEOUT" --kill-after=0.25s 1s "$@"
''', encoding="utf-8")
    (bin_dir / "npm").write_text('''#!/bin/sh
trap '' TERM
echo npm >> "$CALLS"
exec sleep 60
''', encoding="utf-8")
    for path in bin_dir.iterdir():
        path.chmod(0o755)
    (root / "scripts/try-recover.sh").symlink_to(Path("scripts/try-recover.sh").resolve())
    (root / "scripts/main-tip.sh").write_text('echo main-tip >> "$CALLS"\n', encoding="utf-8")
    (root / "scripts/try-quarantine.sh").write_text('echo quarantine >> "$CALLS"\nexit 1\n', encoding="utf-8")
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "REAL_TIMEOUT": timeout_binary, "CALLS": str(calls),
        "IYI_TRY_MODE": "closed", "GITHUB_SHA": "a" * 40,
    }
    job = job_model(recover, "recover-failed-apply")
    install = step_model(job, "Install locked Firebase CLI for recovery")["run"]
    recovery = step_model(job, "Recover Try release after failed apply")["run"]
    installed = subprocess.run(["bash", "-e", "-c", install], cwd=root, env=env,
                               capture_output=True, text=True, timeout=10)
    require(installed.returncode == 0 and "::warning::Firebase CLI installation failed" in installed.stdout and
            calls.read_text(encoding="utf-8").splitlines() == ["npm"],
            "a hung installer must be terminated with a visible warning")
    recovered = subprocess.run(["bash", "-e", "-c", recovery], cwd=root, env=env,
                               capture_output=True, text=True, timeout=10)
    require(recovered.returncode != 0 and "Try quarantine failed after recovery." in recovered.stderr and
            calls.read_text(encoding="utf-8").splitlines() == ["npm", "main-tip", "quarantine"],
            "recovery must run after an installer timeout and report containment failure")
    print("Hung Firebase installation is bounded; recovery runs and reports containment failure.")

unexpected_mode = changed_step(workflow, "Pin Try traffic", "GH_TOKEN: ${{ github.token }}",
                               "GH_TOKEN: ${{ github.token }}\n          IYI_TRY_MODE: closed")
require(unexpected_mode != workflow and not in_job_recovery_steps_hold(job_in(unexpected_mode, "apply")),
        "an unrelated apply step must not set the release mode")
print("mutation detected: unexpected apply step mode")
for results in (("failure", "success", "skipped"), ("success", "failure", "skipped"),
                ("success", "success", "failure"), ("success", "success", "cancelled")):
    require(recovery_runs(recover, *results), f"standalone recovery skipped after {results}")

for item in job_model(recover, "recover-failed-apply")["steps"]:
    key = "uses" if "uses" in item else "name"
    anchors = list(re.finditer(rf"(?m)^      - {key}: {re.escape(item[key])}(?: +#.*)?\n", recover))
    require(len(anchors) == 1, f"recovery step mutation anchor is ambiguous: {item[key]}")
    for field in ("if: ${{ github.ref == 'refs/heads/master' }}",
                  "continue-on-error: true # do not fail the job"):
        point = anchors[0].end()
        mutant = recover[:point] + "        " + field + "\n" + recover[point:]
        require(not standalone_recovery_steps_hold(mutant),
                f"standalone recovery mutation survived: {item[key]}, {field}")
        print(f"mutation detected: standalone {item[key]} {field}")
    fatal = recover[:point] + "        continue-on-error: false # keep failure fatal\n" + recover[point:]
    require(standalone_recovery_steps_hold(fatal),
            f"commented false must remain fatal for {item[key]}")

masked_job = recover.replace("    runs-on: ubuntu-latest\n",
                             "    continue-on-error: true # do not fail the job\n"
                             "    runs-on: ubuntu-latest\n", 1)
require(masked_job != recover and not standalone_recovery_steps_hold(masked_job),
        "standalone recovery job must not mask failure")

for target in ("auth", "recovery"):
    if target == "auth":
        matches = list(re.finditer(
            r"(?ms)^      - uses: google-github-actions/auth@.*?(?=^      - (?:name|uses):|\Z)", apply))
        match = matches[-1]
    else:
        match = re.search(r"(?ms)^      - name: Recover Try release after failed or cancelled run\n"
                          r".*?(?=^      - (?:name|uses):|\Z)", apply)
    require(match is not None and containment_if in match.group(0), f"missing in-job {target}")
    block = match.group(0)
    for description, changed in (
        ("skipped on main", block.replace(containment_if,
                                          "if: ${{ github.ref == 'refs/heads/master' }}", 1)),
        ("failure masked", block.replace("\n", "\n        continue-on-error: true # do not fail the job\n", 1)),
    ):
        mutant = apply[:match.start()] + changed + apply[match.end():]
        require(changed != block and not in_job_recovery_steps_hold(mutant),
                f"in-job recovery {target} mutation survived: {description}")
        print(f"mutation detected: in-job {target} {description}")

admission_step = step_model(job_model(recover, "recover-failed-apply"), "Admit closed recovery")
code, calls = run_step_script(admission_step)
require(code == 0 and calls == ["recover --admit-closed"], "closed admission must call the helper")
code, calls = run_step_script(admission_step, 1)
require(code != 0 and calls == ["recover --admit-closed"], "closed admission must propagate helper failure")

recovery_text = step(recover, "Recover Try release after failed apply")
recovery_step = step_from_fragment("Recover Try release after failed apply", recovery_text)
code, calls = run_step_script(recovery_step)
require(code == 0 and calls == ["recover --job"], "independent recovery must call the owned-record helper")
code, calls = run_step_script(recovery_step, 1)
require(code != 0 and calls == ["recover --job"], "independent recovery must propagate helper failure")
bad_recovery_text = recovery_text.replace("bash scripts/try-recover.sh --job", "bash scripts/try-recover.sh --job || true", 1)
require(bad_recovery_text != recovery_text and run_step_script(step_from_fragment(
    "Recover Try release after failed apply", bad_recovery_text), 1)[0] == 0,
        "ignored independent recovery failure mutant must demonstrate the bypass")
print("mutation detected: independent recovery failure ignored")


def describe_argv(service, project="iyi-lang"):
    """The exact argv that the workflow's gcloud run services describe call must produce."""
    return ["run", "services", "describe", service, f"--project={project}", "--region=us-central1",
            "--format=value(status.url)"]


# A gcloud stub that accepts only the expected argv for each service and can fail any one describe.
GCLOUD_STUB = r'''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

argv = sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as calls:
    calls.write(json.dumps(argv) + "\n")
expected = json.loads(os.environ["GCLOUD_EXPECT"])
service = argv[3] if len(argv) > 3 else ""
if service not in expected or argv != expected[service]:
    sys.stderr.write("unexpected gcloud arguments: " + json.dumps(argv) + "\n")
    sys.exit(2)
if service == os.environ["GCLOUD_FAIL"]:
    sys.stderr.write("ERROR: injected failure for " + service + "\n")
    sys.exit(1)
if service == os.environ["GCLOUD_BAD_URL"]:
    print("https://invalid.example")
else:
    print("https://" + service + "-test.run.app")
'''


def run_gcloud_step(script, *, env, expected, fail=None, bad_url=None):
    """Run an audience step against the gcloud stub: (exit code, argv of each call, GITHUB_OUTPUT text)."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "bin").mkdir()
        stub = root / "bin/gcloud"
        stub.write_text(GCLOUD_STUB, encoding="utf-8")
        stub.chmod(0o755)
        calls, output = root / "calls", root / "output"
        calls.write_text("", encoding="utf-8")
        output.write_text("", encoding="utf-8")
        run_env = os.environ | env | {
            "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
            "CALLS": str(calls), "GITHUB_OUTPUT": str(output), "GCLOUD_EXPECT": json.dumps(expected),
            "GCLOUD_FAIL": fail or "", "GCLOUD_BAD_URL": bad_url or "",
        }
        result = run_actions_script(script, env=run_env, cwd=root)
        logged = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        return result.returncode, logged, output.read_text(encoding="utf-8")


TRY_SERVICES = ("iyi-try", "iyi-guides")
TRY_PROOF_SERVICES = (*TRY_SERVICES, "iyi-try-proof")
TRY_URLS = "front=https://iyi-try-test.run.app\nguides=https://iyi-guides-test.run.app\n"


def audience_contract(script):
    """Try audiences: exact argv per describe, exact outputs, and every describe able to stop the step."""
    def run(mode, services, **failure):
        expected = {service: describe_argv(service) for service in services}
        return run_gcloud_step(script, env={"IYI_TRY_MODE": mode}, expected=expected, **failure)

    code, calls, written = run("zero-downtime", TRY_PROOF_SERVICES)
    if code != 0 or calls != [describe_argv(service) for service in TRY_PROOF_SERVICES] or \
            written != TRY_URLS + "proof=https://iyi-try-proof-test.run.app\n":
        return False
    code, calls, written = run("closed", TRY_SERVICES)
    if code != 0 or calls != [describe_argv(service) for service in TRY_SERVICES] or written != TRY_URLS + "proof=\n":
        return False
    for mode, services in (("zero-downtime", TRY_PROOF_SERVICES), ("closed", TRY_SERVICES)):
        for service in services:
            code, calls, written = run(mode, services, fail=service)
            if code == 0 or written or not calls or calls[-1] != describe_argv(service):
                return False
            code, _, written = run(mode, services, bad_url=service)
            if code == 0 or written:
                return False
    return True


audience_script = step_model(apply_model, "Read Try proof audiences")["run"]
require(audience_contract(audience_script), "proof audience discovery or output is unsafe")
bad_audience = audience_script.replace('"$front" "$guides" "$proof"', '"$front" "$guides" ""', 1)
require(bad_audience != audience_script and not audience_contract(bad_audience),
        "empty compatibility audience mutant must be rejected")
print("mutation detected: compatibility audience output discarded")

# Misspelled gcloud flags and a fabricated audience after a failed describe must never pass.
misspelled_region = audience_script.replace("iyi-try --project=iyi-lang --region=us-central1",
                                            "iyi-try --project=iyi-lang --regoin=us-central1", 1)
require(misspelled_region != audience_script and not audience_contract(misspelled_region),
        "misspelled region flag in Try audience discovery survived")
misspelled_field = audience_script.replace(
    "iyi-try-proof --project=iyi-lang --region=us-central1 --format='value(status.url)'",
    "iyi-try-proof --project=iyi-lang --region=us-central1 --format='value(status.uri)'", 1)
require(misspelled_field != audience_script and not audience_contract(misspelled_field),
        "misspelled format field in proof audience discovery survived")
fabricated = audience_script.replace(
    "iyi-try-proof --project=iyi-lang --region=us-central1 --format='value(status.url)')",
    "iyi-try-proof --project=iyi-lang --region=us-central1 --format='value(status.url)' "
    "|| echo https://iyi-try-proof-test.run.app)", 1)
require(fabricated != audience_script and not audience_contract(fabricated),
        "fabricated proof audience after a failed gcloud describe survived")
print("mutation detected: misspelled gcloud flags and fabricated proof audiences")

# The Docs audience follows the same rules: one exact describe, one exact output, and a failed describe stops the step.
docs_audience_script = step_model(apply_model, "Read Docs proof audience")["run"]
DOCS_ENV = {"IYI_PROJECT_ID": "iyi-lang"}
DOCS_IMAGE = json.dumps({"iyi-docs": "example.invalid/docs@sha256:0"})


def docs_audience_contract(script):
    expected = {"iyi-docs": describe_argv("iyi-docs")}

    def run(images, **failure):
        return run_gcloud_step(script, env=DOCS_ENV | {"TF_VAR_service_images": images}, expected=expected,
                               **failure)

    code, calls, written = run(DOCS_IMAGE)
    if code != 0 or calls != [describe_argv("iyi-docs")] or written != "url=https://iyi-docs-test.run.app\nenabled=true\n":
        return False
    code, calls, written = run("{}")
    if code != 0 or calls or written != "enabled=false\n":
        return False
    code, calls, written = run(DOCS_IMAGE, fail="iyi-docs")
    if code == 0 or written or calls != [describe_argv("iyi-docs")]:
        return False
    code, _, written = run(DOCS_IMAGE, bad_url="iyi-docs")
    return code != 0 and not written


require(docs_audience_contract(docs_audience_script), "Docs audience discovery or output is unsafe")
docs_misspelled = docs_audience_script.replace("--region=us-central1", "--regoin=us-central1", 1)
require(docs_misspelled != docs_audience_script and not docs_audience_contract(docs_misspelled),
        "misspelled region flag in Docs audience discovery survived")
docs_fabricated = docs_audience_script.replace("--format='value(status.url)')",
                                               "--format='value(status.url)' || echo https://iyi-docs-test.run.app)", 1)
require(docs_fabricated != docs_audience_script and not docs_audience_contract(docs_fabricated),
        "fabricated Docs audience after a failed gcloud describe survived")
print("mutation detected: Docs audience flags and fabricated audiences")
