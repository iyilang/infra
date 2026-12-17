#!/usr/bin/env python3
"""Classify whether the saved Terraform plan can change public Docs serving."""
import json
import os
import sys

ACTIONS = {"no-op", "create", "read", "update", "delete", "forget"}
PIPELINE = {
    "google_cloud_run_v2_service.docs_builder[0]",
    "google_cloud_run_v2_service.docs_builder_staged[0]",
    "google_cloud_run_v2_service.docs_builder_c[0]",
    "google_cloud_run_v2_service.docs_worker_b[0]",
    "google_cloud_run_v2_service.docs_worker[0]",
    "google_cloud_scheduler_job.docs_tick[0]",
}
PIPELINE_INVOKER = "google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["
TRY_RUNNER = 'google_cloud_run_v2_service.try_runner["iyi-try-runner"]'


def scope(plan, pipeline):
    if pipeline not in ("off", "dark", "on"):
        raise ValueError("invalid Docs pipeline mode")
    changes = plan.get("resource_changes") if isinstance(plan, dict) else None
    if not isinstance(changes, list):
        raise ValueError("missing resource changes")
    changed = 0
    for row in changes:
        if not isinstance(row, dict) or row.get("mode") not in ("managed", "data"):
            raise ValueError("invalid resource change")
        address, change = row.get("address"), row.get("change")
        actions = change.get("actions") if isinstance(change, dict) else None
        if (not isinstance(address, str) or not isinstance(actions, list) or not actions or
                any(action not in ACTIONS for action in actions)):
            raise ValueError("invalid resource change")
        if row["mode"] == "data" or actions == ["no-op"]:
            continue
        if actions == ["forget"]:
            # Only a previously gated pipeline incident cleanup is unrelated.
            if pipeline != "on" and address in ("google_cloud_run_v2_service.docs_builder[0]",
                                                 "google_cloud_run_v2_service.docs_builder_staged[0]",
                                                 "google_cloud_run_v2_service.docs_worker[0]"):
                continue
            changed += 1
            continue
        if "delete" in actions and not (address == TRY_RUNNER and actions == ["delete", "create"]):
            changed += 1
        elif pipeline != "on" and (address in PIPELINE or address.startswith(PIPELINE_INVOKER)):
            continue
        elif "docs" in address.lower():
            changed += 1
    # An active mounted store depends on worker and shared services as well.
    return "changed" if changed or pipeline == "on" else "unchanged"


if __name__ == "__main__":
    try:
        with open(sys.argv[1], encoding="utf-8") as source:
            result = scope(json.load(source), os.environ.get("IYI_DOCS_PIPELINE", ""))
    except (IndexError, OSError, TypeError, ValueError) as error:
        print("Cannot classify Docs changes in the saved plan: " + str(error), file=sys.stderr)
        sys.exit(1)
    print(f"Docs changes in the saved plan: {result}.", file=sys.stderr)
    print("terraform=" + result)
