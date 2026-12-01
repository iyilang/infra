#!/usr/bin/env python3
"""Exercise pre-apply admission quarantine with local command stubs."""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    log = tmp / "calls"
    (bin_dir / "gcloud").write_text('''#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
case "$*" in
  'run services list '*) printf '%s\\n' iyi-try iyi-guides ;;
  'run services update '*) [[ " $* " == *' --invoker-iam-check '* ]] ;;
  'run services describe iyi-try '*) echo https://iyi-try-test.run.app ;;
  'run services describe iyi-guides '*) echo https://iyi-guides-test.run.app ;;
  *) exit 1 ;;
esac
''', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
printf '%s' "$HTTP_STATUS"
''', encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(log),
        "TF_VAR_try_accounts_ready": "true", "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
    }
    script = root / "scripts/try-quarantine.sh"
    failed = subprocess.run(["bash", str(script)], cwd=root, env=env | {"HTTP_STATUS": "200"}, capture_output=True, text=True)
    calls = log.read_text()
    assert failed.returncode != 0 and "run services update iyi-try " in calls and "run services update iyi-guides " not in calls, (
        "an anonymously reachable front must stop quarantine before later updates", calls, failed.stderr)
    log.write_text("")
    passed = subprocess.run(["bash", str(script)], cwd=root, env=env | {"HTTP_STATUS": "403"}, capture_output=True, text=True)
    calls = log.read_text()
    assert passed.returncode == 0 and "run services update iyi-try " in calls and "run services update iyi-guides " in calls, (
        "both existing services must be closed", calls, passed.stderr)
    log.write_text("")
    disabled = subprocess.run(["bash", str(script)], cwd=root,
                              env=env | {"TF_VAR_try_accounts_ready": "false", "HTTP_STATUS": "200"})
    assert disabled.returncode == 0 and log.read_text() == "", "disabled readiness must make no cloud calls"
print("Try quarantine refuses public services and checks both endpoints before deployment.")
