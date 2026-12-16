#!/usr/bin/env python3
"""Exercise Docs credential admission without contacting Cloud SQL."""
import copy
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("docs_credentials", Path(__file__).with_name("provision-docs-db.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

image = "us-central1-docker.pkg.dev/iyi-lang/iyi/packs-catalog:current"
job = {"spec": {"template": {"spec": {"template": {"spec": {"containers": [{"image": image}]}}}}}}
execution = {"metadata": {"creationTimestamp": "2026-12-16T00:00:00Z"},
             "spec": {"taskCount": 1, "template": {"spec": {"containers": [{"image": image}]}}},
             "status": {"succeededCount": 1, "completionTime": "2026-12-16T00:00:01Z"}}
assert m.current_catalog_succeeded(job, [execution])
for mutant in ({}, {**execution, "status": {"failedCount": 1}},
               {**execution, "metadata": {}},
               {**execution, "spec": {**execution["spec"], "template": {"spec": {"containers": [{"image": "stale"}]}}}}):
    assert not m.current_catalog_succeeded(job, [mutant])
newer = copy.deepcopy(execution)
newer["metadata"]["creationTimestamp"] = "2026-12-16T00:01:00Z"
newer["status"] = {"failedCount": 1}
assert not m.current_catalog_succeeded(job, [execution, newer])


def run(users=(), secret=False):
    events = []
    def api(method, path, body=None):
        events.append((method, path, body))
        if path.endswith("/users") and method == "GET":
            return {"items": list(users)}
        if method == "POST":
            return {"name": "operation"}
        if path.startswith("/operations/"):
            return {"status": "DONE"}
        return {"state": "RUNNABLE"}
    def gcloud(*args, input_bytes=None):
        events.append(("gcloud", args, input_bytes))
        if args[:4] == ("run", "jobs", "describe", "iyi-packs-catalog"):
            return json.dumps(job).encode()
        if args[:4] == ("run", "jobs", "executions", "list"):
            return json.dumps([execution]).encode()
        return b""
    config = {"public": True, "pipeline": "dark", "on_demand": False}
    with patch("builtins.open", return_value=io.StringIO(json.dumps(config))), \
         patch.dict("os.environ", {"TF_VAR_docs_pipeline_ready": "true"}), \
         patch.object(m.packs, "api", api), patch.object(m.packs, "gcloud", gcloud), \
         patch.object(m.packs, "enabled_secret", return_value=secret):
        m.provision()
    return events

created = run()
user = next(event[2] for event in created if event[0] == "POST")
assert user["name"] == "docs_worker_login" and user["databaseRoles"] == ["docs_worker"]
secret_write = next(event for event in created if event[0] == "gcloud" and event[1][:3] == ("secrets", "versions", "add"))
assert user["password"].encode() in secret_write[2] and b"max_pool_size" not in secret_write[2]
existing = {"name": "docs_worker_login", "databaseRoles": ["docs_worker"]}
assert not any(event[0] == "POST" for event in run([existing], True))
for users, version in (([existing], False), ([], True), ([{**existing, "databaseRoles": []}], True)):
    try:
        run(users, version)
    except RuntimeError:
        pass
    else:
        raise AssertionError("unsafe credential state accepted")
