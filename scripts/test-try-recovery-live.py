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
iam = {"etag": "ACAB"}
assert module.check_live(service, iam)
for field, value in (("url", "https://runner.run.app"),
                     ("latestReadyRevisionName", "iyi-try-runner-00001"),
                     ("traffic", [{"percent": 100}]),
                     ("conditions", [{"type": "Ready", "status": "True"}]),
                     ("conditions", [])):
    candidate = copy.deepcopy(service)
    candidate["status"][field] = value
    assert not module.check_live(candidate, iam), (field, value)
assert not module.check_live(service, {"bindings": [{"role": "roles/run.invoker", "members": ["allUsers"]}]})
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
if [[ "$*" == *get-iam-policy* ]]; then printf '%s\\n' "$IAM_JSON"; else printf '%s\\n' "$SERVICE_JSON"; fi
''', encoding="utf-8")
    (bin_dir / "gcloud").chmod(0o755)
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
                        "SERVICE_JSON": json.dumps(service), "IAM_JSON": json.dumps(iam)}
    script = root / "scripts/check-try-recovery-live.py"
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and len(calls.read_text().splitlines()) == 2, (result.stdout, result.stderr)
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root,
                            env=env | {"FAIL_GCLOUD": "true"}, capture_output=True, text=True)
    assert result.returncode != 0, "unreadable live evidence must refuse replacement"
    plan_file.write_text(json.dumps({"resource_changes": []}), encoding="utf-8")
    calls.write_text("")
    result = subprocess.run(["python3", str(script), str(plan_file)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and calls.read_text() == "", "ordinary plans must not query the runner"
print("Runner recovery refuses ready, routed, privileged and unreadable services.")
