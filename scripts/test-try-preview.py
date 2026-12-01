#!/usr/bin/env python3
"""Exercise preview admission and proof-to-release ordering with local stubs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    scripts = tmp / "scripts"
    scripts.mkdir()
    (scripts / "try-preview-smoke.sh").symlink_to(root / "scripts/try-preview-smoke.sh")
    (scripts / "smoke.sh").write_text('''#!/bin/bash
printf 'smoke %s %s %s\\n' "$IYI_TRY_PROOF_URL" "$IYI_GUIDES_PROOF_URL" "$IYI_TRY_PROOF_MODE" >> "$CALLS"
exit "$SMOKE_EXIT"
''', encoding="utf-8")
    (scripts / "try-release.sh").write_text('''#!/bin/bash
printf 'release %s\\n' "$IYI_TRY_PROOF_PASSED" >> "$CALLS"
''', encoding="utf-8")
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "npx").write_text('''#!/bin/bash
printf 'npx %s\\n' "$*" >> "$CALLS"
if [[ "$*" == *hosting:channel:deploy* ]]; then
  if [[ "$*" == *hosting/try.firebase.json* ]]; then site=iyi-try; else site=iyi-guides; fi
  printf '{"status":"success","result":{"%s":{"site":"%s","url":"https://%s--proof-42-1-x.web.app"}}}\\n' "$site" "$site" "$site"
fi
''', encoding="utf-8")
    (bin_dir / "curl").write_text('''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
printf '%s' "$HTTP_STATUS"
''', encoding="utf-8")
    for command in bin_dir.iterdir():
        command.chmod(0o755)
    log = tmp / "calls"
    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "CALLS": str(log),
        "TF_VAR_try_accounts_ready": "true", "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "IYI_TRY_PROOF_TOKEN": "front-secret",
        "IYI_GUIDES_PROOF_TOKEN": "guides-secret", "HTTP_STATUS": "403",
        "TF_VAR_service_images": json.dumps({"iyi-try": "front", "iyi-try-runner": "runner", "iyi-guides": "guides"}),
    }
    entry = root / "scripts/try-proof-release.sh"
    failed = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "1"}, capture_output=True, text=True)
    calls = log.read_text()
    assert failed.returncode != 0 and "smoke https://iyi-try--" in calls and "release " not in calls, (calls, failed.stderr)
    assert "front-secret" not in calls and "guides-secret" not in calls, "proof tokens must not appear in CLI arguments"
    log.write_text("")
    passed = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "0"}, capture_output=True, text=True)
    calls = log.read_text()
    assert passed.returncode == 0 and "release true" in calls, (calls, passed.stderr)
    log.write_text("")
    public = subprocess.run(["bash", str(entry)], cwd=tmp, env=env | {"SMOKE_EXIT": "0", "HTTP_STATUS": "200"}, capture_output=True, text=True)
    calls = log.read_text()
    assert public.returncode != 0 and "smoke " not in calls and "release " not in calls, (calls, public.stderr)
print("Try previews reject anonymous access and failed smoke cannot reach public release.")
