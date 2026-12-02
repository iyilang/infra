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


ROLE = "projects/iyi-lang/roles/iyiTryRunnerRecoveryDelete"
MEMBER = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
GRANT_HINT = "bootstrap/bootstrap.sh --apply --grant-runner-recovery-delete"


def runner_unready(service):
    if not isinstance(service, dict) or not isinstance(service.get("metadata"), dict) or not isinstance(service.get("status"), dict):
        return False
    if service["metadata"].get("name") != "iyi-try-runner":
        return False
    status = service["status"]
    return not (status.get("url") or status.get("latestReadyRevisionName") or status.get("traffic")) and ready_false(status.get("conditions"))


def binding_state(iam):
    if not isinstance(iam, dict) or iam.get("auditConfigs", []) != []:
        return "invalid"
    bindings = iam.get("bindings", [])
    if not isinstance(bindings, list):
        return "invalid"
    if not bindings:
        return "missing"
    if len(bindings) != 1 or not isinstance(bindings[0], dict):
        return "invalid"
    binding = bindings[0]
    if (set(binding) - {"role", "members", "condition"} or binding.get("role") != ROLE or
            binding.get("members") != [MEMBER] or binding.get("condition") is not None):
        return "invalid"
    return "exact"


def check_live(service, iam):
    return runner_unready(service) and binding_state(iam) == "exact"


def permissions_scoped(service_permissions, project_permissions):
    return (isinstance(service_permissions, dict) and isinstance(project_permissions, dict) and
            service_permissions.get("permissions") == ["run.services.delete"] and
            project_permissions.get("permissions") == ["resourcemanager.projects.get"])


def read_permissions(url, permissions, token):
    try:
        config = f'header = "Authorization: Bearer {token}"\n'
        result = subprocess.run(
            ["curl", "--config", "-", "--fail", "--silent", "--show-error", "--max-time", "20",
             "--header", "Content-Type: application/json", "--data", json.dumps({"permissions": permissions}), url],
            input=config, check=True, capture_output=True, text=True, timeout=25,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("effective recovery permissions could not be read") from None


def effective_permissions():
    try:
        token = subprocess.run(["gcloud", "auth", "print-access-token", "--quiet"],
                               check=True, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise ValueError("deployer access token could not be read") from None
    if not token or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~+/=" for char in token):
        raise ValueError("deployer access token is invalid")
    service_url = "https://run.googleapis.com/v2/projects/iyi-lang/locations/us-central1/services/iyi-try-runner:testIamPermissions"
    project_url = "https://cloudresourcemanager.googleapis.com/v1/projects/iyi-lang:testIamPermissions"
    service = read_permissions(service_url, ["run.services.delete"], token)
    project = read_permissions(project_url, ["resourcemanager.projects.get", "run.services.delete"], token)
    return service, project


def read_gcloud(args):
    try:
        result = subprocess.run(["gcloud", *args, "--project=iyi-lang", "--region=us-central1", "--format=json"],
                                check=True, capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("Cloud Run recovery evidence could not be read") from None


def main():
    if len(sys.argv) not in (2, 3) or (len(sys.argv) == 3 and sys.argv[2] != "--advisory"):
        raise SystemExit("usage: check-try-recovery-live.py PLAN_JSON [--advisory]")
    advisory = len(sys.argv) == 3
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
        if not runner_unready(service):
            raise ValueError("runner is ready, has traffic, or its status is incomplete")
        state = binding_state(iam)
        if state == "missing":
            if advisory:
                print(f"::notice::Temporary runner delete grant is absent; run {GRANT_HINT} before apply.")
                return
            raise ValueError(f"temporary runner delete grant is absent; run {GRANT_HINT}")
        if state != "exact":
            raise ValueError("runner IAM must contain only the exact temporary recovery delete grant")
        if advisory:
            print("Runner recovery plan: exact service-scoped grant is present; effective permission is checked on apply.")
            return
        service_permissions, project_permissions = effective_permissions()
        if not permissions_scoped(service_permissions, project_permissions):
            if isinstance(project_permissions, dict) and "run.services.delete" in project_permissions.get("permissions", []):
                raise ValueError("project-level runner delete permission is forbidden")
            raise ValueError(f"runner delete permission is not effective; run {GRANT_HINT}")
        print("Runner recovery preflight: unready service, exact service grant, and no project-level delete.")
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise SystemExit(f"Runner recovery preflight refused: {error}")


if __name__ == "__main__":
    main()
