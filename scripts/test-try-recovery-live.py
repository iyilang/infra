#!/usr/bin/env python3
"""Exercise live recovery evidence checks without contacting Cloud Run."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("recovery_live", root / "scripts/check-try-recovery-live.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
service = {"metadata": {"name": "iyi-try-runner"}, "status": {
    "url": None, "latestReadyRevisionName": None, "traffic": None,
    "conditions": [{"type": "Ready", "status": "False"}],
}}
role = "projects/iyi-lang/roles/iyiTryRunnerRecoveryDelete"
member = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
iam = {"bindings": [{"role": role, "members": [member]}]}
assert module.check_live(service, iam), "the exact service-scoped recovery grant must be accepted"
assert not module.check_live(service, {"etag": "ACAB"}), "a missing delete grant must block recovery"
for bad_iam in (
    {"bindings": [{"role": role, "members": [member], "condition": {"expression": "true"}}]},
    {"bindings": [{"role": role, "members": [member, "allUsers"]}]},
    {"bindings": [{"role": role, "members": ["serviceAccount:other@iyi-lang.iam.gserviceaccount.com"]}]},
    {"bindings": [{"role": "roles/run.admin", "members": [member]}]},
    {"bindings": iam["bindings"] + [{"role": "roles/run.invoker", "members": [member]}]},
):
    assert not module.check_live(service, bad_iam), ("unexpected service policy accepted", bad_iam)
for field, value in (("url", "https://runner.run.app"),
                     ("latestReadyRevisionName", "iyi-try-runner-00001"),
                     ("traffic", [{"percent": 100}]),
                     ("conditions", [{"type": "Ready", "status": "True"}]),
                     ("conditions", [])):
    candidate = copy.deepcopy(service)
    candidate["status"][field] = value
    assert not module.check_live(candidate, iam), (field, value)
assert not module.check_live(service, {"bindings": [{"role": "roles/run.invoker", "members": ["allUsers"]}]})
assert module.permissions_scoped({"permissions": ["run.services.delete"]},
                                 {"permissions": ["resourcemanager.projects.get"]})
assert not module.permissions_scoped({"permissions": []}, {"permissions": ["resourcemanager.projects.get"]})
assert not module.permissions_scoped({"permissions": ["run.services.delete"]},
                                     {"permissions": ["resourcemanager.projects.get", "run.services.delete"]})
assert not module.permissions_scoped({"permissions": ["run.services.delete"]}, {})
assert not module.check_live(service, {"auditConfigs": [{"service": "allServices"}]})
assert not module.check_live({}, iam)

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    calls = tmp / "calls"
    (bin_dir / "gcloud").write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
if [[ "${FAIL_GCLOUD:-false}" == true ]]; then exit 1; fi
if [[ "$*" == *'auth print-access-token'* ]]; then echo local-fake-token; elif [[ "$*" == *get-iam-policy* ]]; then printf '%s\\n' "$IAM_JSON"; else printf '%s\\n' "$SERVICE_JSON"; fi
''', encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
config=$(cat)
[[ "$config" == *local-fake-token* ]] || exit 1
if [[ "$*" == *cloudresourcemanager.googleapis.com* ]]; then printf '%s\\n' "$PROJECT_PERMISSIONS"; else printf '%s\\n' "$SERVICE_PERMISSIONS"; fi
''', encoding="utf-8")
    (bin_dir / "curl").chmod(0o755)
    plan_file = tmp / "plan.json"
    before = {"id": "projects/iyi-lang/locations/us-central1/services/iyi-try-runner", "name": "iyi-try-runner",
              "project": "iyi-lang", "location": "us-central1", "deletion_protection": False,
              "invoker_iam_disabled": False, "latest_ready_revision": None, "uri": None}
    after = {"name": "iyi-try-runner", "project": "iyi-lang", "location": "us-central1"}
    resource = {"mode": "managed", "type": "google_cloud_run_v2_service",
                "address": 'google_cloud_run_v2_service.try_runner["iyi-try-runner"]',
                "action_reason": "replace_because_tainted",
                "change": {"actions": ["delete", "create"], "before": before, "after": after}}
    plan_file.write_text(json.dumps({"resource_changes": [resource]}), encoding="utf-8")
    env = os.environ | {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
                        "SERVICE_JSON": json.dumps(service), "IAM_JSON": json.dumps(iam),
                        "SERVICE_PERMISSIONS": json.dumps({"permissions": ["run.services.delete"]}),
                        "PROJECT_PERMISSIONS": json.dumps({"permissions": ["resourcemanager.projects.get"]})}
    script = root / "scripts/check-try-recovery-live.py"
    missing_env = env | {"IAM_JSON": "{}"}
    advisory = subprocess.run(["python3", str(script), str(plan_file), "--advisory"], cwd=root,
                              env=missing_env, capture_output=True, text=True)
    assert advisory.returncode == 0 and "::notice::" in advisory.stdout and "--grant-runner-recovery-delete" in advisory.stdout, (
        "PR plan must warn, not fail, when the temporary grant is absent", advisory.stdout, advisory.stderr)
    missing = subprocess.run(["python3", str(script), str(plan_file)], cwd=root,
                             env=missing_env, capture_output=True, text=True)
    assert missing.returncode != 0 and "--grant-runner-recovery-delete" in missing.stderr, (
        "checked apply must fail clearly when the temporary grant is absent", missing.stdout, missing.stderr)
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and len(calls.read_text().splitlines()) == 5, (result.stdout, result.stderr)
    assert "local-fake-token" not in calls.read_text(), "access tokens must not appear in command arguments"
    refreshed_resource = copy.deepcopy(resource)
    refreshed_resource["change"]["before"].update({"latest_ready_revision": "", "uri": ""})
    refreshed_file = tmp / "refreshed-plan.json"
    refreshed_file.write_text(json.dumps({"resource_changes": [refreshed_resource]}), encoding="utf-8")
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(refreshed_file)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and len(calls.read_text().splitlines()) == 5, (
        "a refreshed tainted runner must still receive the live IAM and readiness preflight", result.stdout, result.stderr)
    ready = copy.deepcopy(service)
    ready["status"]["latestReadyRevisionName"] = "iyi-try-runner-00001"
    result = subprocess.run(["python3", str(script), str(refreshed_file)], cwd=root,
                            env=env | {"SERVICE_JSON": json.dumps(ready)}, capture_output=True, text=True)
    assert result.returncode != 0, "refreshed plans must still refuse an actually ready runner"
    calls.write_text("")
    advisory_exact = subprocess.run(["python3", str(script), str(plan_file), "--advisory"], cwd=root,
                                    env=env, capture_output=True, text=True)
    assert advisory_exact.returncode == 0 and len(calls.read_text().splitlines()) == 2, (
        "PR advisory must not require deployer permissions", advisory_exact.stdout, advisory_exact.stderr)
    broad = subprocess.run(["python3", str(script), str(plan_file)], cwd=root,
                           env=env | {"PROJECT_PERMISSIONS": json.dumps({"permissions": [
                               "resourcemanager.projects.get", "run.services.delete"]})},
                           capture_output=True, text=True)
    assert broad.returncode != 0 and "project-level" in broad.stderr, "project-wide delete must be refused"
    unavailable = subprocess.run(["python3", str(script), str(plan_file)], cwd=root,
                                 env=env | {"SERVICE_PERMISSIONS": json.dumps({"permissions": []})},
                                 capture_output=True, text=True)
    assert unavailable.returncode != 0 and "--grant-runner-recovery-delete" in unavailable.stderr, (
        "ineffective service grant must fail with the operator action")
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root,
                            env=env | {"FAIL_GCLOUD": "true"}, capture_output=True, text=True)
    assert result.returncode != 0, "unreadable live evidence must refuse replacement"
    plan_file.write_text(json.dumps({"resource_changes": []}), encoding="utf-8")
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and calls.read_text() == "", "ordinary plans must not query the runner"
print("Runner recovery refuses ready, routed, privileged and unreadable services.")
