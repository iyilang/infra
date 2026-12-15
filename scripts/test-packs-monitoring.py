#!/usr/bin/env python3
"""Exercise monitoring admission against a provider-shaped Terraform plan."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
from test_support_monitoring import attach_configuration

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("gate", root / "scripts/check-plan.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
result = subprocess.run(["terraform", "-chdir=terraform", "test", "-filter=tests/packs_alerts.tftest.hcl", "-json", "-verbose", "-no-color"], cwd=root, capture_output=True, text=True, check=True)
events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
plans = [e["test_plan"] for e in events if e.get("type") == "test_plan" and e.get("@testrun") == "packs_alerts"]
assert len(plans) == 1
base = plans[0]
attach_configuration(base)
flags = {"database_provision": True, "database_ready": True, "catalog_paused": False}
def check(plan):
    return gate.check(plan, database_provision=True, docs_public=False, packs_flags=flags,
                      packs_image="example.test/packs-catalog:approved")
def row(plan, kind):
    return next(item for item in plan["resource_changes"] if item.get("address") == kind)
def mutate(address, path, value, *, side="after"):
    candidate = copy.deepcopy(base)
    current = row(candidate, address)["change"][side]
    for part in path[:-1]: current = current[part]
    current[path[-1]] = value
    assert check(candidate), (address, path, value)

channel = "google_monitoring_notification_channel.packs"
uptime = "google_monitoring_uptime_check_config.packs"
alert = "google_monitoring_alert_policy.packs"
assert not check(base), check(base)
for field, value in (("project", "wrong"), ("type", "slack"), ("display_name", "wrong"), ("enabled", False),
                     ("labels", {"email_address": "other@example.test"})):
    mutate(channel, (field,), value)
for field, value in (("project", "wrong"), ("display_name", "wrong"), ("period", "300s"), ("timeout", "60s"),
                     ("monitored_resource", [{"type": "uptime_url", "labels": {"host": "other", "project_id": "iyi-lang"}}])):
    mutate(uptime, (field,), value)
for field, value in (("path", "/"), ("port", 80), ("request_method", "POST"), ("use_ssl", False),
                     ("validate_ssl", False), ("accepted_response_status_codes", [{"status_value": 204}]),
                     ("body", "ZXZpbA=="), ("auth_info", [{"username": "x"}])):
    mutate(uptime, ("http_check", 0, field), value)
for field, value in (("project", "wrong"), ("display_name", "wrong"), ("enabled", False), ("combiner", "AND"),
                     ("notification_channels", ["projects/iyi-lang/notificationChannels/other"])):
    mutate(alert, (field,), value)
for i in range(2):
    prefix = ("conditions", i, "condition_threshold", 0)
    for field, value in (("comparison", "COMPARISON_LT"), ("duration", "60s"), ("threshold_value", 1),
                         ("denominator_filter", "metric.type=other")):
        mutate(alert, prefix + (field,), value)
    for field, value in (("alignment_period", "60s"), ("per_series_aligner", "ALIGN_MEAN"),
                         ("cross_series_reducer", "REDUCE_MEAN")):
        mutate(alert, prefix + ("aggregations", 0, field), value)
    mutate(alert, ("conditions", i, "display_name"), "wrong")
mutate(alert, ("conditions", 1, "condition_threshold", 0, "filter"), "metric.type=other")
for path in (("conditions", 0, "condition_threshold", 0, "filter"), ("notification_channels",)):
    candidate = copy.deepcopy(base)
    expression = candidate["configuration"]["root_module"]["resources"][0]["expressions"]
    for key in path: expression = expression[key]
    expression["references"].append("google_monitoring_notification_channel.other.name")
    assert check(candidate), path
candidate = copy.deepcopy(base)
candidate.pop("configuration")
assert check(candidate), "unknown references require configuration evidence"
candidate = copy.deepcopy(base)
row(candidate, uptime)["change"]["after_unknown"]["http_check"][0]["path"] = True
assert check(candidate), "unknown uptime path must be refused"
candidate = copy.deepcopy(base)
row(candidate, alert)["change"]["after_unknown"]["conditions"][1]["condition_threshold"][0]["filter"] = True
assert check(candidate), "unknown execution filter must be refused"
for address in (channel, uptime, alert):
    candidate = copy.deepcopy(base)
    row(candidate, address)["address"] = address + "_other"
    assert check(candidate), address
print("Monitoring gate accepts computed IDs and rejects altered recipients, targets, conditions, and references.")
