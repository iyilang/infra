#!/usr/bin/env python3
"""Exercise the deployed hostile-run verdict against leak and truncation cases."""
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("try_probes", Path(__file__).with_name("check-try-probes.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

entries = [f"{name}: {verdict}" for name, verdict in module.REQUIRED.items()]
entries.append("runtime-extra: REFUSED errno=38")
expected = "\n".join(entries) + "\n"
output = "\n".join("PROBE " + entry for entry in entries) + "\nLESSON_OK sum=20\n"
result = {"phase": "run", "exit_code": 0, "timed_out": False, "stdout_truncated": False, "stdout": output}
assert module.check(expected, result) == entries


def rejects(manifest, run):
    try:
        module.check(manifest, run)
    except ValueError:
        return
    raise AssertionError("unsafe deployed probe result passed")


rejects(expected, {**result, "stdout": output.replace("PROBE runtime-net: REFUSED errno=97", "PROBE runtime-net: LEAK socket created")})
rejects(expected, {**result, "stdout": output.replace("PROBE runtime-dns: REFUSED errno=97\n", "")})
rejects(expected, {**result, "stdout": output + "PROBE unexpected: LEAK\n"})
rejects(expected, {**result, "stdout": output.replace("LESSON_OK sum=20", "")})
rejects(expected, {**result, "timed_out": True})
rejects(expected, {**result, "stdout_truncated": True})
rejects(expected, {**result, "exit_code": 1})
rejects(expected.replace("runtime-net: REFUSED errno=97\n", ""), result)
rejects(expected.replace("runtime-net: REFUSED errno=97", "runtime-net: LEAK socket created"), result)
rejects(expected + entries[0] + "\n", result)
print("Deployed probe checker rejects leaks, missing and extra markers, and incomplete runs.")
