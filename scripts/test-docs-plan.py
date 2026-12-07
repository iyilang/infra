#!/usr/bin/env python3
"""Run the readiness-true first Docs plan through the real plan policy."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_plan", ROOT / "scripts/check-plan.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

result = subprocess.run(
    ["terraform", "-chdir=terraform", "test", "-filter=tests/docs_ready.tftest.hcl", "-json", "-verbose", "-no-color"],
    cwd=ROOT, capture_output=True, text=True)
events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
# The verbose plan carries provider schemas; report only Terraform's diagnostics.
assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") in ("diagnostic", "test_run")] or result.stderr
plans = [event["test_plan"] for event in events if event.get("type") == "test_plan"]
assert len(plans) == 1, "expected exactly one Docs plan"
plan = plans[0]
# Terraform test's verbose plan omits variables; its fixture asserts readiness.
assert "variables" not in plan
plan["variables"] = {"docs_accounts_ready": {"value": True}}
creates = {change["address"] for change in plan["resource_changes"]
           if change.get("mode") == "managed" and change["change"]["actions"] == ["create"]}
docs_creates = {
    'google_cloud_run_v2_service.services["iyi-docs"]',
    'google_cloud_run_v2_service_iam_member.docs_proof_invoker["iyi-docs"]',
    'google_firebase_hosting_site.sites["iyi-docs"]',
    'google_firebase_hosting_custom_domain.sites["iyi-docs"]',
}
assert docs_creates <= creates, docs_creates - creates
public = json.loads((ROOT / "deploy/docs.json").read_text(encoding="utf-8"))["public"]
docs = next(c for c in plan["resource_changes"] if c["address"] == 'google_cloud_run_v2_service.services["iyi-docs"]')
assert docs["change"]["after"]["invoker_iam_disabled"] is public
assert gate.check(plan, docs_public=public) == [], gate.check(plan, docs_public=public)
if public:
    unready = copy.deepcopy(plan)
    unready["variables"]["docs_accounts_ready"]["value"] = False
    assert "public docs require bootstrapped accounts" in gate.check(unready, docs_public=True)

# Negative control: the pre-fix Hosting-derived base URL is unknown at first create.
before = copy.deepcopy(plan)
docs = next(c for c in before["resource_changes"] if c["address"] == 'google_cloud_run_v2_service.services["iyi-docs"]')
docs["change"]["after"]["template"][0]["containers"][0]["env"].append({"name": "PUBLIC_BASE_URL", "value_source": []})
docs["change"]["after_unknown"]["template"][0]["containers"][0]["env"].append({"value": True, "value_source": []})
assert gate.check(before, docs_public=public) == ["invalid or unknown docs service template"], gate.check(before, docs_public=public)
print("Readiness-true mocked first-create plan passes the plan policy; unknown Docs environment values are refused.")
print("Docs creates: " + ", ".join(sorted(docs_creates)))
print("Other mock creates: " + (", ".join(sorted(creates - docs_creates)) or "none"))


def test_try_release_mock_plan():
    result = subprocess.run(
        ["terraform", "-chdir=terraform", "test", "-filter=tests/try_release.tftest.hcl", "-json", "-verbose", "-no-color"],
        cwd=ROOT, capture_output=True, text=True)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert result.returncode == 0, [e.get("@message") for e in events if e.get("type") in ("diagnostic", "test_run")] or result.stderr
    plans = [event["test_plan"] for event in events
             if event.get("type") == "test_plan" and event.get("@testrun") == "release_resources"]
    assert len(plans) == 1, "expected exactly one initial Try release plan"
    assert "variables" not in plans[0]
    plans[0]["variables"] = {"docs_accounts_ready": {"value": True}}
    errors = gate.check(plans[0], docs_public=public)
    assert not errors, ("mock Try release plan rejected", errors)
    print("The initial Try release mock plan passes the plan gate.")


test_try_release_mock_plan()
