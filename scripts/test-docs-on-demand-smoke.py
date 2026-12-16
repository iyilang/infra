#!/usr/bin/env python3
"""Exercise rollout smoke response handling without contacting production."""
import importlib.util
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("smoke", Path(__file__).with_name("docs-on-demand-smoke.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
refresh = '<meta http-equiv="refresh" content="5">'
responses = iter([(202, refresh), (200, "DocsProbe")])
with patch.object(m, "get", side_effect=lambda *args: next(responses)), patch.object(m.time, "sleep"):
    m.await_result(m.PROBE, 200, "DocsProbe", 900, True)
for responses in ([(202, "no refresh")], [(404, "not found")], [(200, "DocsProbe")]):
    with patch.object(m, "get", side_effect=responses), patch.object(m.time, "sleep"):
        try:
            m.await_result(m.PROBE, 200, "DocsProbe", 900, True)
        except RuntimeError:
            pass
        else:
            raise AssertionError("invalid state accepted")
