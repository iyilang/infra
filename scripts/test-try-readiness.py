#!/usr/bin/env python3
"""Exercise the Try/Guides readiness switch without contacting cloud services."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
IMAGES = json.dumps({"iyi-try": "front", "iyi-try-runner": "runner", "iyi-guides": "guides"})

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    calls = tmp / "calls"
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    commands = {
        "npx": '''#!/bin/bash
printf 'npx %s\\n' "$*" >> "$CALLS"
if [[ "$*" == *hosting:sites:list* ]]; then
  printf '%s\\n' '{"status":"success","result":{"sites":[{"name":"projects/iyi-lang/sites/iyi-try"},{"name":"projects/iyi-lang/sites/iyi-guides"}]}}'
fi
''',
        "gcloud": '''#!/bin/bash
printf 'gcloud %s\\n' "$*" >> "$CALLS"
if [[ "$*" == 'auth print-access-token' ]]; then echo fake-token; fi
''',
        "curl": '''#!/bin/bash
printf 'curl %s\\n' "$*" >> "$CALLS"
if [[ " $* " == *' --config - '* ]]; then cat >/dev/null; fi
[[ "${MOCK_FAIL_CURL:-false}" != true ]]
''',
    }
    for name, source in commands.items():
        path = bin_dir / name
        path.write_text(source, encoding="utf-8")
        path.chmod(0o755)

    env = os.environ | {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "IYI_FIREBASE_CLI": "npx",
        "CALLS": str(calls),
        "RUNNER_TEMP": str(tmp),
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "IYI_PROJECT_ID": "iyi-lang",
        "TF_VAR_service_images": IMAGES,
    }

    env.pop("TF_VAR_public_base_urls", None)

    def run(script, ready, *, fail_curl=False, public="false", proof=False, bases=None):
        calls.write_text("", encoding="utf-8")
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / script)], cwd=ROOT,
            env=env | {"TF_VAR_try_accounts_ready": ready, "IYI_TRY_PUBLIC": public,
                       "IYI_TRY_PROOF_MODE": str(proof).lower(),
                       "IYI_TRY_PROOF_URL": "https://iyi-try--preview.web.app",
                       "IYI_GUIDES_PROOF_URL": "https://iyi-guides--preview.web.app",
                       "MOCK_FAIL_CURL": str(fail_curl).lower()} |
                ({"TF_VAR_public_base_urls": json.dumps(bases)} if bases is not None else {}),
            capture_output=True, text=True,
        )
        return result, calls.read_text(encoding="utf-8")

    result, log = run("deploy.sh", "false")
    assert result.returncode == 0, result.stderr
    assert "gcloud run services describe iyi-try" not in log and " deploy --only hosting " not in log, (
        "disabled Try/Guides deployment must skip Cloud Run and Hosting", log)
    result, log = run("smoke.sh", "false", fail_curl=True)
    assert result.returncode == 0 and "curl " not in log, ("disabled Try/Guides must skip smoke", log)
    result, log = run("set-hosting-retention.sh", "false")
    assert result.returncode == 0 and "/sites/iyi-try/" not in log and "/sites/iyi-guides/" not in log, (
        "disabled Try/Guides must skip retention", log)
    result, log = run("deploy.sh", "true")
    assert result.returncode == 0, result.stderr
    assert "gcloud run services describe iyi-try" not in log and " deploy --only hosting " not in log, (
        "ready accounts must not publish Try/Guides before the public gate", log)

    result, log = run("deploy.sh", "true", public="true")
    assert result.returncode == 0, result.stderr
    assert "gcloud run services describe iyi-try " in log and "gcloud run services describe iyi-guides " in log, (
        "the public gate must check both Cloud Run services before publishing", log)
    assert "--config hosting/guides.firebase.json" in log and "--config hosting/try-public.firebase.json" in log, (
        "the public gate must publish the live Guides and Try configurations", log)
    assert "--config hosting/try.firebase.json" not in log, (
        "the preview configuration for Try must never become the live configuration", log)
    permanent = {"iyi-guides": "https://guides.iyi.dev", "iyi-try": "https://try.iyi.dev"}
    result, log = run("deploy.sh", "true", public="true", bases=permanent)
    assert result.returncode == 0 and "--config hosting/try-public.firebase.json" in log, (
        "permanent origins must use the same Try playground configuration", result.stderr, log)
    assert "--config hosting/try-public-permanent.firebase.json" not in log
    result, log = run("deploy.sh", "true", public="true", bases={"iyi-guides": "https://guides.iyi.dev"})
    assert result.returncode != 0 and "gcloud run services describe iyi-try " not in log and \
        "--config hosting/try-public" not in log, ("invalid origins must refuse Try publishing", log)

    config = json.loads((ROOT / "hosting/try-public.firebase.json").read_text(encoding="utf-8"))
    fixture = tmp / "hosting-mutation"
    (fixture / "scripts").mkdir(parents=True)
    (fixture / "hosting").mkdir()
    shutil.copy2(ROOT / "scripts/public-bases.sh", fixture / "scripts/public-bases.sh")
    (fixture / "hosting/guides.firebase.json").write_bytes((ROOT / "hosting/guides.firebase.json").read_bytes())
    for name in ("root-redirect", "wildcard-redirect", "wrong-service", "wrong-source", "root-noindex", "all-noindex"):
        if os.environ.get("IYI_TEST_HOSTING_CASE") not in (None, name):
            continue
        bad_config = json.loads(json.dumps(config))
        hosting = bad_config["hosting"]
        if name.endswith("-redirect"):
            hosting["redirects"] = [{"source": "/" if name == "root-redirect" else "**",
                                     "destination": "https://guides.iyi.dev/", "type": 302}]
        elif name == "wrong-service":
            hosting["rewrites"][0]["run"]["serviceId"] = "iyi-guides"
        elif name == "wrong-source":
            hosting["rewrites"][0]["source"] = "/health"
        else:
            source = "/" if name == "root-noindex" else "**"
            hosting["headers"] = [header for header in hosting["headers"] if header["source"] != source]
        (fixture / "hosting/try-public.firebase.json").write_text(json.dumps(bad_config), encoding="utf-8")
        for bases in ({}, permanent):
            calls.write_text("", encoding="utf-8")
            result = subprocess.run(["bash", str(ROOT / "scripts/deploy.sh")], cwd=fixture,
                                    env=env | {"TF_VAR_try_accounts_ready": "true", "IYI_TRY_PUBLIC": "true",
                                               "TF_VAR_public_base_urls": json.dumps(bases)},
                                    capture_output=True, text=True)
            assert result.returncode != 0 and " deploy --only hosting " not in calls.read_text(encoding="utf-8"), (
                "invalid Try routing or noindex must prevent either Hosting deployment", name, bases, result.stderr)
    result, log = run("deploy.sh", "true", public="maybe")
    assert result.returncode != 0 and " deploy --only hosting " not in log, (
        "a gate that is neither true nor false must refuse to publish", log)
    result, log = run("smoke.sh", "true", fail_curl=True)
    assert result.returncode == 0 and "curl " not in log, "non-proof smoke must not call private Try or Guides"
    result, log = run("smoke.sh", "true", fail_curl=True, proof=True)
    assert result.returncode != 0 and "curl " in log, "private proof mode must exercise Try"
    result, log = run("set-hosting-retention.sh", "true")
    assert result.returncode == 0 and "/sites/iyi-try/" in log and "/sites/iyi-guides/" in log, (
        "enabled Try/Guides must set retention", log)

print("Try/Guides deployment, smoke, and retention follow the readiness switch and the public gate.")
