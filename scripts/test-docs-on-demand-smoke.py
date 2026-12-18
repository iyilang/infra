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
with patch.dict(m.os.environ, {"IYI_DOCS_WORKER_TOKEN": "fresh.token"}), patch.object(m, "get", side_effect=worker_get):
    assert m.worker_status("https://worker.run.app")
assert seen == ["Bearer fresh.token"], "the WIF action token must reach the worker request"
with patch.dict(m.os.environ, {"IYI_DOCS_WORKER_TOKEN": "fresh.token",
                              "IYI_DEPLOYER_SERVICE_ACCOUNT": "iyi-deployer@iyi-lang.iam.gserviceaccount.com"}), \
     patch.object(m.docs_auth, "diagnose") as diagnostic, \
     patch.object(m.time, "sleep"), \
     patch.object(m, "get", side_effect=[(403, "denied"), (200, '{"builder":{"attested":true},"fuse":{"ok":true}}')]) as request:
    assert m.worker_status("https://worker.run.app")
    assert request.call_count == 2
    diagnostic.assert_called_once()
with patch.dict(m.os.environ, {"IYI_DOCS_WORKER_TOKEN": "fresh.token"}), \
     patch.object(m.docs_auth, "diagnose") as diagnostic, patch.object(m, "get", return_value=(401, "unauthorized")) as request:
    assert not m.worker_status("https://worker.run.app")
    assert request.call_count == 1
    diagnostic.assert_not_called()
with patch.dict(m.os.environ, {"IYI_DOCS_WORKER_TOKEN": 'bad"\\ninjected'}), patch.object(m, "get", side_effect=worker_get):
    try:
        m.worker_status("https://worker.run.app")
    except RuntimeError:
        pass
    else:
        raise AssertionError("invalid token accepted")
