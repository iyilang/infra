#!/usr/bin/env python3
"""Exercise the Docs builder and worker policy against unsafe planned values."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("gate", Path(__file__).with_name("check-plan.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
# These tests use the previously captured active plan while the incident
# configuration intentionally stages the builder under a blocked address.
pipeline_source = (Path(__file__).resolve().parent.parent / 'terraform/resource.google_cloud_run_v2_service.docs_pipeline.tf').read_text()
pipeline_source = pipeline_source.replace('google_cloud_run_v2_service.docs_builder_staged[0].uri',
                                          'google_cloud_run_v2_service.docs_builder[0].uri')
source_check = gate.docs_pipeline_source_valid
gate.docs_pipeline_source_valid = lambda kind: source_check(kind, pipeline_source if kind == 'builder' else None)
image = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline:0123456789ab-0123456789ab"

assert gate.normalize_docs_rollout({"public": True}) == {"public": True, "pipeline": "off", "on_demand": False}
for pipeline, enabled in (("off", False), ("dark", False), ("on", False), ("on", True)):
    value = {"public": True, "pipeline": pipeline, "on_demand": enabled}
    assert gate.normalize_docs_rollout(value) == value
for invalid in ({}, {"public": "true"}, {"public": True, "pipeline": "dark"},
                {"public": True, "pipeline": "off", "on_demand": False, "extra": 1},
                {"public": True, "pipeline": "dark", "on_demand": True}):
    try:
        gate.normalize_docs_rollout(invalid)
    except ValueError:
        pass
    else:
        raise AssertionError(f"invalid docs rollout accepted: {invalid!r}")


def block(**values):
    return [values]


def builder():
    container = {"image": image, "args": ["builder"], "ports": block(container_port=8080),
                 "env": [{"name": "DOCS_BUILD_DEADLINE", "value": "900"}],
                 "resources": block(limits={"cpu": "2", "memory": "4Gi"}, cpu_idle=True, startup_cpu_boost=True),
                 "volume_mounts": [{"name": "scratch", "mount_path": "/scratch"}],
                 "startup_probe": block(period_seconds=1, failure_threshold=120, http_get=block(path="/health", port=8080))}
    return {"name": "iyi-docs-builder", "project": "iyi-lang", "location": "us-central1", "ingress": "INGRESS_TRAFFIC_ALL",
            "invoker_iam_disabled": False, "scaling": block(min_instance_count=0, max_instance_count=2),
            "template": block(service_account="iyi-docs-builder@iyi-lang.iam.gserviceaccount.com",
                              execution_environment="EXECUTION_ENVIRONMENT_GEN1", timeout="1000s",
                              max_instance_request_concurrency=1, scaling=block(max_instance_count=2),
                              containers=[container], volumes=block(name="scratch", empty_dir=block(medium="MEMORY", size_limit="1536Mi")))}


def check(value):
    return gate.docs_pipeline_service_errors({"address": "google_cloud_run_v2_service.docs_builder[0]"},
                                             {"after_unknown": {}}, value, image, False)


valid = builder()
assert check(valid) == []
mutations = [
    lambda v: v.update(name="iyi-docs-other"),
    lambda v: v.update(project="another"),
    lambda v: v.update(location="europe-west1"),
    lambda v: v.update(ingress="INGRESS_TRAFFIC_INTERNAL_ONLY"),
    lambda v: v.update(invoker_iam_disabled=True),
    lambda v: v["scaling"][0].update(min_instance_count=1),
    lambda v: v["scaling"][0].update(max_instance_count=3),
    lambda v: v["template"][0].update(execution_environment="EXECUTION_ENVIRONMENT_GEN2"),
    lambda v: v["template"][0].update(service_account="wrong@iyi-lang.iam.gserviceaccount.com"),
    lambda v: v["template"][0].update(timeout="1001s"),
    lambda v: v["template"][0].update(max_instance_request_concurrency=2),
    lambda v: v["template"][0]["scaling"][0].update(max_instance_count=1),
    lambda v: v["template"][0]["containers"][0].update(args=["worker"]),
    lambda v: v["template"][0]["containers"][0].update(command=["/bin/sh"]),
    lambda v: v["template"][0]["containers"][0]["ports"][0].update(container_port=9000),
    lambda v: v["template"][0]["containers"][0]["env"][0].update(value="901"),
    lambda v: v["template"][0]["containers"][0].update(image="evil"),
    lambda v: v["template"][0]["containers"][0]["env"].append({"name": "DOCS_BUILDER_UNSAFE", "value": "1"}),
    lambda v: v["template"][0]["containers"][0]["resources"][0]["limits"].update(memory="8Gi"),
    lambda v: v["template"][0]["containers"][0]["resources"][0].update(cpu_idle=False),
    lambda v: v["template"][0]["containers"][0]["resources"][0].update(startup_cpu_boost=False),
    lambda v: v["template"][0]["containers"][0]["volume_mounts"][0].update(mount_path="/tmp"),
    lambda v: v["template"][0]["volumes"][0]["empty_dir"][0].update(medium="DISK"),
    lambda v: v["template"][0]["volumes"][0]["empty_dir"][0].update(size_limit="3Gi"),
    lambda v: v["template"][0]["containers"][0]["startup_probe"][0].update(failure_threshold=200),
    lambda v: v["template"][0]["containers"][0]["startup_probe"][0].update(period_seconds=2),
    lambda v: v["template"][0]["containers"][0]["startup_probe"][0]["http_get"][0].update(path="/"),
    lambda v: v["template"][0]["containers"][0]["startup_probe"][0]["http_get"][0].update(port=9000),
]
for mutate in mutations:
    candidate = copy.deepcopy(valid)
    mutate(candidate)
    assert check(candidate), "unsafe builder mutation accepted"
assert gate.has_docs_unsafe({"nested": [{"env": [{"name": "DOCS_BUILDER_UNSAFE", "value": "0"}]}]})
assert not gate.has_docs_unsafe({"env": [{"name": "SAFE", "value": "0"}]})

scheduler = {"name": "iyi-docs-tick", "project": "iyi-lang", "region": "us-central1",
             "schedule": "* * * * *", "time_zone": "Etc/UTC", "paused": False, "attempt_deadline": "1800s",
             "retry_config": block(retry_count=0), "http_target": block(
                 http_method="POST", oidc_token=block(service_account_email="iyi-docs-worker@iyi-lang.iam.gserviceaccount.com"))}
def check_scheduler(value, unknown=None):
    return gate.docs_pipeline_scheduler_errors({"address": "google_cloud_scheduler_job.docs_tick[0]"},
                                               {"after_unknown": unknown or {}}, value, "dark")
assert not check_scheduler(scheduler)
for field, value in (("name", "other"), ("project", "other"), ("region", "other"),
                     ("schedule", "0 * * * *"), ("time_zone", "UTC"), ("paused", True),
                     ("attempt_deadline", "300s")):
    candidate = copy.deepcopy(scheduler)
    candidate[field] = value
    assert check_scheduler(candidate), field
candidate = copy.deepcopy(scheduler)
candidate["http_target"][0]["oidc_token"][0]["service_account_email"] = "other@iyi-lang.iam.gserviceaccount.com"
assert check_scheduler(candidate)
candidate = copy.deepcopy(scheduler)
candidate["retry_config"][0]["retry_count"] = 1
assert check_scheduler(candidate)
assert check_scheduler(scheduler, {"retry_config": True})

for target in ("builder", "worker"):
    for principal in ("worker", "deployer"):
        address = f'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["{target}-{principal}"]'
        name = "iyi-docs-" + target
        member = ("serviceAccount:iyi-docs-worker@iyi-lang.iam.gserviceaccount.com" if principal == "worker"
                  else "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com")
        assert not gate.docs_pipeline_invoker_errors({"address": address}, {"member": member}, name)
        assert gate.docs_pipeline_invoker_errors({"address": address}, {"member": "allUsers"}, name)
        assert gate.docs_pipeline_invoker_errors({"address": address + "-other"}, {"member": member}, name)
        assert gate.docs_pipeline_invoker_errors({"address": address}, {"member": member}, "iyi-docs-other")

builder_address = "google_cloud_run_v2_service.docs_builder"
worker_address = "google_cloud_run_v2_service.docs_worker"
worker_change = {"after": {"template": block(containers=block(env=[{"name": "DOCS_BUILDER_URL"}]))},
                 "after_unknown": {"template": [{"containers": [{"env": [{"value": True}]}]}]}}
schedule_change = {"after": {"http_target": block(oidc_token=block())},
                   "after_unknown": {"http_target": [{"uri": True, "oidc_token": [{"audience": True}]}]}}
changes = [
    {"mode": "managed", "type": "google_cloud_run_v2_service", "address": builder_address + "[0]", "change": {"after": {}}},
    {"mode": "managed", "type": "google_cloud_run_v2_service", "address": worker_address + "[0]", "change": worker_change},
    {"mode": "managed", "type": "google_cloud_scheduler_job", "address": "google_cloud_scheduler_job.docs_tick[0]", "change": schedule_change},
    *[{"mode": "managed", "type": "google_cloud_run_v2_service_iam_member", "address": f'google_cloud_run_v2_service_iam_member.docs_pipeline_invoker["{name}"]',
       "change": {"after": {}}}
      for name in ("builder-worker", "builder-deployer", "worker-worker", "worker-deployer")],
]
def refs(target):
    return {"references": [target, target + ".uri"]}
plan = {"configuration": {"root_module": {"resources": [
    {"address": worker_address, "expressions": {"template": [{"containers": [{"env": [
        {"name": {"constant_value": "DOCS_BUILDER_URL"}, "value": refs(builder_address)}]}]}]}},
    {"address": "google_cloud_scheduler_job.docs_tick", "expressions": {"http_target": [{
        "uri": refs(worker_address), "oidc_token": [{"audience": refs(worker_address)}]}]}},
]}}}
assert not gate.docs_pipeline_relationship_errors(plan, changes)
known = copy.deepcopy(changes)
known[0]["change"]["after"]["uri"] = "https://builder-123.run.app"
known[1]["change"]["after"]["uri"] = "https://worker-123.run.app"
known[1]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = "https://builder-123.run.app"
known[1]["change"]["after_unknown"] = {}
known[2]["change"]["after"]["http_target"][0]["uri"] = "https://worker-123.run.app/tick"
known[2]["change"]["after"]["http_target"][0]["oidc_token"][0]["audience"] = "https://worker-123.run.app"
known[2]["change"]["after_unknown"] = {}
assert not gate.docs_pipeline_relationship_errors({}, known)
bad_known = copy.deepcopy(known)
bad_known[1]["change"]["after"]["template"][0]["containers"][0]["env"][0]["value"] = "https://other.run.app"
assert gate.docs_pipeline_relationship_errors({}, bad_known)
bad_known = copy.deepcopy(known)
bad_known[2]["change"]["after"]["http_target"][0]["oidc_token"][0]["audience"] = "https://other.run.app"
assert gate.docs_pipeline_relationship_errors({}, bad_known)
bad_known = copy.deepcopy(known)
bad_known[2]["change"]["after"]["http_target"][0]["uri"] = "https://other.run.app/tick"
assert gate.docs_pipeline_relationship_errors({}, bad_known)
for path in ("builder", "target", "audience"):
    candidate = copy.deepcopy(plan)
    resources = candidate["configuration"]["root_module"]["resources"]
    if path == "builder":
        expression = resources[0]["expressions"]["template"][0]["containers"][0]["env"][0]["value"]
    elif path == "target":
        expression = resources[1]["expressions"]["http_target"][0]["uri"]
    else:
        expression = resources[1]["expressions"]["http_target"][0]["oidc_token"][0]["audience"]
    expression["references"] = ["google_cloud_run_v2_service.other", "google_cloud_run_v2_service.other.uri"]
    assert gate.docs_pipeline_relationship_errors(candidate, changes), path
