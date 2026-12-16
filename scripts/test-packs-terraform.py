#!/usr/bin/env python3
"""Plan enabled packs resources with mock providers and inspect dependency edges."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from test_support_monitoring import attach_configuration

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as tmp:
    temp = Path(tmp)
    tf = temp / "terraform"
    tests = tf / "tests"
    tests.mkdir(parents=True)
    (temp / "deploy").mkdir()
    for source in (root / "terraform").glob("*.tf"):
        shutil.copyfile(source, tf / source.name)
    shutil.copyfile(root / "terraform/.terraform.lock.hcl", tf / ".terraform.lock.hcl")
    # Graph inspection uses local in-memory test configuration, never the GCS backend.
    terraform_config = tf / "terraform.tf"
    text = terraform_config.read_text()
    backend = '  backend "gcs" {\n    bucket = "iyi-lang-tfstate"\n    prefix = "iyi"\n  }\n'
    if text.count(backend) != 1:
        raise ValueError("unexpected Terraform backend declaration")
    terraform_config.write_text(text.replace(backend, ""))
    for source in (root / "deploy").glob("*.json"):
        shutil.copyfile(source, temp / "deploy" / source.name)
    (temp / "deploy/packs.json").write_text(json.dumps({"database_provision": False, "database_ready": False, "catalog_paused": False}))
    (temp / "deploy/newsletter.json").write_text(json.dumps({"database_provision": True, "database_ready": False}))
    shutil.copyfile(root / "terraform/tests/packs_disabled.tftest.hcl", tests / "packs_disabled.tftest.hcl")
    env = os.environ | {"TF_DATA_DIR": str(root / "terraform/.terraform"), "TF_VAR_docs_accounts_ready": "true",
                        "TF_VAR_docs_pipeline_ready": "true"}
    subprocess.run(["terraform", f"-chdir={tf}", "test", "-no-color"], check=True, env=env)
    print("Disabled packs plan passed with provisioning explicitly false.")
    (temp / "deploy/packs.json").write_text(json.dumps({"database_provision": True, "database_ready": False, "catalog_paused": False}))
    (tests / "packs_enabled.tftest.hcl").write_text('''
mock_provider "google" {}
mock_provider "google-beta" {}
variables {
  docs_accounts_ready = true
  service_images = { iyi-packs-catalog = "example.test/packs-catalog:approved" }
}
run "enabled_catalog" {
  command = plan
  override_data {
    target = data.google_service_account.runtime["iyi-packs-catalog"]
    values = { email = "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com" }
  }
  assert {
    condition = length(google_sql_database.packs) == 1 && length(google_cloud_scheduler_job.packs_catalog) == 1 && contains(keys(google_cloud_run_v2_job.jobs), "iyi-packs-catalog")
    error_message = "Enabled database, scheduler and catalog job must all be planned."
  }
  assert {
    condition = (
      one(one(one(google_cloud_run_v2_job.jobs["iyi-packs-catalog"].template).template).volumes).name == "cloudsql" &&
      one(one(one(one(google_cloud_run_v2_job.jobs["iyi-packs-catalog"].template).template).containers).volume_mounts).name == "cloudsql" &&
      one(one(one(one(google_cloud_run_v2_job.jobs["iyi-packs-catalog"].template).template).containers).volume_mounts).mount_path == "/cloudsql"
    )
    error_message = "The job must use the reserved Cloud SQL volume name and mount path."
  }
  assert {
    condition = google_cloud_scheduler_job.packs_catalog[0].schedule == "17 */6 * * *" && google_cloud_scheduler_job.packs_catalog[0].paused == false
    error_message = "The scheduler must use the approved cadence and be unpaused."
  }
}
''')
    env = os.environ | {"TF_DATA_DIR": str(root / "terraform/.terraform"), "TF_VAR_docs_accounts_ready": "true",
                        "TF_VAR_service_images": json.dumps({"iyi-packs-catalog": "example.test/packs-catalog:approved"})}
    subprocess.run(["terraform", f"-chdir={tf}", "test", "-no-color"], check=True, env=env)
    result = subprocess.run(["terraform", f"-chdir={tf}", "test", "-json", "-verbose", "-no-color"],
                            check=True, env=env, capture_output=True, text=True)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    plans = [event["test_plan"] for event in events if event.get("type") == "test_plan" and event.get("@testrun") == "enabled_catalog"]
    if len(plans) != 1:
        raise AssertionError("enabled catalog mock plan missing")
    attach_configuration(plans[0])
    spec = importlib.util.spec_from_file_location("gate", root / "scripts/check-plan.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    errors = gate.check(plans[0], database_provision=True, docs_public=False,
                        packs_flags={"database_provision": True, "database_ready": False, "catalog_paused": False},
                        packs_image="example.test/packs-catalog:approved")
    refreshed = copy.deepcopy(plans[0])
    job = next(item for item in refreshed["resource_changes"]
               if item.get("address") == 'google_cloud_run_v2_job.jobs["iyi-packs-catalog"]')
    job["change"]["after"]["template"][0]["delay_execution"] = False
    refreshed_errors = gate.check(refreshed, database_provision=True, docs_public=False,
                                  packs_flags={"database_provision": True, "database_ready": False, "catalog_paused": False},
                                  packs_image="example.test/packs-catalog:approved")
    if refreshed_errors:
        raise AssertionError(("refreshed job plan refused", refreshed_errors))
    if errors:
        for item in plans[0]["resource_changes"]:
            if item.get("address") in ('google_cloud_run_v2_job.jobs["iyi-packs-catalog"]',
                                       "google_cloud_scheduler_job.packs_catalog[0]"):
                print(json.dumps(item["change"], sort_keys=True))
        raise AssertionError(("enabled catalog Terraform plan refused", errors))
    graph = subprocess.run(["terraform", f"-chdir={tf}", "graph"], check=True,
                           env=env, stdout=subprocess.PIPE, text=True).stdout
    lines = graph.splitlines()
    scheduler = 'google_cloud_scheduler_job.packs_catalog'
    for dependency in ('google_cloud_run_v2_job.jobs', 'google_sql_database.packs'):
        if not any(scheduler in line and dependency in line and ' -> ' in line for line in lines):
            raise AssertionError(f"scheduler dependency missing: {dependency}")
    print("Enabled Terraform plan passes the plan gate; Scheduler job/database dependency edges passed.")

    (temp / "deploy/packs.json").write_text(json.dumps({"database_provision": True, "database_ready": True, "catalog_paused": False}))
    (temp / "deploy/newsletter.json").write_text(json.dumps({"database_provision": True, "database_ready": True}))
    (tests / "packs_services.tftest.hcl").write_text('''
mock_provider "google" {}
mock_provider "google-beta" {}
variables {
  docs_accounts_ready = true
  service_images = {
    iyi-packs-catalog = "example.test/packs-catalog:approved"
    iyi-packs = "example.test/packs:approved"
    iyi-newsletter = "example.test/newsletter:approved"
  }
}
run "service_mounts" {
  command = plan
  override_data {
    target = data.google_service_account.runtime["iyi-packs"]
    values = { email = "iyi-packs@iyi-lang.iam.gserviceaccount.com" }
  }
  override_data {
    target = data.google_service_account.runtime["iyi-packs-catalog"]
    values = { email = "iyi-packs-catalog@iyi-lang.iam.gserviceaccount.com" }
  }
  assert {
    condition = alltrue([
      for name in ["iyi-packs", "iyi-newsletter"] :
      one(one(google_cloud_run_v2_service.services[name].template).volumes).name == "cloudsql" &&
      one(one(one(google_cloud_run_v2_service.services[name].template).containers).volume_mounts).name == "cloudsql" &&
      one(one(one(google_cloud_run_v2_service.services[name].template).containers).volume_mounts).mount_path == "/cloudsql"
    ])
    error_message = "Both services must use the reserved Cloud SQL volume name and mount path."
  }
}
''')
    result = subprocess.run(["terraform", f"-chdir={tf}", "test", "-filter=tests/packs_services.tftest.hcl", "-json", "-verbose", "-no-color"],
                            check=True, env=env, capture_output=True, text=True)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    service_plans = [event["test_plan"] for event in events if event.get("type") == "test_plan" and event.get("@testrun") == "service_mounts"]
    if len(service_plans) != 1:
        raise AssertionError("service mount mock plan missing")
    attach_configuration(service_plans[0])
    errors = gate.check(service_plans[0], database_provision=True, database_ready=True, docs_public=False,
                        packs_flags={"database_provision": True, "database_ready": True, "catalog_paused": False},
                        packs_image="example.test/packs-catalog:approved")
    if errors:
        raise AssertionError(("service mount Terraform plan refused", errors))
    print("Packs and newsletter service mounts use cloudsql and pass the plan gate.")
