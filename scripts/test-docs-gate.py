#!/usr/bin/env python3
"""Exercise Docs admission, audience discovery, and private Hosting behavior."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
workflow = (ROOT / ".github/workflows/terraform.yml").read_text(encoding="utf-8")


def job(name):
    match = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [a-zA-Z0-9_-]+:\n|\Z)", workflow)
    assert match, name
    return match.group(1)


def step(body, name):
    matches = re.findall(rf"(?ms)^      - name: {re.escape(name)}\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    assert len(matches) == 1, name
    return matches[0]


def script(body):
    lines = body.splitlines()
    start = lines.index("        run: |") + 1
    return "\n".join(line[10:] if line.startswith("          ") else line for line in lines[start:]) + "\n"


plan, apply = job("plan"), job("apply")
ready = "TF_VAR_docs_accounts_ready: ${{ vars.IYI_DOCS_ACCOUNTS_READY || 'false' }}"
assert plan.count(ready) == 1 and apply.count(ready) == 1

OUTPUTS = """    outputs:
      docs_ready: ${{ env.TF_VAR_docs_accounts_ready }}
      docs_audience: ${{ steps.docs_audience.outcome }}
      docs_enabled: ${{ steps.docs_audience.outputs.enabled }}
      docs_auth: ${{ steps.docs_proof_auth.outcome }}
      docs_proof: ${{ steps.docs_proof.outcome }}
      docs_public: ${{ steps.docs_gate.outputs.public }}
      docs_public_proof: ${{ steps.docs_public_proof.outcome }}
"""


def proof_contract(body):
    audience = step(body, "Read Docs proof audience")
    proof = step(body, "Prove private Docs")
    public_proof = step(body, "Prove public Docs")
    auth = re.search(r"(?ms)^      - uses: google-github-actions/auth@[^\n]+\n        id: docs_proof_auth\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    deploy = step(body, "Deploy Hosting")
    order = [body.find(f"      - name: {name}\n") for name in (
        "Read the Docs public gate", "Create and check plan", "Apply checked plan",
        "Prove private Try previews", "Read Docs proof audience", "Prove private Docs",
        "Deploy Hosting", "Prove public Docs")]
    return (all(n >= 0 for n in order) and order == sorted(order) and
            "if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}" in audience and
            "if: ${{ steps.docs_audience.outputs.enabled == 'true' }}" in proof and
            auth is not None and "if: ${{ steps.docs_audience.outputs.enabled == 'true' }}" in auth.group(1) and
            "id_token_audience: ${{ steps.docs_audience.outputs.url }}" in auth.group(1) and
            "create_credentials_file: false" in auth.group(1) and
            "IYI_DOCS_PROOF_URL: ${{ steps.docs_audience.outputs.url }}" in proof and
            "IYI_DOCS_PROOF_TOKEN: ${{ steps.docs_proof_auth.outputs.id_token }}" in proof and
            "run: bash scripts/docs-proof.sh" in proof and
            "IYI_DOCS_PUBLIC: ${{ steps.docs_gate.outputs.public }}" in deploy and
            "if: ${{ steps.docs_gate.outputs.public == 'true' }}" in public_proof and
            "IYI_DOCS_PROOF_MODE: public" in public_proof and
            "run: bash scripts/docs-proof.sh" in public_proof and
            len(re.findall(r"(?ms)^      - (?:name: [^\n]*Docs[^\n]*|uses: [^\n]*\n        id: docs_[^\n]*)(?:(?!^      - ).)*?^        continue-on-error: true$", body)) == 4 and
            "continue-on-error: true" in audience and "continue-on-error: true" in auth.group(1) and
            "id: docs_proof\n" in proof and "continue-on-error: true" in proof and
            "id: docs_public_proof\n" in public_proof and "continue-on-error: true" in public_proof and
            OUTPUTS in body.split("\n    steps:\n", 1)[0])


assert proof_contract(apply), "Docs proof must follow private Try proof and use the service audience"
for old, new in (
    ("if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}", "if: ${{ true }}"),
    ("id_token_audience: ${{ steps.docs_audience.outputs.url }}", "id_token_audience: https://wrong.run.app"),
    ("IYI_DOCS_PROOF_TOKEN: ${{ steps.docs_proof_auth.outputs.id_token }}", "IYI_DOCS_PROOF_TOKEN: wrong"),
    ("        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}\n        continue-on-error: true\n",
     "        id: docs_audience\n        if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}\n"),
    ("        id: docs_proof_auth\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_proof_auth\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n"),
    ("        id: docs_proof\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_proof\n        if: ${{ steps.docs_audience.outputs.enabled == 'true' }}\n"),
    ("        id: docs_public_proof\n        if: ${{ steps.docs_gate.outputs.public == 'true' }}\n        continue-on-error: true\n",
     "        id: docs_public_proof\n        if: ${{ steps.docs_gate.outputs.public == 'true' }}\n"),
    ("IYI_DOCS_PROOF_MODE: public", "IYI_DOCS_PROOF_MODE: private"),
    ("      - name: Read the Docs public gate\n        id: docs_gate\n",
     "      - name: Read the Docs public gate\n        id: docs_gate\n        continue-on-error: true\n"),
    ("docs_auth: ${{ steps.docs_proof_auth.outcome }}", "docs_auth: ${{ steps.docs_audience.outcome }}"),
    ("docs_proof: ${{ steps.docs_proof.outcome }}", "docs_proof: ${{ steps.docs_audience.outcome }}"),
):
    mutant = apply.replace(old, new, 1)
    assert mutant != apply and not proof_contract(mutant), old

rollout = json.loads((ROOT / "deploy/docs.json").read_text(encoding="utf-8"))
assert set(rollout) == {"public"} and type(rollout["public"]) is bool

hosting = json.loads((ROOT / "hosting/docs.firebase.json").read_text(encoding="utf-8"))["hosting"]
assert hosting["site"] == "iyi-docs" and hosting["public"] == "empty"
assert hosting.get("redirects", []) == []
assert hosting["rewrites"] == [{"source": "**", "run": {"serviceId": "iyi-docs", "region": "us-central1"}}]
for source in ("/", "**"):
    assert any(rule["source"] == source and any(
        h["key"].lower() == "x-robots-tag" and "noindex" in h["value"].lower()
        for h in rule["headers"]) for rule in hosting["headers"]), source

gate = script(step(apply, "Read the Docs public gate"))
audience = script(step(apply, "Read Docs proof audience"))

with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / "bin").mkdir()
    (tmp / "deploy").mkdir()
    (tmp / "hosting").mkdir()
    shutil.copy2(ROOT / "hosting/docs.firebase.json", tmp / "hosting/docs.firebase.json")
    calls, output = tmp / "calls", tmp / "output"
    fake = tmp / "bin/fake"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with Path(os.environ["CALLS"]).open("a", encoding="utf-8") as out:
    out.write(json.dumps([name, *args]) + "\\n")
if name == "gcloud":
    if args == ["auth", "print-access-token"]: print("fake-token"); sys.exit(0)
    if os.environ.get("GCLOUD_FAIL") == "true": sys.exit(1)
    print(os.environ.get("GCLOUD_URL", "https://iyi-docs-example-uc.a.run.app")); sys.exit(0)
if name == "npx":
    if "hosting:sites:list" in args:
        print(json.dumps({"status": "success", "result": {"sites": [{"name": "projects/iyi-lang/sites/iyi-docs"}]}}))
    sys.exit(0)
if name == "curl":
    if "--config" in args: sys.stdin.read()
    sys.exit(0)
sys.exit(2)
''', encoding="utf-8")
    fake.chmod(0o755)
    for name in ("gcloud", "npx", "curl"):
        (tmp / "bin" / name).symlink_to(fake)
    env = os.environ | {
        "PATH": str(tmp / "bin") + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
        "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp), "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "TF_VAR_docs_accounts_ready": "true", "TF_VAR_service_images": '{"iyi-docs":"image"}',
        "IYI_DOCS_PUBLIC": "false", "TF_VAR_try_accounts_ready": "false", "IYI_TRY_PUBLIC": "false",
        "GCLOUD_FAIL": "false", "GCLOUD_URL": "https://iyi-docs-example-uc.a.run.app",
        "IYI_TRY_PROOF_MODE": "false",
    }

    def run(command, overrides=None):
        calls.write_text("", encoding="utf-8")
        output.write_text("", encoding="utf-8")
        result = subprocess.run(command, cwd=tmp, env=env | (overrides or {}), capture_output=True, text=True)
        log = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        return result, output.read_text(encoding="utf-8").splitlines(), log

    def run_gate(value, *, ready="true", code=gate):
        (tmp / "deploy/docs.json").write_text(json.dumps(value), encoding="utf-8")
        return run(["bash", "-e", "-o", "pipefail", "-c", code], {"TF_VAR_docs_accounts_ready": ready})

    for value, ready_state, expected in (({"public": False}, "true", True),
                                         ({"public": False}, "false", True),
                                         ({"public": True}, "false", False),
                                         ({"public": True}, "true", True),
                                         ({"public": "false"}, "true", False),
                                         ({"public": False, "extra": 1}, "true", False),
                                         ({}, "true", False)):
        result, written, log = run_gate(value, ready=ready_state)
        assert (result.returncode == 0) == expected and not log, (value, result.stderr, log)
        if expected:
            assert written == [f"public={str(value['public']).lower()}"], written

    bypass = gate.replace('if [[ "$public" == true && "$TF_VAR_docs_accounts_ready" != true ]]; then',
                          'if false; then', 1)
    assert bypass != gate
    result, _, _ = run_gate({"public": True}, ready="false", code=bypass)
    assert result.returncode == 0, "public gate bypass did not admit unready accounts"
    print("mutation detected: removing the Docs public guard accepts unready accounts")
    for images in ("{}", '{"iyi-docs":""}', "invalid"):
        result, written, log = run(["bash", "-e", "-o", "pipefail", "-c", gate], {"TF_VAR_service_images": images})
        assert result.returncode != 0 and not written and not log, (images, result.stderr, log)

    result, written, log = run(["bash", "-e", "-o", "pipefail", "-c", audience])
    assert result.returncode == 0 and written == ["url=https://iyi-docs-example-uc.a.run.app", "enabled=true"], (result.stderr, written)
    assert len(log) == 1 and log[0][0:5] == ["gcloud", "run", "services", "describe", "iyi-docs"], log
    result, written, log = run(["bash", "-e", "-o", "pipefail", "-c", audience], {"TF_VAR_service_images": "{}"})
    assert result.returncode == 0 and written == ["enabled=false"] and not log
    for overrides in ({"TF_VAR_service_images": "invalid"}, {"TF_VAR_service_images": '{"iyi-docs":""}'},
                      {"TF_VAR_service_images": '{"iyi-docs":null}'}, {"GCLOUD_FAIL": "true"},
                      {"GCLOUD_URL": "https://wrong.example"}):
        result, written, _ = run(["bash", "-e", "-o", "pipefail", "-c", audience], overrides)
        assert result.returncode != 0 and "enabled=true" not in written, (overrides, result.stderr, written)

    deploy = ROOT / "scripts/deploy.sh"
    result, _, log = run(["bash", str(deploy)])
    assert result.returncode == 0 and not any("deploy" in item for item in log), (result.stderr, log)
    result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "true", "TF_VAR_docs_accounts_ready": "false"})
    assert result.returncode != 0 and not log, (result.stderr, log)
    result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "true"})
    assert result.returncode == 0 and any(
        item[0:2] == ["npx", "--yes"] and "deploy" in item and
        "hosting/docs.firebase.json" in item for item in log), (result.stderr, log)
    for images in ("{}", '{"iyi-docs":""}', "invalid"):
        result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "true", "TF_VAR_service_images": images})
        assert result.returncode != 0 and not log, (images, result.stderr, log)
    config = tmp / "hosting/docs.firebase.json"
    original_config = config.read_text(encoding="utf-8")
    wrong_config = json.loads(original_config)
    wrong_config["hosting"]["rewrites"][0]["run"]["serviceId"] = "iyi-other"
    config.write_text(json.dumps(wrong_config), encoding="utf-8")
    result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "true"})
    assert result.returncode != 0 and not any("deploy" in item for item in log), (result.stderr, log)
    config.write_text(original_config, encoding="utf-8")
    result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "invalid"})
    assert result.returncode != 0 and not log
    result, _, log = run(["bash", str(ROOT / "scripts/smoke.sh")])
    assert result.returncode == 0 and not log, (result.stderr, log)
    result, _, log = run(["bash", str(ROOT / "scripts/set-hosting-retention.sh")])
    assert result.returncode == 0 and not any("/sites/iyi-docs/" in arg for item in log for arg in item), log
    result, _, log = run(["bash", str(ROOT / "scripts/set-hosting-retention.sh")], {"IYI_DOCS_PUBLIC": "true"})
    assert result.returncode == 0 and any("/sites/iyi-docs/" in arg for item in log for arg in item), log

    source = deploy.read_text(encoding="utf-8")
    anchor = 'for entry in "iyi-probe-public iyi-probe probe/firebase.json" \\\n'
    injected = 'for entry in "iyi-docs iyi-docs hosting/docs.firebase.json" \\\n             "iyi-probe-public iyi-probe probe/firebase.json" \\\n'
    mutant = source.replace(anchor, injected, 1)
    assert mutant != source, "Hosting negative control did not alter the deployment loop"
    mutant_path = tmp / "mutant-deploy.sh"
    mutant_path.write_text(mutant, encoding="utf-8")
    result, _, log = run(["bash", str(mutant_path)])
    assert result.returncode == 0 and any("hosting/docs.firebase.json" in item and "deploy" in item for item in log), (result.stderr, log)

print("Docs gate, audience discovery and private Hosting behavior reject unsafe mutations.")
