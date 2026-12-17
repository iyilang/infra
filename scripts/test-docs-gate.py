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
      docs_public_origin: ${{ steps.docs_public_origin.outcome }}
      docs_public_deploy: ${{ steps.docs_public_deploy.outcome }}
      docs_public_proof: ${{ steps.docs_public_proof.outcome }}
      docs_rollback: ${{ steps.docs_rollback.outcome }}
      docs_private_withdraw: ${{ steps.docs_private_withdraw.outcome }}
"""


def proof_contract(body):
    audience = step(body, "Read Docs proof audience")
    proof = step(body, "Prove private Docs")
    auth = re.search(r"(?ms)^      - uses: google-github-actions/auth@[^\n]+\n        id: docs_proof_auth\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    gate_step = step(body, "Read the Docs public gate")
    checked_apply = step(body, "Apply checked plan")
    origin = step(body, "Read public Docs origin")
    origin_check = step(body, "Verify Docs origin before Hosting")
    deploy = step(body, "Deploy public Docs Hosting")
    public_proof = step(body, "Prove public Docs")
    rollback = step(body, "Roll back unproved Docs")
    private_withdraw = step(body, "Restore private Docs Hosting")
    containment_auth = re.search(r"(?ms)^      - uses: google-github-actions/auth@[^\n]+\n        id: docs_containment_auth\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    public_auth = re.search(r"(?ms)^      - uses: google-github-actions/auth@[^\n]+\n        id: docs_public_auth\n(.*?)(?=^      - (?:name|uses):|\Z)", body)
    order = [body.find(f"      - name: {name}\n") for name in (
        "Read the Docs public gate", "Create and check plan", "Classify Docs changes in the saved plan", "Apply checked plan",
        "Prove private Try previews", "Read Docs proof audience", "Prove private Docs",
        "Deploy Hosting", "Smoke published Try and Guides routes", "Read public Docs origin",
        "Verify Docs origin before Hosting", "Deploy public Docs Hosting", "Prove public Docs", "Roll back unproved Docs",
        "Restore private Docs Hosting")]
    return (all(n >= 0 for n in order) and order == sorted(order) and
            "if: ${{ env.TF_VAR_docs_accounts_ready == 'true' && steps.docs_gate.outputs.public == 'false' }}" in audience and
            "if: ${{ steps.docs_audience.outputs.enabled == 'true' }}" in proof and
            auth is not None and "if: ${{ steps.docs_audience.outputs.enabled == 'true' }}" in auth.group(1) and
            "id_token_audience: ${{ steps.docs_audience.outputs.url }}" in auth.group(1) and
            "create_credentials_file: false" in auth.group(1) and
            "IYI_DOCS_PROOF_URL: ${{ steps.docs_audience.outputs.url }}" in proof and
            "IYI_DOCS_PROOF_TOKEN: ${{ steps.docs_proof_auth.outputs.id_token }}" in proof and
            "run: bash scripts/docs-proof.sh" in proof and
            "continue-on-error: true" not in gate_step and
            "id: checked_apply" in checked_apply and "echo 'started=true' >> \"$GITHUB_OUTPUT\"" in checked_apply and
            "continue-on-error: true" in audience and "continue-on-error: true" in auth.group(1) and
            "continue-on-error: true" in proof and "continue-on-error: true" in origin and
            "continue-on-error: true" in deploy and "continue-on-error: true" in public_proof and
            "continue-on-error: true" in rollback and
            "steps.docs_public_origin.outcome == 'success'" in origin_check and
            "run: python3 scripts/docs-origin-check.py" in origin_check and
            "steps.docs_public_origin_check.outcome == 'success'" in deploy and
            "steps.docs_public_origin.outcome == 'success'" in deploy and
            "steps.docs_public_deploy.outcome == 'success'" in public_proof and
            "IYI_DOCS_PROOF_MODE: public" in public_proof and
            "run: bash scripts/docs-proof.sh" in public_proof and
            "always() && steps.docs_gate.outputs.public == 'true' && steps.checked_apply.outputs.started == 'true' && (steps.docs_scope.outputs.terraform != 'unchanged' || steps.docs_public_deploy.outcome != 'skipped') && steps.docs_public_proof.outcome != 'success'" in rollback and
            containment_auth is not None and
            public_auth is not None and
            "steps.docs_public_deploy.outcome == 'success'" in public_auth.group(1) and
            "service_account: ${{ vars.IYI_DEPLOYER_SERVICE_ACCOUNT }}" in public_auth.group(1) and
            "continue-on-error: true" in public_auth.group(1) and
            "always() && steps.checked_apply.outputs.started == 'true'" in containment_auth.group(1) and
            "service_account: ${{ vars.IYI_DEPLOYER_SERVICE_ACCOUNT }}" in containment_auth.group(1) and
            "continue-on-error: true" in containment_auth.group(1) and
            "always() && steps.docs_gate.outputs.public == 'false' && steps.docs_gate.outputs.has_image == 'true'" in private_withdraw and
            "continue-on-error: true" in private_withdraw and
            "run: bash scripts/rollback-docs.sh" in private_withdraw and
            "run: bash scripts/rollback-docs.sh" in rollback and
            OUTPUTS in body.split("\n    steps:\n", 1)[0])


assert proof_contract(apply), "Docs release must follow Try Hosting and contain failed public proof"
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
    ("      - name: Read the Docs public gate\n        id: docs_gate\n",
     "      - name: Read the Docs public gate\n        id: docs_gate\n        continue-on-error: true\n"),
    ("docs_auth: ${{ steps.docs_proof_auth.outcome }}", "docs_auth: ${{ steps.docs_audience.outcome }}"),
    ("docs_proof: ${{ steps.docs_proof.outcome }}", "docs_proof: ${{ steps.docs_audience.outcome }}"),
    ("steps.docs_public_origin.outcome == 'success'", "steps.docs_public_origin.outcome != 'success'"),
    ("steps.docs_public_origin_check.outcome == 'success'", "steps.docs_public_origin_check.outcome != 'success'"),
    ("run: python3 scripts/docs-origin-check.py", "run: true"),
    ("steps.docs_public_deploy.outcome == 'success'", "steps.docs_public_deploy.outcome != 'success'"),
    ("always() && steps.docs_gate.outputs.public == 'true'", "success() && steps.docs_gate.outputs.public == 'true'"),
    ("steps.checked_apply.outputs.started == 'true'", "steps.checked_apply.outputs.started == 'false'"),
    ("run: bash scripts/rollback-docs.sh", "run: true"),
    ("service_account: ${{ vars.IYI_DEPLOYER_SERVICE_ACCOUNT }}\n      - name: Roll back unproved Docs",
     "service_account: wrong\n      - name: Roll back unproved Docs"),
    ("always() && steps.docs_gate.outputs.public == 'false' && steps.docs_gate.outputs.has_image == 'true'",
     "success() && steps.docs_gate.outputs.public == 'false' && steps.docs_gate.outputs.has_image == 'true'"),
    ("IYI_DOCS_PROOF_MODE: public", "IYI_DOCS_PROOF_MODE: private"),
):
    mutant = apply.replace(old, new, 1)
    assert mutant != apply and not proof_contract(mutant), old

rollout = json.loads((ROOT / "deploy/docs.json").read_text(encoding="utf-8"))
assert type(rollout["public"]) is bool
assert set(rollout) in ({"public"}, {"public", "pipeline", "on_demand"})
if "pipeline" in rollout:
    assert rollout["pipeline"] in ("off", "dark", "on") and type(rollout["on_demand"]) is bool

hosting = json.loads((ROOT / "hosting/docs.firebase.json").read_text(encoding="utf-8"))["hosting"]
assert hosting["site"] == "iyi-docs" and hosting["public"] == "empty"
assert hosting.get("redirects", []) == []
assert hosting["rewrites"] == [{"source": "**", "run": {"serviceId": "iyi-docs", "region": "us-central1"}}]
assert hosting.get("headers", []) == []
private_hosting = json.loads((ROOT / "hosting/docs-private.firebase.json").read_text(encoding="utf-8"))["hosting"]
assert any(rule["source"] == "**" and any(
    h["key"].lower() == "x-robots-tag" and "noindex" in h["value"].lower()
    for h in rule["headers"]) for rule in private_hosting["headers"])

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
        "IYI_FIREBASE_CLI": "npx",
        "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(tmp), "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "iyilang/infra", "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main", "IYI_PROJECT_ID": "iyi-lang",
        "TF_VAR_docs_accounts_ready": "true", "TF_VAR_docs_pipeline_ready": "true", "TF_VAR_service_images": '{"iyi-docs":"image"}',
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
            assert written == [f"public={str(value['public']).lower()}", "has_image=true", "pipeline=off", "on_demand=false"], written

    for value in (
        {"public": True, "pipeline": "invalid", "on_demand": False},
        {"public": False, "pipeline": "on", "on_demand": False},
        {"public": True, "pipeline": "dark", "on_demand": True},
        {"public": True, "pipeline": "dark", "on_demand": "false"},
        {"public": True, "pipeline": "off"},
        {"public": True, "on_demand": False},
        {"public": True, "pipeline": "off", "on_demand": False, "extra": 1},
    ):
        result, _, _ = run_gate(value)
        assert result.returncode != 0, value
    images = '{"iyi-docs":"image","iyi-docs-builder":"pipeline","iyi-docs-worker":"pipeline"}'
    for pipeline, on_demand in (("dark", False), ("on", False), ("on", True)):
        (tmp / "deploy/docs.json").write_text(json.dumps({"public": True, "pipeline": pipeline, "on_demand": on_demand}), encoding="utf-8")
        result, written, _ = run(["bash", "-e", "-o", "pipefail", "-c", gate], {"TF_VAR_service_images": images})
        assert result.returncode == 0, result.stderr
        assert written[-2:] == [f"pipeline={pipeline}", f"on_demand={str(on_demand).lower()}"]
        result, _, _ = run(["bash", "-e", "-o", "pipefail", "-c", gate], {"TF_VAR_docs_pipeline_ready": "false", "TF_VAR_service_images": images})
        assert result.returncode != 0
    result, written, _ = run_gate({"public": True}, ready="true")
    assert result.returncode == 0 and written[-2:] == ["pipeline=off", "on_demand=false"]

    bypass = gate.replace('if [[ "$public" == true && "$TF_VAR_docs_accounts_ready" != true ]]; then', 'if false; then', 1)
    assert bypass != gate
    result, _, _ = run_gate({"public": True}, ready="false", code=bypass)
    assert result.returncode == 0, "removing the readiness guard must admit unready accounts"
    print("mutation detected: removing the Docs readiness guard accepts an unready public service")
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

    public_config = tmp / "hosting/docs.firebase.json"
    original_hosting = json.loads(public_config.read_text(encoding="utf-8"))
    result, _, log = run(["bash", str(ROOT / "scripts/deploy-docs.sh")], {"IYI_DOCS_PUBLIC": "true"})
    assert result.returncode == 0 and any("deploy" in item for item in log), (result.stderr, log)
    for source in ("/", "**"):
        for directive in ("noindex, nofollow", "googlebot: noindex", "index, follow"):
            candidate = json.loads(json.dumps(original_hosting))
            candidate["hosting"]["headers"] = [{"source": source, "headers": [
                {"key": "X-Robots-Tag", "value": directive}]}]
            public_config.write_text(json.dumps(candidate), encoding="utf-8")
            result, _, log = run(["bash", str(ROOT / "scripts/deploy-docs.sh")], {"IYI_DOCS_PUBLIC": "true"})
            assert result.returncode != 0 and not log, (source, directive, result.stderr, log)
    source = (ROOT / "scripts/deploy-docs.sh").read_text(encoding="utf-8")
    mutant = source.replace('($hosting.headers // []) == [] and', 'true and', 1)
    assert mutant != source, "crawler deployment mutation did not apply"
    mutant_path = tmp / "mutant-deploy-docs.sh"
    mutant_path.write_text(mutant, encoding="utf-8")
    result, _, log = run(["bash", str(mutant_path)], {"IYI_DOCS_PUBLIC": "true"})
    assert result.returncode == 0 and any("deploy" in item for item in log), (result.stderr, log)
    print("mutation detected: Hosting robots override accepted")
    public_config.write_text(json.dumps(original_hosting), encoding="utf-8")

    deploy = ROOT / "scripts/deploy.sh"
    result, _, log = run(["bash", str(deploy)])
    assert result.returncode == 0 and not any("deploy" in item for item in log), (result.stderr, log)
    for ready_state in ("false", "true"):
        result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "true", "TF_VAR_docs_accounts_ready": ready_state})
        assert result.returncode == 0 and not any("deploy" in item for item in log), (ready_state, result.stderr, log)
    result, _, log = run(["bash", str(deploy)], {"IYI_DOCS_PUBLIC": "invalid"})
    assert result.returncode == 0 and not any("deploy" in item for item in log), (result.stderr, log)
    result, _, log = run(["bash", str(ROOT / "scripts/smoke.sh")])
    assert result.returncode == 0 and not log, (result.stderr, log)
    result, _, log = run(["bash", str(ROOT / "scripts/set-hosting-retention.sh")])
    assert result.returncode == 0 and not any("/sites/iyi-docs/" in arg for item in log for arg in item), log

    source = deploy.read_text(encoding="utf-8")
    anchor = 'for entry in "iyi-probe-public iyi-probe probe/firebase.json" \\\n'
    injected = 'for entry in "iyi-docs iyi-docs hosting/docs.firebase.json" \\\n             "iyi-probe-public iyi-probe probe/firebase.json" \\\n'
    mutant = source.replace(anchor, injected, 1)
    assert mutant != source, "Hosting negative control did not alter the deployment loop"
    mutant_path = tmp / "mutant-deploy.sh"
    mutant_path.write_text(mutant, encoding="utf-8")
    result, _, log = run(["bash", str(mutant_path)])
    assert result.returncode != 0 and not any("deploy" in item for item in log), (result.stderr, log)
    assert "preserve its noindex headers" in result.stderr, result.stderr

print("Docs gate, audience discovery and private Hosting behavior reject unsafe mutations.")
