#!/usr/bin/env python3
"""Run Terraform's mocked Docs plans through the real public and private policy."""
import copy
import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
from test_support_monitoring import attach_configuration

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_plan", ROOT / "scripts/check-plan.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

# Docs tests hold the packs rollout off, regardless of the committed release flag.
original_check = gate.check
def check_without_packs(plan, **kwargs):
    attach_configuration(plan)
    kwargs.setdefault("packs_flags", {"database_provision": False, "database_ready": False, "catalog_paused": False})
    return original_check(plan, **kwargs)
gate.check = check_without_packs
fixture_dir = tempfile.TemporaryDirectory()
fixture_root = Path(fixture_dir.name)
(fixture_root / "terraform").mkdir()
(fixture_root / "deploy").mkdir()
for source in (ROOT / "terraform").glob("*.tf"):
    shutil.copyfile(source, fixture_root / "terraform" / source.name)
shutil.copyfile(ROOT / "terraform/.terraform.lock.hcl", fixture_root / "terraform/.terraform.lock.hcl")
shutil.copytree(ROOT / "terraform/tests", fixture_root / "terraform/tests")
for source in (ROOT / "deploy").glob("*.json"):
    shutil.copyfile(source, fixture_root / "deploy" / source.name)
# This fixture tests the baked-store service, independently of the current rollout.
(fixture_root / "deploy/docs.json").write_text(json.dumps({"public": True, "pipeline": "off", "on_demand": False}), encoding="utf-8")
(fixture_root / "deploy/packs.json").write_text(json.dumps({"database_provision": False, "database_ready": False, "catalog_paused": False}), encoding="utf-8")
fixture_env = os.environ | {"TF_DATA_DIR": str(ROOT / "terraform/.terraform")}

result = subprocess.run(
    ["terraform", "-chdir=terraform", "test", "-filter=tests/docs_ready.tftest.hcl", "-json", "-verbose", "-no-color"],
    cwd=fixture_root, env=fixture_env, capture_output=True, text=True)
events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
# The verbose plan carries provider schemas; report only Terraform's diagnostics.
assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") in ("diagnostic", "test_run")] or result.stderr
plans = [event["test_plan"] for event in events if event.get("type") == "test_plan"]
assert len(plans) == 1, "expected exactly one Docs plan"
plan = plans[0]
changes = plan["resource_changes"]
creates = {change["address"] for change in changes
           if change.get("mode") == "managed" and change["change"]["actions"] == ["create"]}
docs_creates = {
    'google_cloud_run_v2_service.services["iyi-docs"]',
    'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]',
    'google_firebase_hosting_site.sites["iyi-docs"]',
    'google_firebase_hosting_custom_domain.sites["iyi-docs"]',
}
assert docs_creates <= creates, docs_creates - creates

# Terraform test's verbose test_plan omits variables and planned_values. Build only
# those missing fields from this fixture's configured inputs and its real change rows.
assert "variables" not in plan and "planned_values" not in plan
plan["variables"] = {"docs_accounts_ready": {"value": True}}
plan["planned_values"] = {"root_module": {"resources": [
    {"mode": change["mode"], "type": change["type"], "address": change["address"],
     "values": copy.deepcopy(change["change"]["after"])}
    for change in changes
]}}
image = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs:000000000000-000000000000"
actual_service = next(c for c in changes if c["address"] == 'google_cloud_run_v2_service.services["iyi-docs"]')
assert actual_service["change"]["after"]["invoker_iam_disabled"] is True
assert gate.check(plan, docs_public=True, docs_image=image) == [], gate.check(
    plan, docs_public=True, docs_image=image)

private = copy.deepcopy(plan)
public = copy.deepcopy(plan)
for candidate, mode in ((private, False), (public, True)):
    service = next(c for c in candidate["resource_changes"]
                   if c["address"] == 'google_cloud_run_v2_service.services["iyi-docs"]')
    service["change"]["after"]["invoker_iam_disabled"] = mode
    planned = next(r for r in candidate["planned_values"]["root_module"]["resources"]
                   if r["address"] == service["address"])
    planned["values"]["invoker_iam_disabled"] = mode
    assert gate.check(candidate, docs_public=mode, docs_image=image) == [], gate.check(
        candidate, docs_public=mode, docs_image=image)

# Negative control: the pre-fix Hosting-derived base URL is unknown at first create.
before = copy.deepcopy(private)
docs = next(c for c in before["resource_changes"] if c["address"] == 'google_cloud_run_v2_service.services["iyi-docs"]')
docs["change"]["after"]["template"][0]["containers"][0]["env"].append({"name": "PUBLIC_BASE_URL", "value_source": []})
docs["change"]["after_unknown"]["template"][0]["containers"][0]["env"].append({"value": True, "value_source": []})
assert "invalid or unknown docs service template" in gate.check(before, docs_public=False)
missing = copy.deepcopy(public)
missing["planned_values"]["root_module"]["resources"] = [
    resource for resource in missing["planned_values"]["root_module"]["resources"]
    if resource["address"] != 'google_firebase_hosting_custom_domain.sites["iyi-docs"]'
]
assert gate.check(missing, docs_public=True, docs_image=image), "a missing selected domain must be rejected"
print("The baked-store Docs Terraform fixture and both invoker modes pass; unsafe mutations fail.")
print("Docs creates: " + ", ".join(sorted(docs_creates)))
print("Other mock creates: " + (", ".join(sorted(creates - docs_creates)) or "none"))


def test_try_release_mock_plan():
    result = subprocess.run(
        ["terraform", "-chdir=terraform", "test", "-filter=tests/try_release.tftest.hcl", "-json", "-verbose", "-no-color"],
        cwd=fixture_root, env=fixture_env, capture_output=True, text=True)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") in ("diagnostic", "test_run")] or result.stderr
    plans = [event["test_plan"] for event in events
             if event.get("type") == "test_plan" and event.get("@testrun") == "release_resources"]
    assert len(plans) == 1, "expected exactly one initial Try release plan"
    errors = gate.check(plans[0], docs_public=False)
    assert not errors, ("mock Try release plan rejected", errors)
    print("The initial Try release mock plan passes the plan gate.")


def test_private_domain_readiness():
    # Run the same Terraform configuration and tests with the private flag,
    # without changing the checkout or weakening the public readiness check.
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        tf = root / "terraform"
        (tf / "tests").mkdir(parents=True)
        (root / "deploy").mkdir()
        for source in (ROOT / "terraform").glob("*.tf"):
            shutil.copyfile(source, tf / source.name)
        shutil.copyfile(ROOT / "terraform/.terraform.lock.hcl", tf / ".terraform.lock.hcl")
        shutil.copyfile(ROOT / "terraform/tests/custom_domains.tftest.hcl", tf / "tests/custom_domains.tftest.hcl")
        for name in ("custom-domains.json", "newsletter.json", "packs.json", "packs-catalog.json"):
            shutil.copyfile(ROOT / "deploy" / name, root / "deploy" / name)
        (root / "deploy/docs.json").write_text('{"public": false, "pipeline": "off", "on_demand": false}\n', encoding="utf-8")
        (root / "deploy/packs.json").write_text(json.dumps({"database_provision": False, "database_ready": False, "catalog_paused": False}), encoding="utf-8")
        env = os.environ | {"TF_DATA_DIR": str(ROOT / "terraform/.terraform")}
        result = subprocess.run(
            ["terraform", "-chdir=terraform", "test", "-filter=tests/custom_domains.tftest.hcl",
             "-json", "-verbose", "-no-color"],
            cwd=root, env=env, capture_output=True, text=True)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") in ("diagnostic", "test_run")] or result.stderr
        for name in ("docs_account_not_ready", "docs_account_not_ready_legacy_flag"):
            plans = [event["test_plan"] for event in events
                     if event.get("type") == "test_plan" and event.get("@testrun") == name]
            assert len(plans) == 1, ("missing private readiness plan", name)
            addresses = {change.get("address") for change in plans[0]["resource_changes"]}
            assert 'google_firebase_hosting_custom_domain.sites["iyi-docs"]' not in addresses, name
    print("Private Terraform plans defer the Docs domain with and without the legacy flag.")


def test_pipeline_rollout_modes():
    # Exercise each rollout using an explicit, isolated Terraform fixture.
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        tf = root / "terraform"
        (tf / "tests").mkdir(parents=True)
        (root / "deploy").mkdir()
        for source in (ROOT / "terraform").glob("*.tf"):
            shutil.copyfile(source, tf / source.name)
        shutil.copyfile(ROOT / "terraform/.terraform.lock.hcl", tf / ".terraform.lock.hcl")
        for name in ("custom-domains.json", "newsletter.json", "packs.json", "packs-catalog.json"):
            shutil.copyfile(ROOT / "deploy" / name, root / "deploy" / name)
        (tf / "tests/modes.tftest.hcl").write_text('''
mock_provider "google" {}
mock_provider "google-beta" {}
variables {
  docs_accounts_ready = true
  docs_pipeline_ready = true
  service_images = {
    iyi-docs = "example.test/docs:test"
    iyi-docs-builder = "example.test/pipeline:test"
    iyi-docs-worker = "example.test/pipeline:test"
  }
}
run "mode" {
  command = plan
  override_data {
    target = data.google_service_account.runtime["iyi-docs"]
    values = { email = "iyi-docs@iyi-lang.iam.gserviceaccount.com" }
  }
  override_data {
    target = data.google_storage_bucket.objects["docs"]
    values = { name = "iyi-iyi-lang-docs-objects" }
  }
}
''', encoding="utf-8")
        env = os.environ | {"TF_DATA_DIR": str(ROOT / "terraform/.terraform")}
        for pipeline, on_demand in (("dark", False), ("on", False), ("on", True)):
            (root / "deploy/docs.json").write_text(json.dumps({"public": True, "pipeline": pipeline, "on_demand": on_demand}), encoding="utf-8")
            result = subprocess.run(
                ["terraform", "-chdir=terraform", "test", "-filter=tests/modes.tftest.hcl", "-json", "-verbose", "-no-color"],
                cwd=root, env=env, capture_output=True, text=True)
            events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
            assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") == "diagnostic"] or result.stderr
            plans = [e["test_plan"] for e in events if e.get("type") == "test_plan"]
            assert len(plans) == 1
            resources = {r["address"]: r["change"]["after"] for r in plans[0]["resource_changes"]}
            service = resources['google_cloud_run_v2_service.services["iyi-docs"]']["template"][0]
            container = service["containers"][0]
            envs = {entry["name"]: entry for entry in container["env"]}
            assert envs["DOCS_DIR"]["value"] == ("/docs-store" if pipeline == "on" else "/app/docs-store")
            assert ("DATABASE_URL" in envs) == on_demand
            assert container["resources"][0]["limits"]["memory"] == ("1Gi" if pipeline == "on" else "512Mi")
            if pipeline == "on":
                store = next(v for v in service["volumes"] if v["name"] == "docs-store")
                assert store["gcs"][0]["bucket"] == "iyi-iyi-lang-docs-objects"
                assert store["gcs"][0]["read_only"] is True
                assert store["gcs"][0]["mount_options"] == ["metadata-cache-ttl-secs=10"]
                assert any(m["name"] == "docs-store" and m["mount_path"] == "/docs-store"
                           for m in container["volume_mounts"])
                assert service["execution_environment"] == "EXECUTION_ENVIRONMENT_GEN2"
                assert container["startup_probe"][0]["http_get"][0]["path"] == "/health"
            else:
                assert not service.get("volumes") and not container.get("volume_mounts")
            worker = resources["google_cloud_run_v2_service.docs_worker_b[0]"]["template"][0]["containers"][0]
            assert next(e["value"] for e in worker["env"] if e["name"] == "DOCS_REQUESTS") == ("1" if on_demand else "0")
            assert resources["google_cloud_scheduler_job.docs_tick[0]"]["paused"] is False
    print("Dark, pipeline-on and on-demand Terraform fixtures pass.")


test_try_release_mock_plan()
test_private_domain_readiness()
test_pipeline_rollout_modes()
