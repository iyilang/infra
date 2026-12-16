#!/usr/bin/env python3
"""Queue states are advisory; origin health and attestation remain mandatory."""
import importlib.util
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("smoke", Path(__file__).with_name("docs-on-demand-smoke.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
refresh = '<meta http-equiv="refresh" content="5">'
for code, body in [(200, "DocsProbe"), (404, "Not an iyi module"), (202, refresh),
                   (429, "too many requests"), (503, "busy")]:
    assert m.probe_outcome(code, body) in ("terminal", "pending", "unavailable")

for status, payload, expected in [(200, {"builder": {"attested": True}, "fuse": {"ok": True}}, True),
                                  (200, {"builder": {"attested": False}, "fuse": {"ok": True}}, False),
                                  (200, {"builder": {"attested": True}, "fuse": {"ok": False}}, False),
                                  (503, {}, False)]:
    assert m.status_ok(status, payload) == expected

with patch.object(m, "get", return_value=(200, "DocsProbe")), patch.object(m.time, "sleep"):
    assert m.await_result(m.PROBE, 200, "DocsProbe", 3) == "terminal"
with patch.object(m, "get", return_value=(429, "too many requests")), patch.object(m.time, "sleep"):
    assert m.await_result(m.PROBE, 200, "DocsProbe", 3) == "unavailable"

seen = []
def worker_get(url, headers):
    seen.append(headers["Authorization"])
    return 200, '{"builder":{"attested":true},"fuse":{"ok":true}}'
with patch.object(m.subprocess, "check_output", side_effect=["first", "second"]), patch.object(m, "get", side_effect=worker_get):
    assert m.worker_status("https://worker.run.app")
    assert m.worker_status("https://worker.run.app")
assert seen == ["Bearer first", "Bearer second"], "worker calls must mint fresh tokens"
