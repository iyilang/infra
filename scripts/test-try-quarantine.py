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
  'run services list '*) if [[ "${FAIL_LIST:-false}" == true ]]; then exit 1; fi; printf '%s\\n' iyi-try; if [[ "${ONLY_FRONT:-false}" != true ]]; then echo iyi-guides; fi ;;
  'run services update '*) if [[ "${FAIL_FIRST_UPDATE:-false}" == true && "$*" == *'update iyi-try '* ]]; then exit 1; fi; [[ " $* " == *' --invoker-iam-check '* ]] ;;
  'run services describe iyi-try '*) echo https://iyi-try-test.run.app ;;
  'run services describe iyi-guides '*) echo https://iyi-guides-test.run.app ;;
  *) exit 1 ;;
esac
''', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
if [[ "${GUIDES_HOSTING_PUBLIC:-false}" == true && "$*" == *iyi-guides.web.app* ]]; then printf 200; else printf '%s' "$HTTP_STATUS"; fi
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
    assert failed.returncode != 0 and "run services update iyi-try " in calls and "run services update iyi-guides " in calls, (
        "an anonymously reachable front must not prevent closing the guides service", calls, failed.stderr)
    assert "https://iyi-guides-test.run.app/health" in calls and "https://iyi-guides.web.app/health" in calls, (
        "the second service must be verified even when the first remains public", calls)
    log.write_text("")
    failed_update = subprocess.run(["bash", str(script)], cwd=root,
                                   env=env | {"HTTP_STATUS": "403", "FAIL_FIRST_UPDATE": "true"},
                                   capture_output=True, text=True)
    calls = log.read_text()
    assert failed_update.returncode != 0 and "run services update iyi-guides " in calls and \
        "https://iyi-try-test.run.app/health" in calls and "https://iyi-guides-test.run.app/health" in calls, (
            "both services must be checked after the first update fails", calls, failed_update.stderr)
    log.write_text("")
    failed_list = subprocess.run(["bash", str(script)], cwd=root,
                                 env=env | {"HTTP_STATUS": "403", "FAIL_LIST": "true"},
                                 capture_output=True, text=True)
    calls = log.read_text()
    assert failed_list.returncode != 0 and "run services update iyi-try " in calls and \
        "run services update iyi-guides " in calls, (
            "a failed listing must attempt both services and remain a failure", calls, failed_list.stderr)
    log.write_text("")
    missing = subprocess.run(["bash", str(script)], cwd=root,
                             env=env | {"HTTP_STATUS": "403", "ONLY_FRONT": "true", "GUIDES_HOSTING_PUBLIC": "true"},
                             capture_output=True, text=True)
    calls = log.read_text()
    assert missing.returncode != 0 and "run services update iyi-guides " not in calls and \
        "https://iyi-guides.web.app/health" in calls, (
            "an absent service must not skip verification of its Hosting route", calls, missing.stderr)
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
