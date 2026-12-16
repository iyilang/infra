#!/usr/bin/env python3
"""Test builder verdict validation against missing and modified results."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("probes", Path(__file__).with_name("check-docs-builder-probes.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
valid = ("\n".join(m.EXPECTED) + "\n").encode()
assert m.validate(valid)
assert not m.validate(valid.replace(b"PROBE inet: REFUSED\n", b"", 1))
assert not m.validate(valid.replace(b"PROBE inet: REFUSED", b"PROBE inet: ALLOWED", 1))
assert not m.validate(valid + b"PROBE unexpected: REFUSED\n")
assert not m.validate(valid.replace(b"DOCS_PROBE_OK\n", b"DOCS_PROBE_OK"))
