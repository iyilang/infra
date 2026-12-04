#!/usr/bin/env python3
"""Exercise pre-apply and containment quarantine with local command stubs."""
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
  'run services get-iam-policy iyi-try '*|'run services get-iam-policy iyi-guides '*)
    service=${*:4:1}
    if [[ ",${PUBLIC_SERVICES:-}," == *",$service,"* ]]; then
      echo '{"bindings":[{"role":"roles/run.invoker","members":["allUsers"]}]}'
    else
      echo '{"etag":"stub"}'
    fi ;;
  'run services remove-iam-policy-binding '*)
    [[ "${FAIL_REMOVE:-false}" != true ]] ;;
  'run services update '*) if [[ "${FAIL_FIRST_UPDATE:-false}" == true && "$*" == *'update iyi-try '* ]]; then exit 1; fi; [[ " $* " == *' --invoker-iam-check '* ]] ;;
  'run services describe iyi-try '*) echo https://iyi-try-test.run.app ;;
  'run services describe iyi-guides '*) echo https://iyi-guides-test.run.app ;;
  *) exit 1 ;;
esac
''', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
if [[ -n "${HTTP_SEQUENCE:-}" ]]; then
  seq_file="$CALLS.seq"
  index=$(( $(cat "$seq_file" 2>/dev/null || echo 0) ))
  IFS=, read -r -a codes <<<"$HTTP_SEQUENCE"
  code=${codes[$(( index < ${#codes[@]} ? index : ${#codes[@]} - 1 ))]}
  echo $(( index + 1 )) > "$seq_file"
  printf '%s' "$code"
  exit 0
fi
if [[ "${GUIDES_HOSTING_PUBLIC:-false}" == true && "$*" == *iyi-guides.web.app* ]]; then printf 200; else printf '%s' "$HTTP_STATUS"; fi
''', encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(log),
        "TF_VAR_try_accounts_ready": "true", "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "IYI_TRY_QUARANTINE_WAIT": "0",
    }
    script = root / "scripts/try-quarantine.sh"

    def run(extra, *, reset=True):
        if reset:
            log.write_text("", encoding="utf-8")
            (Path(str(log) + ".seq")).unlink(missing_ok=True)
        return subprocess.run(["bash", str(script)], cwd=root, env=env | extra, capture_output=True, text=True)

    failed = run({"HTTP_STATUS": "200"})
    calls = log.read_text()
    assert failed.returncode != 0 and "run services update iyi-try " in calls and "run services update iyi-guides " in calls, (
        "an anonymously reachable front must not prevent closing the guides service", calls, failed.stderr)
    assert "https://iyi-guides-test.run.app/health" in calls and "https://iyi-guides.web.app/health" in calls, (
        "the second service must be verified even when the first remains public", calls)

    failed_update = run({"HTTP_STATUS": "403", "FAIL_FIRST_UPDATE": "true"})
    calls = log.read_text()
    assert failed_update.returncode != 0 and "run services update iyi-guides " in calls and \
        "https://iyi-try-test.run.app/health" in calls and "https://iyi-guides-test.run.app/health" in calls, (
            "both services must be checked after the first update fails", calls, failed_update.stderr)

    failed_list = run({"HTTP_STATUS": "403", "FAIL_LIST": "true"})
    calls = log.read_text()
    assert failed_list.returncode != 0 and "run services update iyi-try " in calls and \
        "run services update iyi-guides " in calls, (
            "a failed listing must attempt both services and remain a failure", calls, failed_list.stderr)

    missing = run({"HTTP_STATUS": "403", "ONLY_FRONT": "true", "GUIDES_HOSTING_PUBLIC": "true"})
    calls = log.read_text()
    assert missing.returncode != 0 and "run services update iyi-guides " not in calls and \
        "https://iyi-guides.web.app/health" in calls, (
            "an absent service must not skip verification of its Hosting route", calls, missing.stderr)

    passed = run({"HTTP_STATUS": "403"})
    calls = log.read_text()
    assert passed.returncode == 0 and "run services update iyi-try " in calls and "run services update iyi-guides " in calls, (
        "both existing services must be closed", calls, passed.stderr)

    public = run({"HTTP_STATUS": "403", "PUBLIC_SERVICES": "iyi-guides"})
    calls = log.read_text()
    assert public.returncode == 0 and (
        "remove-iam-policy-binding iyi-guides --project=iyi-lang --region=us-central1 --member=allUsers "
        "--role=roles/run.invoker --quiet") in calls and "--member=allAuthenticatedUsers" not in calls and \
        "remove-iam-policy-binding iyi-try " not in calls, (
            "a public guides service must lose its allUsers binding and only that", calls, public.stderr)

    removal_failed = run({"HTTP_STATUS": "403", "PUBLIC_SERVICES": "iyi-try", "FAIL_REMOVE": "true"})
    assert removal_failed.returncode != 0 and "Cannot remove allUsers invoker access from iyi-try." in removal_failed.stderr, (
        "a binding that cannot be removed must fail the closure", removal_failed.stderr)

    lagging = run({"HTTP_SEQUENCE": "200,403", "PUBLIC_SERVICES": "iyi-guides", "IYI_TRY_QUARANTINE_WAIT": "10"})
    assert lagging.returncode == 0, ("a closure that propagates after one retry must pass", lagging.stderr)

    disabled = run({"TF_VAR_try_accounts_ready": "false", "HTTP_STATUS": "200", "PUBLIC_SERVICES": "iyi-try,iyi-guides"})
    assert disabled.returncode == 0 and log.read_text() == "", "disabled readiness must make no cloud calls"
print("Try quarantine removes public invoker bindings before it proves anonymous refusal.")
