#!/usr/bin/env python3
"""Exercise one-time initialization and replay without cloud calls."""
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("credential", root / "scripts/provision-newsletter-db.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def run(provision, ready, exists, version, latest=b"ENABLED", fail_add=False):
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
            return latest
        if fail_add:
            raise RuntimeError("secret write failed")
        return b""
    with patch.object(module, "api", api), patch.object(module, "gcloud", gcloud), \
         patch("builtins.open", return_value=io.StringIO(json.dumps({"database_provision": provision, "database_ready": ready}))):
        module.provision()
    return events

assert run(False, False, False, False) == []
events = run(True, False, False, False)
changes = [e for e in events if e[0] == "POST"]
adds = [e for e in events if e[0] == "gcloud" and e[1][1:3] == ("versions", "add")]
assert len(changes) == len(adds) == 1 and events.index(changes[0]) < events.index(adds[0])
assert changes[0][2]["password"].encode() in adds[0][2]
for ready in (False, True):
    events = run(True, ready, True, True)
    assert not any(e[0] in ("POST", "PUT") or (e[0] == "gcloud" and e[1][1:3] == ("versions", "add")) for e in events)
    for exists, version in ((True, False), (False, True)):
        try:
            run(True, ready, exists, version)
        except RuntimeError:
            continue
        raise AssertionError("partial credential state was accepted")
for kwargs in ({"latest": b"DISABLED"},):
    try:
        run(True, True, True, True, **kwargs)
    except RuntimeError:
        continue
    raise AssertionError("disabled latest version was accepted")
try:
    run(True, False, False, False, fail_add=True)
except RuntimeError:
    pass
else:
    raise AssertionError("failed version creation was accepted")
try:
    run(True, False, True, False)
except RuntimeError:
    pass
else:
    raise AssertionError("retry after partial user creation was accepted")
print("Initialization is one-time, replay-safe and fails closed on partial state.")
