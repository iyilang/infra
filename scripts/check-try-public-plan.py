#!/usr/bin/env python3
"""Reject any phase-two plan that changes more than the proven services' admission."""
import json
import sys
from pathlib import Path

TARGETS = {
    'google_cloud_run_v2_service.services["iyi-try"]': "iyi-try",
    'google_cloud_run_v2_service.services["iyi-guides"]': "iyi-guides",
}


def has_unknown(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return any(has_unknown(item) for item in value.values())
    if isinstance(value, list):
        return any(has_unknown(item) for item in value)
    return value is not None


def check(plan):
    if not isinstance(plan, dict) or plan.get("errored") is True or plan.get("complete") is False:
        return ["invalid, errored, or incomplete plan"]
    if plan.get("deferred_changes"):
        return ["deferred changes are forbidden"]
    drift = plan.get("resource_drift", [])
    if not isinstance(drift, list) or any(item.get("mode") != "data" for item in drift if isinstance(item, dict)) or any(not isinstance(item, dict) for item in drift):
        return ["resource drift is forbidden after proof"]
    outputs = plan.get("output_changes", {})
    if not isinstance(outputs, dict) or any(not isinstance(change, dict) or change.get("actions") != ["no-op"] for change in outputs.values()):
        return ["output changes are forbidden"]
    changes = plan.get("resource_changes")
    if not isinstance(changes, list):
        return ["resource changes are missing"]
    errors = []
    seen = set()
    for resource in changes:
        if not isinstance(resource, dict) or resource.get("mode") not in {"managed", "data"}:
            errors.append("invalid resource change")
            continue
        change = resource.get("change")
        if not isinstance(change, dict):
            errors.append("invalid resource change")
            continue
        actions = change.get("actions")
        if resource["mode"] == "data":
            if actions not in (["read"], ["no-op"]):
                errors.append("unexpected data resource action")
            continue
        address = resource.get("address")
        if not isinstance(address, str) or address in seen:
            errors.append("missing or duplicate resource address")
            continue
        seen.add(address)
        if change.get("importing") is not None:
            errors.append("resource imports are forbidden")
        if address not in TARGETS:
            if actions != ["no-op"]:
                errors.append("non-admission resource change is forbidden")
            continue
        if resource.get("type") != "google_cloud_run_v2_service" or actions != ["update"]:
            errors.append("each proven service must be updated, not created or replaced")
            continue
        before = change.get("before")
        after = change.get("after")
        if not isinstance(before, dict) or not isinstance(after, dict):
            errors.append("service before and after values are required")
            continue
        if (before.get("name") != TARGETS[address] or before.get("project") != "iyi-lang" or
                before.get("location") != "us-central1" or before.get("invoker_iam_disabled") is not False or
                after.get("invoker_iam_disabled") is not True):
            errors.append("service admission must transition from private to public")
        if (before.keys() != after.keys() or
                any(before[key] != after[key] for key in before if key != "invoker_iam_disabled")):
            errors.append("proven service changed beyond invoker admission")
        if has_unknown(change.get("after_unknown", {})) or change.get("replace_paths"):
            errors.append("unknown or replacement service values are forbidden")
    if not set(TARGETS).issubset(seen):
        errors.append("both proven services must be present")
    return errors


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: check-try-public-plan.py PLAN_JSON")
    try:
        plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        errors = check(plan)
    except (OSError, ValueError, TypeError):
        raise SystemExit("Try public plan rejected: invalid or unavailable plan data.")
    if errors:
        print("Try public plan rejected: " + "; ".join(sorted(set(errors))), file=sys.stderr)
        raise SystemExit(1)
    print("Try public plan accepted: only two existing services widen invoker access.")


if __name__ == "__main__":
    main()
