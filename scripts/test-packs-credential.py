#!/usr/bin/env python3
"""Exercise packs credential provisioning with an in-memory Cloud SQL API."""
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("credential", root / "scripts/provision-packs-db.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def run(provision=True, ready=False, users=(), versions=(), runnable=True, success=True, token=True, paused=False):
    events = []
    def api(method, path, body=None):
        events.append((method, path, body))
        if path.endswith("/users") and method == "GET":
            return {"items": [{"name": x} for x in users]}
        if path.endswith("/users"):
            return {"name": "op"}
        if path.startswith("/operations/"):
            return {"status": "DONE"}
        return {"state": "RUNNABLE" if runnable else "PENDING"}
    def gcloud(*args, input_bytes=None):
        events.append(("gcloud", args, input_bytes))
        if args[:3] == ("secrets", "versions", "list"):
            return b"1" if (args[3] in versions or (args[3] == "iyi-packs-github-token" and token)) else b""
        if args[:3] == ("secrets", "versions", "describe"):
            return b"ENABLED"
        if args[:4] == ("run", "jobs", "executions", "list"):
            return json.dumps([{"apiVersion": "run.googleapis.com/v1", "kind": "Execution",
                                "spec": {"taskCount": 1}, "status": {"succeededCount": 1 if success else 0,
                                "completionTime": "2026-12-12T09:32:52.435600Z"}}]).encode()
        return b""
    flags = {"database_provision": provision, "database_ready": ready, "catalog_paused": paused}
    def open_file(path, **kwargs):
        return io.StringIO(json.dumps(flags if path.endswith("packs.json") else {"database_provision": True}))
    with patch.object(m, "api", api), patch.object(m, "gcloud", gcloud), patch("builtins.open", open_file):
        m.provision()
    return events


def refuses(**kwargs):
    try:
        run(**kwargs)
    except (RuntimeError, ValueError):
        return
    raise AssertionError(f"unsafe credential state accepted: {kwargs}")

assert run(provision=False) == []
assert run(paused=True, runnable=False, token=False, users=["packs_writer"], versions=[]) == []
# Real gcloud v1 output nests taskCount in spec and completion and counts in status.
actual_shape = {"apiVersion": "run.googleapis.com/v1", "kind": "Execution",
                "spec": {"taskCount": 1},
                "status": {"completionTime": "2026-12-12T09:32:52.435600Z", "succeededCount": 1}}
assert m.successful_execution(actual_shape)
assert not m.successful_execution({"spec": {"taskCount": 2}, "status": {"succeededCount": 1, "completionTime": "2026-12-12T09:32:52Z"}})
assert not m.successful_execution({"spec": {"taskCount": 1}, "status": {"succeededCount": 1}})
assert not m.successful_execution({"spec": {"taskCount": 1}, "status": {"succeededCount": 1, "failedCount": 1, "completionTime": "2026-12-12T09:32:52Z"}})
assert not m.successful_execution({"succeededCount": 1})
for kwargs in ({"runnable": False}, {"token": False}, {"users": ["packs_writer"]},
               {"versions": ["iyi-packs-writer-database-url"]}, {"ready": True, "success": False}):
    refuses(**kwargs)
events = run()
post = [e for e in events if e[0] == "POST"]
adds = [e for e in events if e[0] == "gcloud" and e[1][:3] == ("secrets", "versions", "add")]
assert len(post) == len(adds) == 1 and events.index(post[0]) < events.index(adds[0])
assert post[0][2]["name"] == "packs_writer" and post[0][2]["password"].encode() in adds[0][2]
events = run(ready=True, users=["packs_writer"], versions=["iyi-packs-writer-database-url"])
post = [e for e in events if e[0] == "POST"]
assert len(post) == 1 and post[0][2]["name"] == "packs_reader" and post[0][2]["databaseRoles"] == ["packs_read"]
assert any(e[0] == "gcloud" and e[1][:4] == ("run", "jobs", "executions", "list") for e in events)
events = run(ready=True, users=["packs_writer", "packs_reader"], versions=["iyi-packs-writer-database-url", "iyi-packs-reader-database-url"])
assert not any(e[0] == "POST" for e in events)
print("Packs credentials: disabled, creation, replay, partial state and execution gates passed.")
