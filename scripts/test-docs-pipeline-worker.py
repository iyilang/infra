#!/usr/bin/env python3
"""Exercise the worker's resource and credential policy."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("gate", Path(__file__).with_name("check-plan.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
image = "us-central1-docker.pkg.dev/iyi-lang/iyi/docs-pipeline:0123456789ab-0123456789ab"
b = lambda **kw: [kw]
env = {"DOCS_BUCKET": "iyi-iyi-lang-docs-objects", "DOCS_BUILDER_URL": "https://builder.run.app",
       "DOCS_REQUESTS": "0", "DOCS_BUILDER_CONCURRENCY": "2", "DOCS_PIN_GENERATION": "",
       "DOCS_BUDGET_TOTAL_SECONDS": "28800", "DOCS_BUDGET_REQUEST_SECONDS": "14400", "DOCS_BUDGET_OWNER_SECONDS": "7200"}
envs = [{"name": name, "value": value} for name, value in env.items()]
envs.append({"name": "DATABASE_URL", "value_source": b(secret_key_ref=b(secret="iyi-docs-worker-database-url", version="latest"))})
container = {"image": image, "args": ["worker"], "ports": b(container_port=8080), "env": envs,
             "resources": b(limits={"cpu": "1", "memory": "2Gi"}, cpu_idle=True),
             "volume_mounts": [{"name": "cloudsql", "mount_path": "/cloudsql"}, {"name": "docs-store", "mount_path": "/docs-store"}],
             "startup_probe": b(http_get=b(path="/health", port=8080))}
valid = {"name": "iyi-docs-worker-b", "project": "iyi-lang", "location": "us-central1", "ingress": "INGRESS_TRAFFIC_ALL",
         "invoker_iam_disabled": False, "scaling": b(min_instance_count=0, max_instance_count=1),
         "template": b(service_account="iyi-docs-worker@iyi-lang.iam.gserviceaccount.com", execution_environment="EXECUTION_ENVIRONMENT_GEN2",
                       timeout="1800s", max_instance_request_concurrency=2, scaling=b(max_instance_count=1), containers=[container],
                       volumes=[{"name": "cloudsql", "cloud_sql_instance": b(instances=["iyi-lang:us-central1:iyi-newsletter"])},
                                {"name": "docs-store", "gcs": b(bucket="iyi-iyi-lang-docs-objects", read_only=True, mount_options=["metadata-cache-ttl-secs=10"])}])}


def check(value, unknown=None):
    return gate.docs_pipeline_service_errors({"address": "google_cloud_run_v2_service.docs_worker_b[0]"},
                                             {"after_unknown": unknown or {}}, value, image, False)


assert not check(valid)
enabled = copy.deepcopy(valid)
next(e for e in enabled["template"][0]["containers"][0]["env"] if e["name"] == "DOCS_REQUESTS")["value"] = "1"
assert not gate.docs_pipeline_service_errors({"address": "google_cloud_run_v2_service.docs_worker_b[0]"},
                                             {"after_unknown": {}}, enabled, image, True)
assert gate.docs_pipeline_service_errors({"address": "google_cloud_run_v2_service.docs_worker_b[0]"},
                                         {"after_unknown": {}}, valid, image, True)
for name, value in (("DOCS_BUDGET_TOTAL_SECONDS", "28801"), ("DOCS_BUDGET_REQUEST_SECONDS", "14401"),
                    ("DOCS_BUDGET_OWNER_SECONDS", "7201"), ("DOCS_BUDGET_TOTAL_SECONDS", "28799"),
                    ("DOCS_BUDGET_TOTAL_SECONDS", "0"), ("DOCS_BUDGET_REQUEST_SECONDS", "86401"),
                    ("DOCS_BUDGET_OWNER_SECONDS", "nan"), ("DOCS_REQUESTS", "1"),
                    ("DOCS_PIN_GENERATION", "../escape"), ("DOCS_PIN_GENERATION", "..")):
    candidate = copy.deepcopy(valid)
    next(e for e in candidate["template"][0]["containers"][0]["env"] if e["name"] == name)["value"] = value
    assert check(candidate), name
candidate = copy.deepcopy(valid)
next(e for e in candidate["template"][0]["containers"][0]["env"] if e["name"] == "DOCS_PIN_GENERATION")["value"] = "20261216T010000Z-abcdef"
assert not check(candidate)
for mutation in (
    lambda v: v["template"][0].update(service_account="other@iyi-lang.iam.gserviceaccount.com"),
    lambda v: v["template"][0].update(execution_environment="EXECUTION_ENVIRONMENT_GEN1"),
    lambda v: v["template"][0].update(timeout="1000s"),
    lambda v: v["template"][0].update(max_instance_request_concurrency=3),
    lambda v: v["template"][0]["containers"][0]["resources"][0]["limits"].update(cpu="2"),
    lambda v: v["template"][0]["containers"][0]["resources"][0].update(cpu_idle=False),
    lambda v: v["template"][0]["containers"][0]["resources"][0].update(cpu_idle=None),
    lambda v: v["template"][0]["containers"][0]["resources"][0].update(cpu_idle=1),
    lambda v: v["template"][0]["containers"][0]["startup_probe"][0]["http_get"][0].update(path="/"),
    lambda v: v["template"][0]["containers"][0]["volume_mounts"][1].update(mount_path="/other"),
    lambda v: v["template"][0]["volumes"][1]["gcs"][0].update(bucket="other"),
    lambda v: v["template"][0]["volumes"][1]["gcs"][0].update(mount_options=[]),
    lambda v: v["template"][0]["volumes"][1]["gcs"][0].update(read_only=False),
    lambda v: v["template"][0]["volumes"][0]["cloud_sql_instance"][0].update(instances=["other"]),
    lambda v: v["template"][0]["containers"][0]["env"][-1]["value_source"][0]["secret_key_ref"][0].update(secret="other"),
    lambda v: v["template"][0]["containers"][0]["env"][-1]["value_source"][0]["secret_key_ref"][0].update(version="1"),
    lambda v: v["template"][0]["containers"][0]["env"].append({"name": "DOCS_BUILDER_UNSAFE", "value": "1"}),
):
    candidate = copy.deepcopy(valid)
    mutation(candidate)
    assert check(candidate)
assert check(valid, {"template": [{"service_account": True}]})
assert gate.contains_docs_secret({"secret": "iyi-docs-worker-database-url"})
assert gate.contains_docs_secret({"secret": "iyi-docs-database-url"})
assert not gate.contains_docs_secret({"secret": "iyi-newsletter-database-url"})
wrong_workload = copy.deepcopy(valid)
wrong_workload["name"] = "iyi-something-else"
assert gate.docs_pipeline_service_errors({"address": "google_cloud_run_v2_service.services[\"iyi-something-else\"]", "type": "google_cloud_run_v2_service"},
                                         {}, wrong_workload, image, False)
