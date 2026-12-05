#!/usr/bin/env python3
"""Exercise candidate proof ordering, anonymous checks, and evidence with fake HTTP."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    for name in ("scripts", "deploy", "bin"):
        (tmp / name).mkdir()
    (tmp / "scripts/try-proof-lib.sh").symlink_to(ROOT / "scripts/try-proof-lib.sh")
    images = json.loads((ROOT / "deploy/images.json").read_text())
    (tmp / "deploy/images.json").write_text(json.dumps(images))
    nonce = "a" * 24
    def endpoint(service, n):
        return {"candidate": True, "canonical": f"https://{service}-test.run.app",
                "tag_url": f"https://t{n * 24}---{service}-test.run.app",
                "revision": f"{service}-new", "live_revision": f"{service}-old"}
    stage = {"tx": "42-1", "mode": "zero-downtime", "fixtures_commit": images["try-runner"]["commit"],
             "front": endpoint("iyi-try", "a"), "guides": endpoint("iyi-guides", "b"),
             "runner": endpoint("iyi-try-runner", "c"),
             "proof": {"old_url": f"https://t{nonce}o---iyi-try-proof-test.run.app",
                       "new_url": f"https://t{nonce}n---iyi-try-proof-test.run.app",
                       "old_revision": "proof-old", "new_revision": "proof-new"},
             "preview": {"try": "https://iyi-try--cabc.web.app", "guides": "https://iyi-guides--cabc.web.app"}}
    stage_path = tmp / "iyi-try-stage.json"
    (tmp / "scripts/try-rollout.py").write_text('''import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as f: f.write("driver " + " ".join(args) + "\\n")
if args[0] == "evidence":
    lines = pathlib.Path(os.environ["RUNNER_TEMP"], "iyi-try-evidence.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["phase"] == args[1]
if os.environ.get("FAIL_DRIVER") == " ".join(args): sys.exit(1)
''')
    (tmp / "scripts/try-compat-proof.sh").write_text('''#!/bin/bash
set -euo pipefail
echo "compat $1" >>"$CALLS"
[[ "${FAIL_COMPAT:-}" != "$1" ]] || exit 1
source scripts/try-proof-lib.sh
record_proof_evidence "compat-$1"
''')
    (tmp / "scripts/smoke.sh").write_text('''#!/bin/bash
set -euo pipefail
echo smoke >>"$CALLS"
[[ "$IYI_TRY_DIRECT_URL" == "$EXPECTED_FRONT" ]]
[[ "$IYI_TRY_RUNNER_REFUSE_URLS" == "$EXPECTED_RUNNERS" ]]
[[ "$IYI_TRY_HOSTILE" == "$EXPECTED_HOSTILE" ]]
[[ "${FAIL_SMOKE:-0}" != 1 ]]
''')
    (tmp / "bin/curl").write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as f: f.write("curl " + json.dumps(args) + "\\n")
url = next(x for x in args if x.startswith("https://"))
stage = json.loads(pathlib.Path(os.environ["RUNNER_TEMP"], "iyi-try-stage.json").read_text())
if url.startswith(stage["preview"]["try"]): label = "try-preview"
elif url.startswith(stage["preview"]["guides"]): label = "guides-preview"
elif url.startswith(stage["runner"]["canonical"]): label = "runner-canonical"
elif url.startswith(stage["runner"].get("tag_url", "MISSING")): label = "runner-candidate"
elif url.startswith(stage["front"]["tag_url"]): label = "front"
else: label = "guides"
status = "403" if label.startswith("runner") else "200"
if os.environ.get("FAIL_TARGET") == label: status = "200" if status == "403" else "403"
headers = "HTTP/2 " + status + "\\r\\nAge: " + os.environ.get("CACHE_AGE", "0") + "\\r\\nX-Cache: " + os.environ.get("CACHE", "MISS") + "\\r\\n\\r\\n"
pathlib.Path(args[args.index("--dump-header")+1]).write_text(headers)
sys.stdout.write(status)
''')
    (tmp / "bin/curl").chmod(0o755)
    calls = tmp / "calls"
    evidence = tmp / "iyi-try-evidence.jsonl"
    env = os.environ | {"PATH": str(tmp / "bin") + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
                        "RUNNER_TEMP": str(tmp), "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "iyilang/infra",
                        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
                        "IYI_TRY_PROOF_TOKEN": "front-secret", "IYI_GUIDES_PROOF_TOKEN": "guides-secret",
                        "IYI_TRY_COMPAT_TOKEN": "compat-secret", "TF_VAR_try_accounts_ready": "true"}

    def run(current, **extra):
        stage_path.write_text(json.dumps(current))
        calls.write_text("")
        evidence.unlink(missing_ok=True)
        runner = current["runner"]
        targets = runner["canonical"] + (" " + runner["tag_url"] if runner["candidate"] else "")
        options = {"EXPECTED_FRONT": current["front"]["tag_url"] if current["front"]["candidate"] else current["front"]["canonical"],
                   "EXPECTED_RUNNERS": targets, "EXPECTED_HOSTILE": "compat" if runner["candidate"] else "preview"}
        result = subprocess.run(["bash", str(ROOT / "scripts/try-candidate-proof.sh")], cwd=tmp,
                                env=env | options | extra, capture_output=True, text=True)
        log = calls.read_text()
        records = [json.loads(line) for line in evidence.read_text().splitlines()] if evidence.exists() else []
        for secret in ("front-secret", "guides-secret", "compat-secret"):
            assert secret not in log + result.stdout + result.stderr
        assert nonce not in result.stdout + result.stderr
        return result, log, records

    result, log, records = run(stage)
    assert result.returncode == 0, (result.stdout, result.stderr, log)
    assert [r["phase"] for r in records] == ["anonymous", "compat-old", "compat-new", "candidate-surface"]
    assert log.index("driver evidence anonymous") < log.index("compat old") < log.index("compat new") < log.index("smoke")
    assert log.index("driver evidence candidate-surface") < log.index("driver observe-live") < log.index("driver mark proven")
    assert records[0]["observations"]["runner_canonical"] == records[0]["observations"]["runner_tag"] == 403
    assert records[-1]["bound"]["runner"] == "iyi-try-runner-old"
    for extra in ({"FAIL_TARGET": "front"}, {"FAIL_TARGET": "runner-candidate"},
                  {"CACHE_AGE": "5"}, {"CACHE": "HIT"}):
        result, log, records = run(stage, **extra)
        assert result.returncode != 0 and not records and "driver evidence anonymous" not in log, (extra, result.stderr)
        assert "driver preview-cleanup" in log
    for extra in ({"FAIL_COMPAT": "new"}, {"FAIL_SMOKE": "1"}):
        result, log, records = run(stage, **extra)
        assert result.returncode != 0 and "candidate-surface" not in [r["phase"] for r in records]
        assert "driver mark proven" not in log and "driver preview-cleanup" in log
    no_old = json.loads(json.dumps(stage))
    no_old["proof"]["old_url"] = None
    result, log, records = run(no_old)
    assert result.returncode == 0 and "compat old" not in log and "compat new" in log
    no_runner = json.loads(json.dumps(stage))
    no_runner["runner"]["candidate"] = False
    result, log, records = run(no_runner)
    assert result.returncode == 0 and "compat old" not in log and "compat new" not in log
    assert "runner_tag" not in records[0]["observations"]
    first_runner = json.loads(json.dumps(stage))
    first_runner["runner"]["tag_url"] = first_runner["runner"]["canonical"]
    first_runner["runner"]["live_revision"] = first_runner["runner"]["revision"]
    result, log, records = run(first_runner)
    assert result.returncode == 0 and records[0]["observations"]["runner_tag"] == 403, result.stderr
    first_runner["runner"]["live_revision"] = "wrong-revision"
    result, log, records = run(first_runner)
    assert result.returncode != 0 and not records, "a different staged runner must have a real candidate tag"
print("Candidate proof requires fresh public previews, private runner endpoints, and completed evidence.")
