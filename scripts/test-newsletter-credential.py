#!/usr/bin/env python3
"""Exercise credential sequencing without contacting Cloud SQL or Secret Manager."""
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("credential", root / "scripts/provision-newsletter-db.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def run(ready, exists, version, fail_secret=False):
    events = []
    def api(method, path, body=None):
        events.append((method, path, body))
        if path.endswith("/users") and method == "GET":
            return {"items": [{"name": "newsletter"}]} if exists else {"items": []}
        if path.startswith("/operations/"):
            return {"status": "DONE"}
        return {"name": "operation"}
    def gcloud(*args, input_bytes=None):
        events.append(("gcloud", args, input_bytes))
        if args[1:3] == ("versions", "list"):
            return b"1" if version else b""
        if args[1:3] == ("versions", "describe"):
            return b"ENABLED"
        if fail_secret:
            raise RuntimeError("secret write failed")
        return b""
    with patch.object(module, "api", api), patch.object(module, "gcloud", gcloud), \
         patch("builtins.open", return_value=io.StringIO(json.dumps({"database_ready": ready}))):
        module.provision()
    return events

for exists in (False, True):
    for version in (False, True):
        events = run(False, exists, version)
        changes = [e for e in events if e[0] in ("POST", "PUT")]
        adds = [e for e in events if e[0] == "gcloud" and e[1][1:3] == ("versions", "add")]
        assert len(changes) == len(adds) == 1
        assert events.index(changes[0]) < events.index(adds[0])
        assert changes[0][2]["password"].encode() in adds[0][2]
        if exists and version:
            events = run(True, exists, version)
            assert not any(e[0] in ("POST", "PUT") or (e[0] == "gcloud" and e[1][1:3] == ("versions", "add")) for e in events)
        else:
            try:
                run(True, exists, version)
                raise AssertionError("missing credential accepted")
            except RuntimeError:
                pass
try:
    run(False, True, True, fail_secret=True)
    raise AssertionError("failed secret write was accepted")
except RuntimeError:
    pass
retry = run(False, True, True)
assert any(e[0] == "PUT" for e in retry)
assert any(e[0] == "gcloud" and e[1][1:3] == ("versions", "add") for e in retry)
print("Credential provisioning respects the rollout gate and write ordering.")
