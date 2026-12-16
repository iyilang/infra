#!/usr/bin/env python3
"""Exercise the first-plan and non-destructive plan policies."""
import copy
import importlib.util
import json
import os
import subprocess
import tempfile
from pathlib import Path

path = Path(__file__).with_name("check-plan.py")
spec = importlib.util.spec_from_file_location("check_plan", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

# These isolated fixtures exercise the private policy unless a case opts into public mode.
_raw_check = module.check
def _check(plan, **kwargs):
    kwargs.setdefault("packs_flags", {"database_provision": False, "database_ready": False, "catalog_paused": False})
    return _raw_check(plan, **kwargs)

def private_check(plan, **kwargs):
    kwargs.setdefault("docs_public", False)
    return _check(plan, **kwargs)
module.check = private_check


def run_docs_cli(args, *, docs_public=False, **kwargs):
    """Run the real CLI with an explicit Docs configuration for each fixture."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "scripts").mkdir()
        (root / "deploy").mkdir()
        cli = root / "scripts" / path.name
        cli.write_bytes(path.read_bytes())
        for name in ("newsletter.json", "custom-domains.json", "packs-catalog.json"):
            (root / "deploy" / name).write_bytes((path.parent.parent / "deploy" / name).read_bytes())
        (root / "deploy" / "packs.json").write_text(json.dumps({"database_provision": False, "database_ready": False, "catalog_paused": False}), encoding="utf-8")
        (root / "deploy" / "docs.json").write_text(json.dumps({"public": docs_public, "pipeline": "off", "on_demand": False}) + "\n", encoding="utf-8")
        return subprocess.run(["python3", str(cli), *args], **kwargs)


def plan(kind, actions, after, *, existing=False):
    address = f"{kind}.example"
    if kind == "google_cloud_run_v2_service" and after.get("name") in module.TRY_SERVICES:
        address = module.TRY_SERVICES[after["name"]][0]
    if kind == "google_cloud_run_v2_service_iam_member" and str(after.get("name", "")).split("/")[-1] == "iyi-try-proof":
        address = module.PROOF_INVOKER
    result = {"resource_changes": [{
        "mode": "managed",
        "type": kind,
        "address": address,
        "change": {"actions": actions, "after": after},
    }]}
    if existing:
        result["prior_state"] = {
            "values": {"root_module": {"resources": [{"mode": "managed"}]}}
        }
    return result


# The runner must remain private even if a later change alters its resource.
runner = {
    "name": "iyi-try-runner",
    "project": "iyi-lang",
    "location": "us-central1",
    "ingress": "INGRESS_TRAFFIC_ALL",
    "invoker_iam_disabled": False,
    "scaling": [{"min_instance_count": 0, "max_instance_count": 1}],
    "template": [{
        "service_account": "iyi-try-runner@iyi-lang.iam.gserviceaccount.com",
        "max_instance_request_concurrency": 1,
        "scaling": [{"max_instance_count": 1}],
        "containers": [{"image": "runner:test"}],
    }],
}
for key, value in (
    ("invoker_iam_disabled", True),
    ("invoker_iam_disabled", None),
    ("scaling", [{"max_instance_count": 2}]),
    ("template", [{"max_instance_request_concurrency": 2}]),
    ("template", []),
):
    bad_runner = copy.deepcopy(runner)
    bad_runner[key] = value
    assert module.check(plan("google_cloud_run_v2_service", ["create"], bad_runner)), (
        "unsafe runner must be rejected", key, value)

# A first-start failure leaves only the runner tainted. Its replacement must
# remain narrower than the general no-delete rule.
old_image = "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner@sha256:" + "a" * 64
new_image = "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner@sha256:" + "b" * 64
replacement = plan("google_cloud_run_v2_service", ["delete", "create"], copy.deepcopy(runner), existing=True)
replacement_resource = replacement["resource_changes"][0]
replacement_resource["address"] = 'google_cloud_run_v2_service.try_runner["iyi-try-runner"]'
replacement_resource["action_reason"] = "replace_because_tainted"
replacement_resource["change"]["after"].update({"project": "iyi-lang", "location": "us-central1"})
replacement_resource["change"]["before"] = {
    "id": "projects/iyi-lang/locations/us-central1/services/iyi-try-runner",
    "name": "iyi-try-runner", "project": "iyi-lang", "location": "us-central1",
    "deletion_protection": False, "invoker_iam_disabled": False,
    "latest_ready_revision": None, "uri": None,
    "template": [{"containers": [{"image": old_image}]}],
}
replacement_resource["change"]["after"]["template"][0]["containers"] = [{"image": new_image}]
assert not module.check(replacement), "the tainted, never-ready runner should be replaceable"
refreshed = copy.deepcopy(replacement)
refreshed_before = refreshed["resource_changes"][0]["change"]["before"]
refreshed_before.update({"latest_ready_revision": "", "uri": ""})
assert not module.check(refreshed), "the refreshed never-ready runner should be replaceable"
for revision, uri in ((None, ""), ("", None)):
    candidate = copy.deepcopy(refreshed)
    candidate["resource_changes"][0]["change"]["before"].update({"latest_ready_revision": revision, "uri": uri})
    assert not module.check(candidate), "mixed absent-value representations should be replaceable"
for original in (replacement, refreshed):
    for field in ("latest_ready_revision", "uri"):
        candidate = copy.deepcopy(original)
        del candidate["resource_changes"][0]["change"]["before"][field]
        assert module.check(candidate), ("missing readiness evidence must be rejected", field)
        for bad in (" ", "populated", False, 0, [], {}):
            candidate = copy.deepcopy(original)
            candidate["resource_changes"][0]["change"]["before"][field] = bad
            assert module.check(candidate), ("populated or invalid readiness evidence must be rejected", field, bad)
for field, value in (("address", 'google_cloud_run_v2_service.services["iyi-try"]'),
                     ("action_reason", "replace_by_request"),
                     ("action_reason", None)):
    candidate = copy.deepcopy(refreshed)
    candidate["resource_changes"][0][field] = value
    assert module.check(candidate), ("refreshed recovery must remain limited to the tainted runner", field, value)
for field, value in (("id", "projects/iyi-lang/locations/us-central1/services/iyi-try"),
                     ("deletion_protection", True), ("invoker_iam_disabled", True)):
    candidate = copy.deepcopy(refreshed)
    candidate["resource_changes"][0]["change"]["before"][field] = value
    assert module.check(candidate), ("unsafe refreshed state must be rejected", field, value)
for actions in (["create", "delete"], ["delete"], ["create"]):
    candidate = copy.deepcopy(refreshed)
    candidate["resource_changes"][0]["change"]["actions"] = actions
    assert not module.is_tainted_runner_replacement(candidate["resource_changes"][0]), (
        "only delete-then-create qualifies for recovery", actions)
    if actions != ["create"]:
        assert module.check(candidate), ("other destructive actions must be rejected", actions)
same_refreshed_image = copy.deepcopy(refreshed)
same_refreshed_image["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["image"] = old_image
assert module.check(same_refreshed_image), "a refreshed plan must not redeploy the failed image"
for field, value in (("address", 'google_cloud_run_v2_service.services["iyi-try"]'),
                     ("action_reason", "replace_by_request"),
                     ("action_reason", None)):
    candidate = copy.deepcopy(replacement)
    candidate["resource_changes"][0][field] = value
    assert module.check(candidate), ("other or untainted resources must not be replaceable", field, value)
for field, value in (("latest_ready_revision", "iyi-try-runner-00001"),
                     ("uri", "https://ready.run.app"),
                     ("deletion_protection", True),
                     ("invoker_iam_disabled", True)):
    candidate = copy.deepcopy(replacement)
    candidate["resource_changes"][0]["change"]["before"][field] = value
    assert module.check(candidate), ("ready or unprotected state is required", field, value)
same_image = copy.deepcopy(replacement)
same_image["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["image"] = old_image
assert module.check(same_image), "the failed runner image digest must not be redeployed"
tagged_image = copy.deepcopy(replacement)
tagged_image["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["image"] = (
    "us-central1-docker.pkg.dev/iyi-lang/iyi/try-runner:" + "c" * 12 + "-" + "d" * 12)
assert module.check(tagged_image), "an apply plan must resolve the new image digest"
assert not module.check(tagged_image, recovery_allow_tag=True), "an advisory PR plan may contain the pinned tag"
assert module.check(same_image, recovery_allow_tag=True), "a resolved old digest must fail even in an advisory plan"
two_replacements = copy.deepcopy(replacement)
two_replacements["resource_changes"].append(copy.deepcopy(replacement_resource))
assert module.check(two_replacements), "duplicate recoveries must fail"
other_delete = copy.deepcopy(replacement)
other_delete["resource_changes"].extend(plan("google_firebase_hosting_site", ["delete"], {"site_id": "iyi-guides"})["resource_changes"])
assert module.check(other_delete), "the exception must not permit another deletion"
assert not module.check(plan("google_cloud_run_v2_service", ["create"], runner))

# Only the front account can receive invoker on this exact runner.
invoker = {
    "name": "iyi-try-runner",
    "project": "iyi-lang",
    "location": "us-central1",
    "role": "roles/run.invoker",
    "member": "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com",
}
assert not module.check(plan("google_cloud_run_v2_service_iam_member", ["create"], invoker))
canonical_grants = (
    ("iyi-try-runner", "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"),
    ("iyi-try", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
    ("iyi-guides", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
)
with_canonical_grants = copy.deepcopy(replacement)
for service, member in canonical_grants:
    grant = {**invoker, "name": f"projects/iyi-lang/locations/us-central1/services/{service}", "member": member}
    for actions in (["create"], ["no-op"]):
        assert not module.check(plan("google_cloud_run_v2_service_iam_member", actions, grant, existing=True)), (
            "the provider's canonical form must be accepted for an allowlisted grant", service, actions)
    with_canonical_grants["resource_changes"].extend(
        plan("google_cloud_run_v2_service_iam_member", ["no-op"], grant)["resource_changes"])
for service, member in canonical_grants:
    for name in (service, f"projects/iyi-lang/locations/us-central1/services/{service}"):
        for location in ("europe-west1", None):
            grant = {**invoker, "name": name, "member": member, "location": location}
            assert module.check(plan("google_cloud_run_v2_service_iam_member", ["no-op"], grant, existing=True)), (
                "wrong or null invoker location must be rejected", name, location)
        grant = {**invoker, "name": name, "member": member}
        del grant["location"]
        assert module.check(plan("google_cloud_run_v2_service_iam_member", ["no-op"], grant, existing=True)), (
            "missing invoker location must be rejected", name)
        unknown = plan("google_cloud_run_v2_service_iam_member", ["no-op"], {**invoker, "name": name, "member": member}, existing=True)
        unknown["resource_changes"][0]["change"]["after_unknown"] = {"location": True}
        assert module.check(unknown), ("unknown invoker location must be rejected", name)
assert not module.check(with_canonical_grants), "canonical no-op grants must remain valid during runner recovery"
for name in ("projects/other/locations/us-central1/services/iyi-try-runner",
             "projects/iyi-lang/locations/europe-west1/services/iyi-try-runner",
             "projects/iyi-lang/locations/us-central1/services/iyi-other",
             "projects/iyi-lang/locations/us-central1/services/iyi-try-runner/extra", None, [], {}):
    assert module.check(plan("google_cloud_run_v2_service_iam_member", ["no-op"], {**invoker, "name": name}, existing=True)), (
        "canonical names outside the exact allowlist must be rejected", name)
with_invoker_create = copy.deepcopy(replacement)
with_invoker_create["resource_changes"].extend(plan("google_cloud_run_v2_service_iam_member", ["create"], invoker)["resource_changes"])
assert not module.check(with_invoker_create), "an existing allowlisted invoker create remains permitted"
with_all_refreshed_invoker_creates = copy.deepcopy(refreshed)
for name, member in (("iyi-try-runner", "serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"),
                     ("iyi-try", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"),
                     ("iyi-guides", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")):
    grant = {**invoker, "name": name, "member": member}
    with_all_refreshed_invoker_creates["resource_changes"].extend(
        plan("google_cloud_run_v2_service_iam_member", ["create"], grant)["resource_changes"])
assert not module.check(with_all_refreshed_invoker_creates), "the three allowlisted invoker creates remain permitted"
for actions in (["update"], ["delete"], ["delete", "create"], ["create", "delete"]):
    with_invoker_change = copy.deepcopy(replacement)
    with_invoker_change["resource_changes"].extend(plan("google_cloud_run_v2_service_iam_member", actions, invoker)["resource_changes"])
    assert module.check(with_invoker_change), ("runner recovery must not permit IAM changes", actions)
    with_refreshed_invoker_change = copy.deepcopy(refreshed)
    with_refreshed_invoker_change["resource_changes"].extend(plan("google_cloud_run_v2_service_iam_member", actions, invoker)["resource_changes"])
    assert module.check(with_refreshed_invoker_change), ("refreshed runner recovery must not permit IAM changes", actions)
for key, value in (
    ("name", "iyi-guides"),
    ("project", "another-project"),
    ("location", "europe-west1"),
    ("location", None),
    ("role", "roles/run.admin"),
    ("member", "allUsers"),
    ("member", "allAuthenticatedUsers"),
    ("member", "serviceAccount:iyi-guides@iyi-lang.iam.gserviceaccount.com"),
    ("member", None),
):
    bad_invoker = dict(invoker)
    bad_invoker[key] = value
    assert module.check(plan("google_cloud_run_v2_service_iam_member", ["create"], bad_invoker)), (
        "unexpected runner invoker must be rejected", key, value)

for service in ("iyi-try", "iyi-guides"):
    proof_invoker = {**invoker, "name": service,
                     "member": "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"}
    assert not module.check(plan("google_cloud_run_v2_service_iam_member", ["create"], proof_invoker))
    maximum = 1 if service == "iyi-try" else 2
    front = {
        "name": service, "project": "iyi-lang", "location": "us-central1",
        "ingress": "INGRESS_TRAFFIC_ALL", "invoker_iam_disabled": False,
        "scaling": [{"min_instance_count": 0, "max_instance_count": maximum}],
        "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "percent": 100, "revision": service + "-00001"}],
        "template": [{
            "service_account": f"{service}@iyi-lang.iam.gserviceaccount.com",
            "scaling": [{"max_instance_count": maximum}],
            "containers": [{"image": service + ":test", "env": [{"name": "RUNNER_URL", "value": "https://runner.example"}]}],
        }],
    }
    private_service = plan("google_cloud_run_v2_service", ["create"], front)
    public_service = copy.deepcopy(private_service)
    public_service["resource_changes"][0]["change"]["after"]["invoker_iam_disabled"] = True
    assert module.check(public_service), "private proof plan must reject a public service"
    assert not module.check(private_service), "private proof plan must accept authenticated-only access"
    with tempfile.TemporaryDirectory() as directory:
        plan_path = Path(directory) / "plan.json"
        plan_path.write_text(json.dumps(public_service), encoding="utf-8")
        result = run_docs_cli([str(plan_path)], capture_output=True, text=True,
                              env=os.environ | {"TF_VAR_try_public_access": "true"})
        assert result.returncode != 0, "environment flags must not make a public plan acceptable"
    for value in (True, None, "false"):
        candidate = copy.deepcopy(private_service)
        candidate["resource_changes"][0]["change"]["after"]["invoker_iam_disabled"] = value
        assert module.check(candidate), ("public or unknown invocation must be rejected", service, value)
    unknown = copy.deepcopy(private_service)
    unknown["resource_changes"][0]["change"]["after_unknown"] = {"invoker_iam_disabled": True}
    assert module.check(unknown), ("unknown invoker setting must be rejected", service)
    wrong_name = copy.deepcopy(private_service)
    wrong_name["resource_changes"][0]["address"] = f'google_cloud_run_v2_service.services["{service}"]'
    wrong_name["resource_changes"][0]["change"]["after"]["name"] = "iyi-other"
    assert module.check(wrong_name), ("a private service address must not evade the guard", service)
    public_binding = {**invoker, "name": service, "member": "allUsers"}
    assert module.check(plan("google_cloud_run_v2_service_iam_member", ["create"], public_binding)), (
        "public IAM invoker grants must be rejected", service)

# Docs stays private until the committed gate opens, with no mounts or ambient account.
docs = {
    "name": "iyi-docs",
    "project": "iyi-lang",
    "location": "us-central1",
    "ingress": "INGRESS_TRAFFIC_ALL",
    "invoker_iam_disabled": False,
    "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100, "revision": "", "tag": ""}],
    "scaling": [{"min_instance_count": 0, "max_instance_count": 2}],
    "template": [{
        "service_account": "iyi-docs@iyi-lang.iam.gserviceaccount.com",
        "max_instance_request_concurrency": 20,
        "timeout": "60s",
        "volumes": [],
        "containers": [{
            "volume_mounts": [],
            "resources": [{"cpu_idle": True, "limits": {"cpu": "1", "memory": "512Mi"}}],
            "env": [{"name": "IYI_WEB_ENV", "value": "production"},
                    {"name": "DOCS_DIR", "value": "/app/docs-store"},
                    {"name": "DOCS_CANONICAL_ORIGIN", "value": "https://docs.iyi.dev"}],
        }],
    }],
}
docs_address = 'google_cloud_run_v2_service.services["iyi-docs"]'

def docs_service(value):
    candidate = plan("google_cloud_run_v2_service", ["create"], copy.deepcopy(value))
    candidate["resource_changes"][0]["address"] = docs_address
    return candidate

assert not module.check(docs_service(docs)), "private docs service should be accepted"
for field, value in (("name", "iyi-other"), ("project", "other"),
                     ("location", "europe-west1"), ("ingress", "INGRESS_TRAFFIC_INTERNAL_ONLY"),
                     ("invoker_iam_disabled", True), ("invoker_iam_disabled", None),
                     ("scaling", [{"min_instance_count": 1, "max_instance_count": 2}]),
                     ("scaling", [{"min_instance_count": 0, "max_instance_count": 3}])):
    bad = copy.deepcopy(docs)
    bad[field] = value
    assert module.check(docs_service(bad)), ("unsafe docs service field", field, value)
for field, value in (("service_account", "iyi-guides@iyi-lang.iam.gserviceaccount.com"),
                     ("service_account", None), ("volumes", [{"name": "store"}]),
                     ("max_instance_request_concurrency", 21)):
    bad = copy.deepcopy(docs)
    bad["template"][0][field] = value
    assert module.check(docs_service(bad)), ("unsafe docs template field", field)
for field, value in (("volume_mounts", [{"mount_path": "/app/public"}]),
                     ("resources", [{"limits": {"cpu": "1", "memory": "1Gi"}}]),
                     ("env", [{"name": "IYI_WEB_ENV", "value": "development"},
                              {"name": "DOCS_DIR", "value": "/app/docs-store"},
                              {"name": "DOCS_CANONICAL_ORIGIN", "value": "https://docs.iyi.dev"}]),
                     ("env", [{"name": "IYI_WEB_ENV", "value": "production"},
                              {"name": "DOCS_DIR", "value": "/app/public/store"},
                              {"name": "DOCS_CANONICAL_ORIGIN", "value": "https://docs.iyi.dev"}]),
                     ("env", [{"name": "IYI_WEB_ENV", "value": "production"},
                              {"name": "DOCS_DIR", "value": "/app/docs-store"},
                              {"name": "DOCS_CANONICAL_ORIGIN", "value": "https://example.com"}])):
    bad = copy.deepcopy(docs)
    bad["template"][0]["containers"][0][field] = value
    assert module.check(docs_service(bad)), ("unsafe docs container field", field)
for field in ("name", "project", "location", "ingress", "invoker_iam_disabled", "scaling", "template"):
    candidate = docs_service(docs)
    candidate["resource_changes"][0]["change"]["after_unknown"] = {field: True}
    assert module.check(candidate), ("unknown docs safety field", field)
for field in ("service_account", "volumes", "max_instance_request_concurrency", "containers"):
    candidate = docs_service(docs)
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{field: True}]}
    assert module.check(candidate), ("unknown docs template field", field)
for field in ("volume_mounts", "resources", "env"):
    candidate = docs_service(docs)
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"containers": [{field: True}]}]}
    assert module.check(candidate), ("unknown docs container field", field)
bad = docs_service(docs)
bad["resource_changes"][0]["address"] = 'google_cloud_run_v2_service.services["iyi-other"]'
assert module.check(bad), "docs service must retain its exact resource address"
public_docs = copy.deepcopy(docs)
public_docs["invoker_iam_disabled"] = True
candidate = docs_service(public_docs)
assert module.check(candidate), "the committed private gate must reject disabled invoker IAM"
fixture_spec = importlib.util.spec_from_file_location("docs_public_fixture", path.with_name("test-docs-public-plan.py"))
fixture = importlib.util.module_from_spec(fixture_spec)
fixture_spec.loader.exec_module(fixture)
complete = fixture.valid_plan()
assert not _check(complete, docs_public=True, docs_image=fixture.IMAGE), "complete public baseline must pass"

# Terraform saves TF_VAR bool inputs as strings in its real plan JSON, while a
# JSON tfvars file preserves a JSON boolean. Exercise both through show -json.
with tempfile.TemporaryDirectory(prefix="iyi-docs-real-plan-") as directory:
    root = Path(directory)
    (root / "main.tf").write_text('''variable "docs_accounts_ready" {
  type = bool
  nullable = false
  default = false
}
output "readiness" {
  value = var.docs_accounts_ready
}
''', encoding="utf-8")
    (root / "ready.tfvars.json").write_text('{"docs_accounts_ready":true}', encoding="utf-8")
    clean_env = {key: value for key, value in os.environ.items()
                 if not key.startswith(("TF_VAR_", "TF_CLI_ARGS")) and
                 key not in ("TF_WORKSPACE", "TF_DATA_DIR", "TF_CLI_CONFIG_FILE")}
    clean_env.update(TF_IN_AUTOMATION="true", CHECKPOINT_DISABLE="1")
    subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"],
                   cwd=root, env=clean_env, capture_output=True, text=True, check=True)

    def saved_plan(value=None, *, typed=False):
        env = clean_env | ({"TF_VAR_docs_accounts_ready": value} if value is not None else {})
        args = ["terraform", "plan", "-input=false", "-lock=false", "-no-color", "-out=saved.plan"]
        if typed:
            args.insert(-1, "-var-file=ready.tfvars.json")
        subprocess.run(args, cwd=root, env=env, capture_output=True, text=True, check=True)
        result = subprocess.run(["terraform", "show", "-json", "saved.plan"],
                                cwd=root, env=env, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    for raw, evaluated in (("true", True), ("false", False)):
        saved = saved_plan(raw)
        assert saved["variables"]["docs_accounts_ready"]["value"] == raw, saved["variables"]
        assert saved["output_changes"]["readiness"]["after"] is evaluated
        candidate = copy.deepcopy(complete)
        candidate["variables"] = saved["variables"]
        errors = _check(candidate, docs_public=True, docs_image=fixture.IMAGE)
        expected = [] if evaluated else ["public docs require bootstrapped accounts"]
        assert errors == expected, ("real saved Terraform plan", raw, errors)
        if evaluated:
            real_ready = copy.deepcopy(candidate)
        plan_path = root / "real-shape-plan.json"
        plan_path.write_text(json.dumps(candidate), encoding="utf-8")
        # A true ambient variable must never override the saved plan's false value.
        cli_env = clean_env | {"TF_VAR_service_images": json.dumps({"iyi-docs": fixture.IMAGE}),
                               "TF_VAR_docs_accounts_ready": "true"}
        cli = run_docs_cli([str(plan_path)], docs_public=True, cwd=path.parent.parent,
                           env=cli_env, capture_output=True, text=True)
        assert cli.returncode == (0 if evaluated else 1), ("plan gate CLI", raw, cli.stderr)

    saved = saved_plan(typed=True)
    assert saved["variables"]["docs_accounts_ready"]["value"] is True
    assert saved["output_changes"]["readiness"]["after"] is True
    typed_ready = copy.deepcopy(complete)
    typed_ready["variables"] = saved["variables"]
    assert not _check(typed_ready, docs_public=True, docs_image=fixture.IMAGE), "typed true plan refused"
    saved = saved_plan()
    assert saved["output_changes"]["readiness"]["after"] is False
    default_plan = copy.deepcopy(complete)
    default_plan["variables"] = saved.get("variables")
    assert _check(default_plan, docs_public=True, docs_image=fixture.IMAGE) == [
        "public docs require bootstrapped accounts"], "default or absent readiness must fail"
for readiness in (False, "false", None, "missing", "TRUE", " true", "true ", "yes", "1", 1, 0, {}, [], {"unknown": True}):
    candidate = copy.deepcopy(complete)
    if readiness == "missing":
        del candidate["variables"]["docs_accounts_ready"]
    else:
        candidate["variables"]["docs_accounts_ready"]["value"] = readiness
    errors = _check(candidate, docs_public=True, docs_image=fixture.IMAGE)
    assert errors == ["public docs require bootstrapped accounts"], (readiness, errors)
for variables in (None, [], {}, {"docs_accounts_ready": True}, {"docs_accounts_ready": {}},
                  {"docs_accounts_ready": {"unknown": True}},
                  {"docs_accounts_ready": {"value": True, "unknown": True}},
                  {"docs_accounts_ready": {"value": "true", "unknown": True}}):
    candidate = copy.deepcopy(complete)
    candidate["variables"] = variables
    assert _check(candidate, docs_public=True, docs_image=fixture.IMAGE) == [
        "public docs require bootstrapped accounts"], ("malformed or unknown readiness", variables)

# This is a negative control for the test, not a replacement policy.
source = path.read_text(encoding="utf-8")
predicate = ('if (not isinstance(readiness, dict) or set(readiness) != {"value"} or\n'
             '                (readiness["value"] is not True and readiness["value"] != "true")):')
mutated = source.replace(predicate, "if False:", 1)
assert mutated != source, "readiness mutation did not apply"
namespace = {"__name__": "mutated_check_plan", "__file__": str(path)}
exec(compile(mutated, str(path), "exec"), namespace)
assert not namespace["check"](candidate, docs_public=True, docs_image=fixture.IMAGE, packs_flags={"database_provision": False, "database_ready": False, "catalog_paused": False}), \
    "removing readiness must admit this otherwise valid public plan"
print("mutation detected: removing public Docs readiness admits an unready complete plan")
strict = source.replace('(readiness["value"] is not True and readiness["value"] != "true")',
                        'readiness["value"] is not True', 1)
assert strict != source, "strict-only mutation did not apply"
strict_namespace = {"__name__": "strict_check_plan", "__file__": str(path)}
exec(compile(strict, str(path), "exec"), strict_namespace)
assert strict_namespace["check"](real_ready, docs_public=True, docs_image=fixture.IMAGE, packs_flags={"database_provision": False, "database_ready": False, "catalog_paused": False}) == [
    "public docs require bootstrapped accounts"], "real saved-plan regression must detect strict-only guard"
print("mutation detected: strict-only guard rejects the real saved Terraform plan")
unknown_mutant = source.replace('set(readiness) != {"value"}', 'False', 1)
assert unknown_mutant != source, "unknown readiness mutation did not apply"
unknown_namespace = {"__name__": "unknown_check_plan", "__file__": str(path)}
exec(compile(unknown_mutant, str(path), "exec"), unknown_namespace)
assert not unknown_namespace["check"](candidate, docs_public=True, docs_image=fixture.IMAGE, packs_flags={"database_provision": False, "database_ready": False, "catalog_paused": False}), \
    "removing the exact readiness shape guard must admit an unknown input"
print("mutation detected: readiness with an unknown flag is accepted without the shape guard")
assert module.check(docs_service(docs), docs_public=True), "public mode must match the service IAM setting"

docs_invoker = {**invoker, "name": "iyi-docs",
                "member": "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"}
docs_invoker_address = 'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]'
def docs_grant(value):
    candidate = plan("google_cloud_run_v2_service_iam_member", ["create"], copy.deepcopy(value))
    candidate["resource_changes"][0]["address"] = docs_invoker_address
    return candidate

assert not module.check(docs_grant(docs_invoker)), "deployer must be allowed to prove private docs"
for field, value in (("name", "iyi-guides"), ("project", "other"), ("location", "europe-west1"),
                     ("role", "roles/run.admin"), ("member", "allUsers"),
                     ("member", "allAuthenticatedUsers"), ("member", "serviceAccount:other@example.test")):
    bad = copy.deepcopy(docs_invoker)
    bad[field] = value
    assert module.check(docs_grant(bad)), ("unsafe docs invoker grant", field)
for field in ("name", "project", "location", "role", "member"):
    candidate = docs_grant(docs_invoker)
    candidate["resource_changes"][0]["change"]["after_unknown"] = {field: True}
    assert module.check(candidate), ("unknown docs invoker grant field", field)
bad = docs_grant(docs_invoker)
bad["resource_changes"][0]["address"] = "google_cloud_run_v2_service_iam_member.other"
assert module.check(bad), "the deployer grant must retain its exact resource address"
for kind in ("google_cloud_run_v2_service_iam_binding", "google_cloud_run_v2_service_iam_policy"):
    assert module.check(plan(kind, ["create"], docs_invoker)), ("unapproved IAM resource", kind)

docs_site = {"site_id": "iyi-docs", "project": "iyi-lang", "deletion_policy": "PREVENT"}
docs_site_address = 'google_firebase_hosting_site.sites["iyi-docs"]'
def docs_hosting(value):
    candidate = plan("google_firebase_hosting_site", ["create"], copy.deepcopy(value))
    candidate["resource_changes"][0]["address"] = docs_site_address
    return candidate

assert not module.check(docs_hosting(docs_site)), "the docs Hosting site should be accepted"
for field, value in (("site_id", "iyi-other"), ("project", "other"), ("deletion_policy", "DELETE")):
    bad = copy.deepcopy(docs_site)
    bad[field] = value
    assert module.check(docs_hosting(bad)), ("unsafe docs Hosting site", field)
for field in ("site_id", "project", "deletion_policy"):
    candidate = docs_hosting(docs_site)
    candidate["resource_changes"][0]["change"]["after_unknown"] = {field: True}
    assert module.check(candidate), ("unknown docs Hosting field", field)
bad = docs_hosting(docs_site)
bad["resource_changes"][0]["address"] = 'google_firebase_hosting_site.sites["iyi-other"]'
assert module.check(bad), "docs Hosting must retain its exact resource address"

for site_id in ("iyi-try", "iyi-guides"):
    assert not module.check(plan("google_firebase_hosting_site", ["create"], {"site_id": site_id}))

site = {"site_id": "iyi-proxy"}
initial_create = plan("google_firebase_hosting_site", ["create"], site)
initial_noop = plan("google_firebase_hosting_site", ["no-op"], site)
initial_update = plan("google_firebase_hosting_site", ["update"], site)
later_update = plan("google_firebase_hosting_site", ["update"], site, existing=True)
assert not module.check(initial_create)
assert not module.check(initial_noop)
assert module.check(initial_update)
assert not module.check(later_update)
assert "initial creation-only" in module.summary(initial_create, [])
assert "subsequent non-destructive" in module.summary(later_update, [])
runner_update = plan("google_cloud_run_v2_service", ["update"], runner, existing=True)
assert "google_cloud_run_v2_service:iyi-try-runner" in module.summary(runner_update, []), (
    "plan summary must identify changed Cloud Run resources")
image_update = plan("google_cloud_run_v2_service", ["update"], {
    "name": "iyi-packs", "template": [{"containers": [{"image": "example:tag"}]}],
}, existing=True)
image_update["resource_changes"][0]["change"]["before"] = {
    "name": "iyi-packs", "template": [{"containers": [{"image": "example@sha256:digest"}]}],
}
assert "image reference" in module.summary(image_update, []), "image-only updates must be identified"
env_update = copy.deepcopy(image_update)
env_update["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"] = [{"name": "X", "value": "secret"}]
assert "non-image fields" in module.summary(env_update, []), "other template changes must be identified"
assert "secret" not in module.summary(env_update, []), "plan values must stay private"
template_update = copy.deepcopy(image_update)
template_update["resource_changes"][0]["change"]["after"]["template"][0]["timeout"] = "30s"
assert "image reference and non-image fields" in module.summary(template_update, []), (
    "image and simultaneous template-level changes must both be identified")
assert not module.check(plan("google_project_service", ["create"], {
    "project": "iyi-lang", "service": "run.googleapis.com",
}))
assert not module.check(plan("google_cloud_run_v2_job", ["create"], {
    "name": "iyi-ingest", "template": [{"template": [{"service_account": "iyi-ingest@iyi-lang.iam.gserviceaccount.com"}]}]
}))
assert not module.check(plan("google_firebase_hosting_site", ["create"], {"site_id": "iyi-packs"}))
assert not module.check(plan("google_firebase_hosting_site", ["create"], {"site_id": "iyi-newsletter"}))

# Custom-domain plans must match the fixed site/domain pairs and preserve
# deletion protection. Generated provider values are not authority to redirect.
selection = json.loads(path.parent.parent.joinpath("deploy/custom-domains.json").read_text(encoding="utf-8"))
assert set(selection) == {"sites"} and isinstance(selection["sites"], list)
assert all(isinstance(item, str) and item in module.CUSTOM_DOMAINS for item in selection["sites"])
assert selection["sites"] == sorted(set(selection["sites"])), "domain selection must be sorted and unique"

def custom_domain_plan(site, actions=("create",)):
    result = plan("google_firebase_hosting_custom_domain", list(actions), {
        "project": "iyi-lang",
        "site_id": site,
        "custom_domain": module.CUSTOM_DOMAINS[site],
        "deletion_policy": "PREVENT",
        "wait_dns_verification": False,
        "redirect_target": None,
    }, existing=True)
    result["resource_changes"][0]["address"] = f'google_firebase_hosting_custom_domain.sites["{site}"]'
    return result


for domain_site in module.CUSTOM_DOMAINS:
    for action in ("create", "no-op", "update"):
        assert not module.check(custom_domain_plan(domain_site, (action,))), (domain_site, action)

assert module.CUSTOM_DOMAINS["iyi-packs"] == "packs.iyi.dev"
for action in ("create", "no-op", "update"):
    for field, value in (
        ("custom_domain", "other.iyi.dev"),
        ("project", "another-project"),
        ("deletion_policy", "ABANDON"),
        ("wait_dns_verification", True),
        ("redirect_target", "https://example.test"),
    ):
        candidate = custom_domain_plan("iyi-packs", (action,))
        candidate["resource_changes"][0]["change"]["after"][field] = value
        assert module.check(candidate), ("invalid Packs domain", action, field, value)

# The provider persists an unset redirect as an empty string after creation.
for domain_site in module.CUSTOM_DOMAINS:
    for action in ("no-op", "update"):
        candidate = custom_domain_plan(domain_site, (action,))
        change = candidate["resource_changes"][0]["change"]
        change["after"]["redirect_target"] = ""
        change["before"] = copy.deepcopy(change["after"])
        assert not module.check(candidate), ("unchanged empty redirect", domain_site, action)
        change["after_unknown"] = {"redirect_target": True}
        assert module.check(candidate), ("unknown redirect", domain_site, action)
        change.pop("after_unknown")
        change["after"]["deletion_policy"] = "ABANDON"
        assert module.check(candidate), ("empty redirect must not bypass deletion policy", domain_site, action)

for action in ("create", "no-op", "update"):
    candidate = custom_domain_plan("iyi-guides", (action,))
    change = candidate["resource_changes"][0]["change"]
    change["after"]["redirect_target"] = ""
    assert module.check(candidate), ("empty redirect without persisted before-state", action)

for before, after in (
    ("", "https://example.test"), ("https://example.test", ""),
    (False, False), (0, 0), ([], []),
):
    candidate = custom_domain_plan("iyi-guides", ("update",))
    change = candidate["resource_changes"][0]["change"]
    change["before"] = copy.deepcopy(change["after"])
    change["before"]["redirect_target"] = before
    change["after"]["redirect_target"] = after
    assert module.check(candidate), ("unexpected redirect transition", before, after)

for field, value in (
    ("project", "another-project"), ("site_id", "iyi-packs"),
    ("custom_domain", "other.iyi.dev"), ("deletion_policy", "ABANDON"),
    ("deletion_policy", "DELETE"), ("wait_dns_verification", True),
    ("redirect_target", "https://example.test"),
):
    candidate = custom_domain_plan("iyi-guides", ("update",))
    candidate["resource_changes"][0]["change"]["after"][field] = value
    assert module.check(candidate), (field, value)
candidate = custom_domain_plan("iyi-guides")
candidate["resource_changes"][0]["address"] = 'google_firebase_hosting_custom_domain.sites["iyi-try"]'
assert module.check(candidate), "a custom-domain resource cannot switch site addresses"
for field in ("project", "site_id", "custom_domain", "deletion_policy", "wait_dns_verification", "redirect_target"):
    candidate = custom_domain_plan("iyi-guides")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {field: True}
    assert module.check(candidate), ("unknown domain safety field", field)
for actions in (("forget",), ("delete",), ("delete", "create"), ("create", "delete")):
    assert module.check(custom_domain_plan("iyi-guides", actions)), actions
candidate = custom_domain_plan("iyi-guides")
candidate["resource_changes"] += custom_domain_plan("iyi-try")["resource_changes"]
summary = module.summary(candidate, [])
assert "google_firebase_hosting_custom_domain:iyi-guides" in summary
assert "google_firebase_hosting_custom_domain:iyi-try" in summary

# Hosting site IDs must never be deleted or replaced in either order.
for existing in (False, True):
    for site_id in ("iyi-proxy", "iyi-sum", "iyi-probe", "iyi-packs", "iyi-newsletter", "iyi-try", "iyi-guides"):
        for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
            candidate = plan("google_firebase_hosting_site", actions, {"site_id": site_id}, existing=existing)
            assert module.check(candidate), (existing, site_id, actions)
    for actions in (["forget"], ["read"]):
        assert module.check(plan("google_firebase_hosting_site", actions, site, existing=existing))
    for kind, after in (
        ("google_cloud_run_v2_service", {"name": "iyi-probe-public"}),
        ("google_firebase_hosting_custom_domain", {}),
        ("google_secret_manager_secret_version", {}),
    ):
        for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
            assert module.check(plan(kind, actions, after, existing=existing)), (kind, actions)
    for kind, after in (
        ("google_firebase_hosting_site", {"site_id": "unrelated-site"}),
        ("google_cloud_run_v2_service", {"name": "unrelated-service"}),
        ("google_cloud_run_v2_job", {"name": "unrelated-job"}),
        ("google_project_iam_member", {}),
        ("google_firebase_hosting_release", {}),
        ("google_secret_manager_secret_version", {}),
        ("tls_private_key", {}),
        ("google_billing_budget", {}),
        ("google_project_service", {"project": "iyi-lang", "service": "cloudbilling.googleapis.com"}),
        ("google_project_service", {"project": "iyi-lang", "service": "billingbudgets.googleapis.com"}),
        ("google_project_service", {"project": "another-project", "service": "run.googleapis.com"}),
        ("google_project_service", {"project": "iyi-lang", "service": "artifactregistry.googleapis.com"}),
    ):
        assert module.check(plan(kind, ["create"], after, existing=existing)), (kind, after)

imported = plan("google_firebase_hosting_site", ["no-op"], site, existing=True)
imported["resource_changes"][0]["change"]["importing"] = {"id": "existing"}
assert module.check(imported)
incomplete = plan("google_firebase_hosting_site", ["create"], site)
incomplete["complete"] = False
assert module.check(incomplete)
assert module.check({"prior_state": {"values": {"root_module": []}}, "resource_changes": []})
assert module.check({})

# Data-only state is still an initial plan. A managed child module is not.
data_only = plan("google_firebase_hosting_site", ["update"], site)
data_only["prior_state"] = {
    "values": {"root_module": {"resources": [{"mode": "data"}]}}
}
assert module.check(data_only)
child_state = plan("google_firebase_hosting_site", ["update"], site)
child_state["prior_state"] = {
    "values": {"root_module": {"child_modules": [{"resources": [{"mode": "managed"}]}]}}
}
assert not module.check(child_state)

# The policy accepts the dedicated instance and rejects each material deviation.
import copy
instance = {
    "name": "iyi-newsletter", "project": "iyi-lang", "region": "us-central1", "database_version": "POSTGRES_16",
    "deletion_protection": True,
    "settings": [{"tier": "db-f1-micro", "edition": "ENTERPRISE", "availability_type": "ZONAL",
                  "disk_size": 10, "disk_autoresize_limit": 10, "deletion_protection_enabled": True,
                  "backup_configuration": [{"enabled": True, "point_in_time_recovery_enabled": False,
                     "backup_retention_settings": [{"retained_backups": 7, "retention_unit": "COUNT"}]}],
                  "ip_configuration": [{"ipv4_enabled": True, "ssl_mode": "ENCRYPTED_ONLY",
                                        "authorized_networks": []}]}],
}
database = {"name": "newsletter", "instance": "iyi-newsletter", "project": "iyi-lang", "deletion_policy": "PREVENT"}
def sql_plan(kind, after, actions=("create",)):
    candidate = plan(kind, list(actions), after, existing=True)
    candidate["resource_changes"][0]["address"] = kind + ".newsletter[0]"
    return candidate

for kind, value in (("google_sql_database_instance", instance), ("google_sql_database", database)):
    assert module.check(sql_plan(kind, value), database_provision=False)
    assert not module.check(sql_plan(kind, value), database_provision=True)
    for actions in (("delete",), ("delete", "create"), ("create", "delete")):
        assert module.check(sql_plan(kind, value, actions), database_provision=True)
for field, value in (("tier", "db-custom-16-61440"), ("edition", "ENTERPRISE_PLUS"),
                     ("deletion_protection_enabled", False), ("disk_size", 100),
                     ("disk_autoresize_limit", 100), ("availability_type", "REGIONAL")):
    candidate = copy.deepcopy(instance)
    candidate["settings"][0][field] = value
    assert module.check(sql_plan("google_sql_database_instance", candidate), database_provision=True), field
for field, value in (("ipv4_enabled", False), ("ssl_mode", "ALLOW_UNENCRYPTED_AND_ENCRYPTED"),
                     ("authorized_networks", [{"value": "0.0.0.0/0"}])):
    candidate = copy.deepcopy(instance)
    candidate["settings"][0]["ip_configuration"][0][field] = value
    assert module.check(sql_plan("google_sql_database_instance", candidate), database_provision=True), field
candidate = copy.deepcopy(instance)
candidate["settings"][0]["backup_configuration"][0]["enabled"] = False
assert module.check(sql_plan("google_sql_database_instance", candidate), database_provision=True)
for field, value in (("point_in_time_recovery_enabled", True),
                     ("backup_retention_settings", [{"retained_backups": 1, "retention_unit": "COUNT"}])):
    candidate = copy.deepcopy(instance)
    candidate["settings"][0]["backup_configuration"][0][field] = value
    assert module.check(sql_plan("google_sql_database_instance", candidate), database_provision=True), field
candidate = copy.deepcopy(instance)
candidate["region"] = "us-east1"
assert module.check(sql_plan("google_sql_database_instance", candidate), database_provision=True)
candidate = sql_plan("google_sql_database_instance", instance)
candidate["resource_changes"][0]["change"]["after_unknown"] = {"settings": [{"ip_configuration": [{"authorized_networks": True}]}]}
assert module.check(candidate, database_provision=True)
for kind in ("google_sql_user", "random_password", "google_secret_manager_secret_version", "google_secret_manager_secret"):
    assert module.check(plan(kind, ["create"], {})), kind
assert not module.check(plan("google_project_service", ["create"], {"project": "iyi-lang", "service": "sqladmin.googleapis.com"}))
with (Path(__file__).resolve().parent.parent / "deploy/newsletter.json").open(encoding="utf-8") as source:
    import json
    rollout = json.load(source)
assert set(rollout) == {"database_provision", "database_ready"} and all(type(v) is bool for v in rollout.values())
service = {"name": "iyi-newsletter", "template": [{"service_account": "iyi-newsletter@iyi-lang.iam.gserviceaccount.com", "containers": [{"env": [
    {"name": "DATABASE_URL", "value_source": [{"secret_key_ref": [
        {"secret": "iyi-newsletter-database-url", "version": "latest"}]}]}]}]}]}
assert module.check(plan("google_cloud_run_v2_service", ["create"], service))
assert not module.check(plan("google_cloud_run_v2_service", ["create"], service), database_provision=True, database_ready=True)
wrong = copy.deepcopy(service)
wrong["template"][0]["containers"][0]["env"][0]["value_source"][0]["secret_key_ref"][0]["secret"] = "projects/other/secrets/iyi-newsletter-database-url"
assert module.check(plan("google_cloud_run_v2_service", ["create"], wrong), database_provision=True, database_ready=True)
# Release fixtures use the actual resource addresses and model Terraform traffic.
def release_value(name):
    if name == "iyi-try-runner":
        result = copy.deepcopy(runner)
    else:
        maximum = {"iyi-try": 1, "iyi-guides": 2, "iyi-try-proof": 1}[name]
        account = "iyi-try" if name == "iyi-try-proof" else name
        result = {
            "name": name, "project": "iyi-lang", "location": "us-central1",
            "ingress": "INGRESS_TRAFFIC_ALL", "invoker_iam_disabled": False,
            "scaling": [{"min_instance_count": 0, "max_instance_count": maximum}],
            "template": [{
                "service_account": account + "@iyi-lang.iam.gserviceaccount.com",
                "scaling": [{"max_instance_count": maximum}],
                "containers": [{
                    "image": "front:test" if name in ("iyi-try", "iyi-try-proof") else "guides:test",
                    "env": [{"name": "RUNNER_URL", "value": "" if name == "iyi-try-proof" else "https://runner.example"}],
                }],
            }],
        }
    result["traffic"] = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
                          "revision": name + "-00001", "percent": 100}]
    return result


def release_plan(name, action="update"):
    result = plan("google_cloud_run_v2_service", [action], release_value(name), existing=True)
    change = result["resource_changes"][0]["change"]
    if action != "create":
        change["before"] = copy.deepcopy(change["after"])
    if name == "iyi-try-proof":
        grant = {**invoker, "name": "iyi-try-proof",
                 "member": "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"}
        result["resource_changes"].extend(
            plan("google_cloud_run_v2_service_iam_member", ["create" if action == "create" else "no-op"], grant)["resource_changes"])
        if action == "create":
            result["resource_changes"].extend(release_plan("iyi-try", "create")["resource_changes"])
    return result


def rejects(candidate, message, **kwargs):
    errors = module.check(candidate, **kwargs)
    assert any(message in error for error in errors), (message, errors)


def test_traffic_unchanged_and_known():
    for name in ("iyi-try", "iyi-guides", "iyi-try-runner"):
        for action in ("update", "no-op"):
            for mode in ("any", "pinned"):
                assert not module.check(release_plan(name, action), try_traffic=mode), (name, action, mode)
                for field, value in (("type", "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"),
                                     ("percent", 99), ("tag", "candidate"), ("revision", "different")):
                    candidate = release_plan(name, action)
                    candidate["resource_changes"][0]["change"]["after"]["traffic"][0][field] = value
                    rejects(candidate, "Terraform must not change Try traffic", try_traffic=mode)
                for mask in ({"traffic": True}, {"traffic": [{"revision": True}]}):
                    candidate = release_plan(name, action)
                    candidate["resource_changes"][0]["change"]["after_unknown"] = mask
                    rejects(candidate, "Terraform must not change Try traffic", try_traffic=mode)
                for side in ("before", "after"):
                    candidate = release_plan(name, action)
                    del candidate["resource_changes"][0]["change"][side]["traffic"]
                    rejects(candidate, "Terraform must not change Try traffic", try_traffic=mode)
                candidate = release_plan(name, action)
                change = candidate["resource_changes"][0]["change"]
                change["before"]["traffic"][0]["percent"] = 1
                change["after"]["traffic"][0]["percent"] = True
                rejects(candidate, "Terraform must not change Try traffic", try_traffic=mode)


def test_pinned_requires_one_untagged_revision():
    latest = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
    split = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "old", "percent": 50},
             {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "new", "percent": 50}]
    tagged = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "old", "percent": 100, "tag": "candidate"}]
    incomplete = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "", "percent": 100}]
    wrong_percent = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": "old", "percent": 99}]
    for name in ("iyi-try", "iyi-guides", "iyi-try-runner"):
        for action in ("update", "no-op"):
            for traffic in (latest, split, tagged, incomplete, wrong_percent, []):
                candidate = release_plan(name, action)
                change = candidate["resource_changes"][0]["change"]
                change["before"]["traffic"] = copy.deepcopy(traffic)
                change["after"]["traffic"] = copy.deepcopy(traffic)
                if traffic == incomplete:
                    rejects(candidate, "Terraform must not change Try traffic", try_traffic="any")
                else:
                    assert not module.check(candidate, try_traffic="any"), (name, action, traffic)
                rejects(candidate, "pinned to one untagged revision", try_traffic="pinned")
            candidate = release_plan(name, action)
            change = candidate["resource_changes"][0]["change"]
            change["before"]["traffic"][0]["tag"] = ""
            change["after"]["traffic"][0]["tag"] = ""
            assert not module.check(candidate, try_traffic="pinned"), (name, action)


def test_default_latest_and_cli_mode():
    candidate = release_plan("iyi-try")
    change = candidate["resource_changes"][0]["change"]
    latest = [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}]
    change["before"]["traffic"] = copy.deepcopy(latest)
    change["after"]["traffic"] = copy.deepcopy(latest)
    assert not module.check(candidate), "default mode must accept unchanged LATEST"
    with tempfile.TemporaryDirectory() as directory:
        plan_path = Path(directory) / "plan.json"
        plan_path.write_text(json.dumps(candidate), encoding="utf-8")
        for options, expected in (([], 0), (["--try-traffic", "any"], 0),
                                  (["--try-traffic", "pinned"], 1), (["--try-traffic", "invalid"], 2)):
            result = run_docs_cli([*options, str(plan_path)], capture_output=True, text=True)
            assert result.returncode == expected, ("CLI traffic mode", options, result.stderr)


def test_service_identity_and_caps():
    for name in module.TRY_SERVICES:
        for action in ("create", "update", "no-op"):
            candidate = release_plan(name, action)
            assert not module.check(candidate), (name, action, module.check(candidate))
        for location, bad in (
            (("scaling", 0, "min_instance_count"), 1),
            (("scaling", 0, "max_instance_count"), 100),
            (("template", 0, "scaling", 0, "max_instance_count"), 100),
            (("template", 0, "scaling", 0, "max_instance_count"), True),
        ):
            candidate = release_plan(name)
            obj = candidate["resource_changes"][0]["change"]["after"]
            for key in location[:-1]:
                obj = obj[key]
            obj[location[-1]] = bad
            rejects(candidate, "instance cap")
        for mask in (
            {"scaling": [{"min_instance_count": True}]},
            {"scaling": [{"max_instance_count": True}]},
            {"template": [{"scaling": [{"max_instance_count": True}]}]},
        ):
            candidate = release_plan(name)
            candidate["resource_changes"][0]["change"]["after_unknown"] = mask
            rejects(candidate, "instance cap")
        for field, value, expected in (
            ("name", "iyi-other", "identity"), ("project", "other-project", "identity"),
            ("location", "europe-west1", "identity"), ("ingress", "INGRESS_TRAFFIC_INTERNAL_ONLY", "invoker IAM"),
            ("invoker_iam_disabled", True, "invoker IAM"),
        ):
            candidate = release_plan(name)
            candidate["resource_changes"][0]["change"]["after"][field] = value
            rejects(candidate, expected)
        for field in ("name", "project", "location", "ingress", "invoker_iam_disabled"):
            candidate = release_plan(name)
            candidate["resource_changes"][0]["change"]["after_unknown"] = {field: True}
            rejects(candidate, "identity" if field in ("name", "project", "location") else "invoker IAM")
        candidate = release_plan(name)
        candidate["resource_changes"][0]["address"] = "google_cloud_run_v2_service.unexpected"
        rejects(candidate, "identity")
        candidate = release_plan(name)
        candidate["resource_changes"][0]["change"]["after"]["template"][0]["service_account"] = "other@iyi-lang.iam.gserviceaccount.com"
        rejects(candidate, "runtime identity")
        candidate = release_plan(name)
        candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"service_account": True}]}
        rejects(candidate, "runtime identity")


def test_proof_invoker_grant():
    for action in ("create", "no-op"):
        grant = {**invoker, "name": "iyi-try-proof",
                 "member": "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"}
        candidate = plan("google_cloud_run_v2_service_iam_member", [action], grant, existing=True)
        assert not module.check(candidate), (action, module.check(candidate))
        for field, value in (("member", "allUsers"), ("member", "allAuthenticatedUsers"),
                             ("member", "serviceAccount:someone@iyi-lang.iam.gserviceaccount.com"),
                             ("role", "roles/run.admin"),
                             ("condition", [{"title": "conditional", "expression": "true"}])):
            mutant = copy.deepcopy(candidate)
            mutant["resource_changes"][0]["change"]["after"][field] = value
            rejects(mutant, "unexpected Cloud Run invoker grant")
        for field in ("name", "project", "location", "role", "member", "condition"):
            mutant = copy.deepcopy(candidate)
            mutant["resource_changes"][0]["change"]["after_unknown"] = {field: True}
            rejects(mutant, "unexpected Cloud Run invoker grant")
        mutant = copy.deepcopy(candidate)
        mutant["resource_changes"][0]["address"] = "google_cloud_run_v2_service_iam_member.unexpected"
        rejects(mutant, "unexpected Cloud Run invoker grant")
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"] = [r for r in candidate["resource_changes"] if r["type"] != "google_cloud_run_v2_service_iam_member"]
    rejects(candidate, "proof service requires the deployer invoker grant")
    candidate = release_plan("iyi-try-proof", "create")
    extra = copy.deepcopy(candidate["resource_changes"][1])
    extra["address"] = "google_cloud_run_v2_service_iam_member.extra"
    extra["change"]["after"]["member"] = "allUsers"
    candidate["resource_changes"].append(extra)
    rejects(candidate, "unexpected Cloud Run invoker grant")


def test_proof_initial_template():
    for value in ("https://runner.example", None):
        candidate = release_plan("iyi-try-proof", "create")
        candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = value
        rejects(candidate, "empty RUNNER_URL")
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"].append(
        {"name": "RUNNER_URL", "value": ""})
    rejects(candidate, "empty RUNNER_URL")
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {
        "template": [{"containers": [{"env": [{"value": True}]}]}]}
    rejects(candidate, "empty RUNNER_URL")
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["image"] = "other:test"
    rejects(candidate, "proof image must match")
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"containers": [{"image": True}]}]}
    rejects(candidate, "proof image must match")
    candidate = release_plan("iyi-try-proof")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = "https://runner-tag.example"
    assert not module.check(candidate), "existing proof revisions may target a temporary runner tag"


def test_runner_and_front_relationship():
    for audience in (["https://candidate.example"], "https://candidate.example", False):
        candidate = release_plan("iyi-try-runner")
        candidate["resource_changes"][0]["change"]["after"]["custom_audiences"] = audience
        rejects(candidate, "custom audiences")
    candidate = release_plan("iyi-try-runner")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"custom_audiences": True}
    rejects(candidate, "custom audiences")
    for value in (2, True):
        candidate = release_plan("iyi-try-runner")
        candidate["resource_changes"][0]["change"]["after"]["template"][0]["max_instance_request_concurrency"] = value
        rejects(candidate, "concurrency one")
    candidate = release_plan("iyi-try-runner")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"max_instance_request_concurrency": True}]}
    rejects(candidate, "concurrency one")
    candidate = release_plan("iyi-try", "create")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = ""
    rejects(candidate, "Try front requires a configured runner")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = None
    candidate["resource_changes"][0]["change"]["after_unknown"] = {
        "template": [{"containers": [{"env": [{"value": True}]}]}]}
    rejects(candidate, "Try front requires a configured runner")
    candidate["resource_changes"].extend(release_plan("iyi-try-runner", "create")["resource_changes"])
    assert not module.check(candidate), "an unknown initial runner URI is valid when the runner image is present"
    candidate["resource_changes"][-1]["change"]["after"]["template"][0]["containers"][0]["image"] = ""
    rejects(candidate, "Try front requires a configured runner")


def test_proof_missing_invoker():
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"] = [r for r in candidate["resource_changes"] if r["type"] != "google_cloud_run_v2_service_iam_member"]
    rejects(candidate, "proof service requires the deployer invoker grant")


def test_proof_extra_invoker():
    for member in ("allUsers", "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"):
        candidate = release_plan("iyi-try-proof", "create")
        extra = copy.deepcopy(candidate["resource_changes"][1])
        extra["address"] = "google_cloud_run_v2_service_iam_member.extra"
        extra["change"]["after"]["member"] = member
        candidate["resource_changes"].append(extra)
        rejects(candidate, "unexpected Cloud Run invoker grant")


def test_tainted_runner_recovery():
    for candidate in (replacement, refreshed, with_canonical_grants, with_invoker_create,
                      with_all_refreshed_invoker_creates):
        assert not module.check(candidate), "a previously allowed tainted-runner recovery must remain allowed"


test_proof_missing_invoker()
test_proof_extra_invoker()
test_tainted_runner_recovery()


test_traffic_unchanged_and_known()
test_pinned_requires_one_untagged_revision()
test_default_latest_and_cli_mode()
test_service_identity_and_caps()
test_proof_invoker_grant()
test_proof_initial_template()
test_runner_and_front_relationship()
print("Plan gate accepts safe releases and rejects traffic, identity, IAM, instance, and runner mutations.")


def review_cli_cases():
    cases = []

    def add(name, candidate):
        cases.append((name, json.dumps(candidate)))

    candidate = release_plan("iyi-try-runner")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {"traffic": {"0": {"percent": False}}}
    add("traffic-mask-invalid-shaped-false", candidate)
    for label, traffic in (("null-entry", [None]), ("number-entry", [13]), ("empty-dict", [{}]),
                           ("nan-percent", [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": float("nan")}])):
        candidate = release_plan("iyi-try-runner", "no-op")
        change = candidate["resource_changes"][0]["change"]
        change["before"]["traffic"] = copy.deepcopy(traffic)
        change["after"]["traffic"] = copy.deepcopy(traffic)
        add("malformed-equal-traffic-" + label, candidate)
    candidate = release_plan("iyi-try-runner")
    change = candidate["resource_changes"][0]["change"]
    change["actions"] = ["create"]
    change["after"]["traffic"][0]["tag"] = "candidate"
    add("create-with-existing-before", candidate)
    candidate = release_plan("iyi-try-runner")
    candidate["resource_changes"].append(copy.deepcopy(candidate["resource_changes"][0]))
    add("duplicate-canonical-runner-update", candidate)
    candidate = release_plan("iyi-try")
    candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = ""
    candidate["resource_changes"].append(copy.deepcopy(candidate["resource_changes"][0]))
    add("duplicate-front-skips-runner-url", candidate)
    for drop_grant in (False, True):
        candidate = release_plan("iyi-try-proof", "create")
        proof = candidate["resource_changes"][0]
        proof["change"]["after"]["template"][0]["containers"][0]["image"] = "other:test"
        candidate["resource_changes"].append(copy.deepcopy(proof))
        if drop_grant:
            candidate["resource_changes"] = [r for r in candidate["resource_changes"] if r["type"] != "google_cloud_run_v2_service_iam_member"]
        add("duplicate-proof-skips-image" + ("-and-grant" if drop_grant else ""), candidate)
    candidate = release_plan("iyi-try-proof", "create")
    env = candidate["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]
    env["value_source"] = [{"secret_key_ref": [{"secret": "example", "version": "latest"}]}]
    add("proof-value-source-instead-of-literal", candidate)
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"][0]["change"]["after_unknown"] = {
        "template": [{"containers": [{"env": [{"value_source": True}]}]}]}
    add("proof-unknown-value-source", candidate)
    add("invalid-bookkeeping-types", {"complete": 0, "errored": 1, "resource_changes": []})
    add("empty-resource-list-conflicts-with-prior", {
        "prior_state": {"values": {"root_module": {"resources": [{"mode": "managed"}]}}},
        "resource_changes": [],
    })
    raw = json.dumps(release_plan("iyi-try-runner"))
    cases.append(("duplicate-traffic-json-key", raw.replace('"traffic": [', '"traffic": null, "traffic": [', 1)))
    return cases


def test_review_cli_regressions():
    with tempfile.TemporaryDirectory() as directory:
        plan_path = Path(directory) / "plan.json"
        for name, raw in review_cli_cases():
            plan_path.write_text(raw, encoding="utf-8")
            result = run_docs_cli([str(plan_path)], capture_output=True, text=True)
            assert result.returncode == 1, (name, result.returncode, result.stdout, result.stderr)


def test_proof_independent_cap():
    candidate = release_plan("iyi-try-proof", "create")
    scaling = candidate["resource_changes"][0]["change"]["after"]["template"][0]["scaling"]
    assert scaling == [{"max_instance_count": 1}], "the proof revision cap is independently specified as one"
    assert not module.check(candidate), "the valid proof cap must be accepted"


def test_duplicate_proof_invokers():
    candidate = release_plan("iyi-try-proof", "create")
    candidate["resource_changes"].append(copy.deepcopy(candidate["resource_changes"][1]))
    rejects(candidate, "proof service requires the deployer invoker grant")


test_review_cli_regressions()
test_proof_independent_cap()
test_duplicate_proof_invokers()


def test_public_probe_epoch_plan_keeps_traffic_and_only_changes_epoch():
    before = {"name": "iyi-probe-public",
              "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
              "template": [{"service_account": "iyi-probe@iyi-lang.iam.gserviceaccount.com", "containers": [{"image": "probe:test", "env": [
                  {"name": "IYI_PROBE_EPOCH", "value": "1"},
                  {"name": "PUBLIC_BASE_URL", "value": "https://iyi-probe.web.app"}]}]}]}
    after = copy.deepcopy(before)
    after["template"][0]["containers"][0]["env"][0]["value"] = "2"
    candidate = plan("google_cloud_run_v2_service", ["update"], after, existing=True)
    resource = candidate["resource_changes"][0]
    resource["address"] = 'google_cloud_run_v2_service.services["iyi-probe-public"]'
    resource["change"]["before"] = before
    resource["change"]["after_unknown"] = {"traffic": False}
    assert not module.check(candidate), "public probe epoch-only update must pass"
    first_epoch = copy.deepcopy(candidate)
    first_epoch["resource_changes"][0]["change"]["before"]["template"][0]["containers"][0]["env"].pop(0)
    assert not module.check(first_epoch), "adding the first public probe epoch must pass"
    computed_scaling = copy.deepcopy(candidate)
    computed_change = computed_scaling["resource_changes"][0]["change"]
    computed_change["before"]["scaling"] = computed_change["after"]["scaling"] = [{"min_instance_count": 0, "max_instance_count": 1}]
    computed_change["after_unknown"]["scaling"] = [{"manual_instance_count": True}]
    assert not module.check(computed_scaling), "computed manual count must not hide known min/max scaling"
    computed_change["after_unknown"]["scaling"][0]["max_instance_count"] = True
    assert module.check(computed_scaling), "unknown maximum scaling must fail"
    moved = copy.deepcopy(candidate)
    moved["resource_changes"][0]["change"]["after"]["traffic"][0]["percent"] = 0
    assert module.check(moved), "public probe traffic changes must fail"
    unknown = copy.deepcopy(candidate)
    unknown["resource_changes"][0]["change"]["after_unknown"]["traffic"] = True
    assert module.check(unknown), "unknown public probe traffic must fail"
    unrelated = copy.deepcopy(candidate)
    unrelated["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][1]["value"] = "changed"
    assert module.check(unrelated), "public probe epoch update must not change another template environment value"
    ingress = copy.deepcopy(candidate)
    ingress["resource_changes"][0]["change"]["after"]["ingress"] = "INGRESS_TRAFFIC_INTERNAL_ONLY"
    assert module.check(ingress), "public probe epoch update must not change service ingress"
    image = copy.deepcopy(candidate)
    image["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["image"] = "different:test"
    assert module.check(image), "the apply plan must not combine the epoch with an image change"
    assert not module.check(image, public_probe_allow_image_reference=True), "an advisory PR plan may contain an image reference"
    with tempfile.TemporaryDirectory() as directory:
        plan_path = Path(directory) / "public-probe-plan.json"
        plan_path.write_text(json.dumps(image), encoding="utf-8")
        for event, expected in (("push", 1), ("pull_request", 0)):
            result = run_docs_cli([str(plan_path)], env=os.environ | {"GITHUB_EVENT_NAME": event},
                                  capture_output=True, text=True)
            assert result.returncode == expected, (event, result.returncode, result.stdout, result.stderr)
    unknown_epoch = copy.deepcopy(candidate)
    unknown_epoch["resource_changes"][0]["change"]["after_unknown"]["template"] = [
        {"containers": [{"env": [{"value": True}, False]}]}]
    assert module.check(unknown_epoch), "an unknown public probe epoch must fail"
    unknown_other = copy.deepcopy(candidate)
    unknown_other["resource_changes"][0]["change"]["after_unknown"]["template"] = [
        {"containers": [{"env": [False, {"value": True}]}]}]
    assert module.check(unknown_other), "an unknown non-epoch environment value must fail"


test_public_probe_epoch_plan_keeps_traffic_and_only_changes_epoch()


def test_public_probe_rejects_other_service_fields_and_ambiguous_epochs():
    before = {"name": "iyi-probe-public",
              "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
              "template": [{"service_account": "iyi-probe@iyi-lang.iam.gserviceaccount.com", "containers": [{"image": "probe:test", "env": [
                  {"name": "IYI_PROBE_EPOCH", "value": "1"}]}]}]}
    after = copy.deepcopy(before)
    after["template"][0]["containers"][0]["env"][0]["value"] = "2"
    candidate = plan("google_cloud_run_v2_service", ["update"], after, existing=True)
    resource = candidate["resource_changes"][0]
    resource["address"] = 'google_cloud_run_v2_service.services["iyi-probe-public"]'
    resource["change"]["before"] = before
    resource["change"]["after_unknown"] = {}
    assert not module.check(candidate)
    for field, value in (("custom_audiences", ["https://other.invalid"]),
                         ("iap_enabled", True), ("default_uri_disabled", True)):
        changed = copy.deepcopy(candidate)
        changed["resource_changes"][0]["change"]["after"][field] = value
        assert module.check(changed), f"epoch update must reject changed {field}"
        unknown = copy.deepcopy(candidate)
        unknown["resource_changes"][0]["change"]["after_unknown"][field] = True
        assert module.check(unknown), f"epoch update must reject unknown {field}"
    absent = copy.deepcopy(candidate)
    change = absent["resource_changes"][0]["change"]
    for state in ("before", "after"):
        change[state]["template"][0]["containers"][0]["env"] = []
    change["after_unknown"]["template"] = [{"containers": [{"env": True}]}]
    assert module.check(absent), "unknown environment cannot bypass epoch validation"
    whitespace = copy.deepcopy(candidate)
    whitespace["resource_changes"][0]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = "   "
    assert module.check(whitespace), "whitespace epoch cannot be consumed"
    duplicate = copy.deepcopy(candidate)
    duplicate["resource_changes"].append(copy.deepcopy(duplicate["resource_changes"][0]))
    assert module.check(duplicate), "duplicate public probe rows must fail"


test_public_probe_rejects_other_service_fields_and_ambiguous_epochs()
