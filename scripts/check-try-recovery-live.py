#!/usr/bin/env python3
"""Verify the tainted runner is still never-ready before the checked apply."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

path = Path(__file__).with_name("check-plan.py")
spec = importlib.util.spec_from_file_location("check_plan", path)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


def ready_false(conditions):
    if not isinstance(conditions, list):
        return False
    ready = [item for item in conditions if isinstance(item, dict) and item.get("type") == "Ready"]
    return len(ready) == 1 and ready[0].get("status") == "False"


def check_live(service, iam):
    if not isinstance(service, dict) or not isinstance(service.get("metadata"), dict) or not isinstance(service.get("status"), dict):
        return False
    if service["metadata"].get("name") != "iyi-try-runner":
        return False
    status = service["status"]
    if (status.get("url") or status.get("latestReadyRevisionName") or status.get("traffic") or
            not ready_false(status.get("conditions"))):
        return False
    if not isinstance(iam, dict) or iam.get("bindings", []) != [] or iam.get("auditConfigs", []) != []:
        return False
    return True


def read_gcloud(args):
    try:
        result = subprocess.run(["gcloud", *args, "--project=iyi-lang", "--region=us-central1", "--format=json"],
                                check=True, capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("Cloud Run recovery evidence could not be read") from None


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: check-try-recovery-live.py PLAN_JSON")
    try:
        plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        changes = plan.get("resource_changes")
        if not isinstance(changes, list):
            raise ValueError("plan has no resource changes")
        recoveries = [item for item in changes if policy.is_tainted_runner_replacement(item)]
        if not recoveries:
            print("No tainted runner recovery in the checked plan.")
            return
        if len(recoveries) != 1:
            raise ValueError("multiple runner recoveries")
        service = read_gcloud(["run", "services", "describe", "iyi-try-runner"])
        iam = read_gcloud(["run", "services", "get-iam-policy", "iyi-try-runner"])
        if not check_live(service, iam):
            raise ValueError("runner is ready, has traffic, has IAM grants, or its status is incomplete")
        print("Runner recovery preflight: no ready revision, traffic, or service IAM grants.")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise SystemExit(f"Runner recovery preflight refused: {error}")


if __name__ == "__main__":
    main()
