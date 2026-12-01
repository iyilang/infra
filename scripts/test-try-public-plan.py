#!/usr/bin/env python3
"""Exercise public admission guard and plan policy using a fake Terraform CLI."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent


def front_change(name):
    before = {"name": name, "project": "iyi-lang", "location": "us-central1",
              "invoker_iam_disabled": False, "template": [{"timeout": "60s"}]}
    after = copy.deepcopy(before)
    after["invoker_iam_disabled"] = True
    return {"mode": "managed", "type": "google_cloud_run_v2_service",
            "address": f'google_cloud_run_v2_service.services["{name}"]',
            "change": {"actions": ["update"], "before": before, "after": after, "after_unknown": {}}}


def runner_change():
    before = {"name": "iyi-try-runner", "invoker_iam_disabled": False,
              "scaling": [{"max_instance_count": 1}],
              "template": [{"max_instance_request_concurrency": 1, "containers": [{"image": "old"}]}]}
    after = copy.deepcopy(before)
    after["template"][0]["containers"][0]["image"] = "new"
    return {"mode": "managed", "type": "google_cloud_run_v2_service",
            "address": 'google_cloud_run_v2_service.try_runner["iyi-try-runner"]',
            "change": {"actions": ["update"], "before": before, "after": after, "after_unknown": {}}}


plan = {"prior_state": {"values": {"root_module": {"resources": [{"mode": "managed"}]}}},
        "resource_changes": [front_change("iyi-try"), front_change("iyi-guides")]}

spec = importlib.util.spec_from_file_location("public_plan", root / "scripts/check-try-public-plan.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
assert not guard.check(plan), "the two exact transitions must pass"
stable = copy.deepcopy(plan)
unchanged_runner = runner_change()
unchanged_runner["change"]["actions"] = ["no-op"]
unchanged_runner["change"]["after"] = copy.deepcopy(unchanged_runner["change"]["before"])
stable["resource_changes"].append(unchanged_runner)
assert not guard.check(stable), "unrelated no-op resources must be allowed"

invalid_plans = []
changed_timeout = copy.deepcopy(plan)
changed_timeout["resource_changes"][0]["change"]["after"]["template"][0]["timeout"] = "30s"
invalid_plans.append(changed_timeout)
unknown = copy.deepcopy(plan)
unknown["resource_changes"][0]["change"]["after_unknown"] = {"template": [{"timeout": True}]}
invalid_plans.append(unknown)
created = copy.deepcopy(plan)
created["resource_changes"][0]["change"]["actions"] = ["create"]
invalid_plans.append(created)
missing = copy.deepcopy(plan)
missing["resource_changes"].pop()
invalid_plans.append(missing)
duplicate = copy.deepcopy(plan)
duplicate["resource_changes"].append(front_change("iyi-try"))
invalid_plans.append(duplicate)
drifted = copy.deepcopy(plan)
drifted["resource_drift"] = [runner_change()]
invalid_plans.append(drifted)
output_changed = copy.deepcopy(plan)
output_changed["output_changes"] = {"urls": {"actions": ["update"]}}
invalid_plans.append(output_changed)
for field, value in (("image", "new"), ("service_account", "changed"), ("timeout", "1s")):
    candidate = copy.deepcopy(plan)
    runner = runner_change()
    runner["change"]["after"] = copy.deepcopy(runner["change"]["before"])
    if field == "image":
        runner["change"]["after"]["template"][0]["containers"][0]["image"] = value
    else:
        runner["change"]["after"]["template"][0][field] = value
    candidate["resource_changes"].append(runner)
    invalid_plans.append(candidate)
assert all(guard.check(candidate) for candidate in invalid_plans), "all non-admission changes must be rejected"

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    calls = tmp / "calls"
    output = tmp / "github-output"
    output.write_text("")
    (bin_dir / "terraform").write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *' plan '*) exit "${PLAN_EXIT:-0}" ;;
  *' show '*) printf '%s\\n' "$PLAN_JSON" ;;
  *' apply '*) exit "${APPLY_EXIT:-0}" ;;
  *) exit 1 ;;
esac
''', encoding="utf-8")
    (bin_dir / "terraform").chmod(0o755)
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
        "RUNNER_TEMP": str(tmp), "GITHUB_OUTPUT": str(output), "TF_VAR_try_accounts_ready": "true",
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "PLAN_JSON": json.dumps(plan),
    }
    script = root / "scripts/try-release.sh"
    result = subprocess.run(["bash", str(script)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode != 0 and not calls.exists() and output.read_text() == "", "missing proof must not plan"
    calls.write_text("")
    accepted = subprocess.run(["bash", str(script)], cwd=root, env=env | {"IYI_TRY_PROOF_PASSED": "true"}, capture_output=True, text=True)
    assert accepted.returncode == 0 and " apply " in calls.read_text() and output.read_text() == "public=true\n", (
        "the two exact invoker transitions should apply", accepted.stdout, accepted.stderr)
    calls.write_text("")
    output.write_text("")
    unsafe = copy.deepcopy(plan)
    unsafe["resource_changes"].append(runner_change())
    rejected = subprocess.run(["bash", str(script)], cwd=root,
                              env=env | {"IYI_TRY_PROOF_PASSED": "true", "PLAN_JSON": json.dumps(unsafe)},
                              capture_output=True, text=True)
    assert rejected.returncode != 0 and " apply " not in calls.read_text() and output.read_text() == "", (
        "a concurrent runner image change must prevent public admission", rejected.stdout, rejected.stderr)
print("Try public admission requires proof and rejects runner changes after proof.")
