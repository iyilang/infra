#!/usr/bin/env python3
"""Exercise public admission guard and plan policy using a fake Terraform CLI."""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    calls = tmp / "calls"
    output = tmp / "github-env"
    output.write_text("")
    (bin_dir / "terraform").write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  *' plan '*) exit "${PLAN_EXIT:-0}" ;;
  *' show '*) printf '{"resource_changes":[{"mode":"managed","type":"google_cloud_run_v2_service","change":{"actions":["create"],"after":{"name":"iyi-try","invoker_iam_disabled":%s}}}]}\\n' "$PLAN_PUBLIC" ;;
  *' apply '*) exit "${APPLY_EXIT:-0}" ;;
  *) exit 1 ;;
esac
''', encoding="utf-8")
    (bin_dir / "terraform").chmod(0o755)
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
        "RUNNER_TEMP": str(tmp), "GITHUB_ENV": str(output), "TF_VAR_try_accounts_ready": "true",
        "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang", "PLAN_PUBLIC": "true",
    }
    script = root / "scripts/try-release.sh"
    result = subprocess.run(["bash", str(script)], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode != 0 and not calls.exists() and output.read_text() == "", "missing proof must not plan"
    invalid = subprocess.run(["bash", str(script)], cwd=root,
                             env=env | {"IYI_TRY_PROOF_PASSED": "true", "PLAN_PUBLIC": "false"}, capture_output=True, text=True)
    assert invalid.returncode != 0 and " apply " not in calls.read_text() and output.read_text() == "", (
        "a rejected public plan must not apply", invalid.stdout, invalid.stderr)
    calls.write_text("")
    applied = subprocess.run(["bash", str(script)], cwd=root, env=env | {"IYI_TRY_PROOF_PASSED": "true"}, capture_output=True, text=True)
    assert applied.returncode == 0 and " apply " in calls.read_text() and output.read_text() == "TF_VAR_try_public_access=true\n", (
        "only a checked apply can authorize Hosting", applied.stdout, applied.stderr)
print("Try public admission requires proof and an accepted Terraform plan.")
