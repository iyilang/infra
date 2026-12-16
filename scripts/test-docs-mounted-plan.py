#!/usr/bin/env python3
"""Reject unsafe mounted Docs runtime changes."""
import copy
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("gate", Path(__file__).with_name("check-plan.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
image = "example.test/docs:approved"
resource = {"address": 'google_cloud_run_v2_service.services["iyi-docs"]'}
volume = {"name": "docs-store", "gcs": [{"bucket": "iyi-iyi-lang-docs-objects", "read_only": True, "mount_options": ["metadata-cache-ttl-secs=10"]}]}
container = {"image": image, "volume_mounts": [{"name": "docs-store", "mount_path": "/docs-store"}],
             "startup_probe": [{"http_get": [{"path": "/health", "port": 8080}]}],
             "resources": [{"limits": {"cpu": "1", "memory": "1Gi"}, "cpu_idle": True}],
             "env": [{"name": "IYI_WEB_ENV", "value": "production"}, {"name": "DOCS_DIR", "value": "/docs-store"},
                     {"name": "DOCS_CANONICAL_ORIGIN", "value": "https://docs.iyi.dev"}]}
service = {"name": "iyi-docs", "project": "iyi-lang", "location": "us-central1", "ingress": "INGRESS_TRAFFIC_ALL",
           "invoker_iam_disabled": True, "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
           "scaling": [{"min_instance_count": 0, "max_instance_count": 2}],
           "template": [{"service_account": "iyi-docs@iyi-lang.iam.gserviceaccount.com", "execution_environment": "EXECUTION_ENVIRONMENT_GEN2",
                         "max_instance_request_concurrency": 20, "timeout": "60s", "volumes": [volume], "containers": [container]}]}
change = {"actions": ["create"], "after_unknown": {}}
def check(value, mask=None):
    return gate.check_docs_service(resource, value, change | {"after_unknown": mask or {}}, True, image, "on")
assert not check(service), check(service)
for mutate in (
    lambda s: s["template"][0].update(execution_environment="EXECUTION_ENVIRONMENT_GEN1"),
    lambda s: s["template"][0]["volumes"][0]["gcs"][0].update(bucket="other"),
    lambda s: s["template"][0]["volumes"][0]["gcs"][0].update(read_only=False),
    lambda s: s["template"][0]["volumes"][0]["gcs"][0].update(mount_options=[]),
    lambda s: s["template"][0]["containers"][0]["volume_mounts"][0].update(mount_path="/other"),
    lambda s: s["template"][0]["containers"][0]["startup_probe"][0]["http_get"][0].update(path="/"),
    lambda s: s["template"][0]["containers"][0]["resources"][0]["limits"].update(memory="512Mi"),
    lambda s: s["template"][0]["containers"][0]["env"][1].update(value="/app/docs-store"),
):
    candidate = copy.deepcopy(service)
    mutate(candidate)
    assert check(candidate), candidate
for mask in ({"template": [{"volumes": True}]}, {"template": [{"execution_environment": True}]},
             {"template": [{"containers": [{"startup_probe": True}]}]}):
    assert check(service, mask), mask

web = copy.deepcopy(service)
web_template = web["template"][0]
web_container = web_template["containers"][0]
web_template["volumes"].append({"name": "cloudsql", "cloud_sql_instance": [{"instances": ["iyi-lang:us-central1:iyi-newsletter"]}]})
web_container["volume_mounts"].append({"name": "cloudsql", "mount_path": "/cloudsql"})
web_container["env"].append({"name": "DATABASE_URL", "value_source": [{"secret_key_ref": [{"secret": "iyi-docs-database-url", "version": "latest"}]}]})
def check_web(value):
    return gate.check_docs_service(resource, value, change, True, image, "on", True)
assert not check_web(web), check_web(web)
for mutate in (
    lambda s: s["template"][0]["volumes"][1]["cloud_sql_instance"][0].update(instances=["other"]),
    lambda s: s["template"][0]["containers"][0]["volume_mounts"][1].update(mount_path="/other"),
    lambda s: s["template"][0]["containers"][0]["env"][-1]["value_source"][0]["secret_key_ref"][0].update(secret="other"),
    lambda s: s["template"][0]["containers"][0]["env"][-1]["value_source"][0]["secret_key_ref"][0].update(version="1"),
    lambda s: s["template"][0]["containers"][0]["env"][-1].update(value="literal"),
    lambda s: s["template"][0]["containers"][0]["env"].pop(),
):
    candidate = copy.deepcopy(web)
    mutate(candidate)
    assert check_web(candidate), candidate
assert check(web)
