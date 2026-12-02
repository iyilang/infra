#!/usr/bin/env python3
"""Exercise the deployed hostile-run verdict against leak and truncation cases."""
import importlib.util
import json
import subprocess
import sys
import tempfile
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

def failure(run, manifest=expected):
    try:
        module.check(manifest, run)
    except ValueError as error:
        return str(error)
    raise AssertionError("unsafe deployed probe result passed")


def marker_report(run, manifest=expected):
    message = failure(run, manifest)
    assert "; marker_names=" in message, message
    return json.loads(message.split("; marker_names=", 1)[1])


secret = "SENSITIVE_VISITOR_TOKEN_9e71"
wrong_verdict = {**result, "stdout": output.replace(
    "PROBE runtime-net: REFUSED errno=97", f"PROBE runtime-net: LEAK {secret}")}
report = marker_report(wrong_verdict)
assert report["expected_names"] == report["actual_names"], report
assert entries.index("runtime-net: REFUSED errno=97") + 1 in report["different_positions"], report
assert report["changed_verdict_names"] == ["runtime-net"], report
assert secret not in json.dumps(report) and "LEAK" not in json.dumps(report), report

missing = {**result, "stdout": output.replace("PROBE runtime-dns: REFUSED errno=97\n", "")}
report = marker_report(missing)
assert "runtime-dns" in report["expected_names"] and "runtime-dns" not in report["actual_names"], report
assert report["actual_count"] == report["expected_count"] - 1
assert report["missing_names"]["runtime-dns"] == 1, report

extra = {**result, "stdout": output + f"PROBE {secret}: LEAK {secret}\n"}
report = marker_report(extra)
assert report["actual_names"][-1] == "<redacted>" and report["actual_count"] == report["expected_count"] + 1
assert report["extra_names"]["<redacted>"] == 1, report
assert secret not in json.dumps(report)

duplicate = {**result, "stdout": output + "PROBE runtime-net: REFUSED errno=97\n"}
report = marker_report(duplicate)
assert report["actual_names"].count("runtime-net") == 2
assert report["actual_count"] == report["expected_count"] + 1
assert report["extra_names"]["runtime-net"] == 1, report

malformed = {**result, "stdout": output.replace(
    "PROBE runtime-dns: REFUSED errno=97", f"PROBE \x1b[31m{secret}\x1b[0m")}
report = marker_report(malformed)
assert "<malformed>" in report["actual_names"] and secret not in json.dumps(report)

many = {**result, "stdout": output + (f"PROBE {secret}: {secret}\n" * 300)}
report = marker_report(many)
assert report["actual_count"] == len(entries) + 300 and report["omitted_positions"] > 0
assert report["extra_names"]["<redacted>"] == 300, report
assert len(json.dumps(report)) < 16000 and secret not in json.dumps(report)

truncated = {**result, "stdout": output + secret, "stdout_truncated": True}
message = failure(truncated)
assert "truncated" in message and "marker_names=" not in message and secret not in message

mqueue = "runtime-mqueue: REFUSED errno=13 /dev/mqueue"
mqueue_expected = expected
mqueue_output = output
assert module.check(mqueue_expected, {**result, "stdout": mqueue_output}) == entries
absent_mqueue = mqueue_output.replace(mqueue, "runtime-mqueue: REFUSED errno=2 /dev/mqueue")
assert module.check(mqueue_expected, {**result, "stdout": absent_mqueue}) == [
    "runtime-mqueue: REFUSED errno=2 /dev/mqueue" if entry == mqueue else entry for entry in entries
]
for invalid in (
    absent_mqueue.replace("runtime-mqueue: REFUSED errno=2", "runtime-mqueue: LEAK errno=2"),
    absent_mqueue.replace("runtime-mqueue: REFUSED errno=2", "runtime-mqueue: REFUSED errno=20"),
    absent_mqueue.replace("/dev/mqueue", "/dev/mqueue/other"),
    absent_mqueue.replace("PROBE runtime-net: REFUSED errno=97", "PROBE runtime-net: REFUSED errno=2"),
    absent_mqueue + "PROBE runtime-mqueue: REFUSED errno=13 /dev/mqueue\n",
    absent_mqueue.replace("PROBE runtime-mqueue: REFUSED errno=2 /dev/mqueue\n", ""),
):
    rejects(mqueue_expected, {**result, "stdout": invalid})
rejects(mqueue_expected, {**result, "stdout": absent_mqueue, "stdout_truncated": True})
rejects(expected, {**result, "stdout": output.replace(
    "PROBE runtime-net: REFUSED errno=97", "PROBE runtime-net: REFUSED errno=2")})
for actual, category in (
    ("LEAK writable /dev/mqueue", "LEAK"),
    (f"REFUSED errno={secret} /dev/mqueue", "other/malformed"),
    ("REFUSED errno=99 /dev/mqueue", "other/malformed"),
):
    run = {**result, "stdout": mqueue_output.replace(mqueue, "runtime-mqueue: " + actual)}
    report = marker_report(run, mqueue_expected)
    assert report["runtime_mqueue_categories"] == {category: 1}, report
    assert report["changed_verdict_names"] == ["runtime-mqueue"], report
    assert secret not in json.dumps(report)

malformed_mqueue = {**result, "stdout": mqueue_output.replace(mqueue, "runtime-mqueue")}
report = marker_report(malformed_mqueue, mqueue_expected)
assert report["runtime_mqueue_categories"] == {"other/malformed": 1}, report

duplicate_mqueue = {**result, "stdout": mqueue_output + "PROBE runtime-mqueue: LEAK writable /dev/mqueue\n"}
report = marker_report(duplicate_mqueue, mqueue_expected)
assert report["runtime_mqueue_categories"] == {"LEAK": 1, "REFUSED errno=13": 1}, report
assert report["extra_names"]["runtime-mqueue"] == 1, report

other_failure = {**result, "stdout": mqueue_output.replace(
    "PROBE runtime-net: REFUSED errno=97", f"PROBE runtime-net: LEAK {secret}")}
report = marker_report(other_failure, mqueue_expected)
assert report["runtime_mqueue_categories"] == {"REFUSED errno=13": 1}, report
assert secret not in json.dumps(report)

truncated_mqueue = {**result, "stdout": mqueue_output + secret, "stdout_truncated": True}
message = failure(truncated_mqueue, mqueue_expected)
assert "truncated" in message and "runtime_mqueue_categories" not in message and secret not in message

with tempfile.TemporaryDirectory() as directory:
    manifest_path = Path(directory) / "expected.txt"
    result_path = Path(directory) / "result.json"
    manifest_path.write_text(expected, encoding="utf-8")
    result_path.write_text(json.dumps(wrong_verdict), encoding="utf-8")
    command = subprocess.run([sys.executable, str(Path(__file__).with_name("check-try-probes.py")),
                              str(manifest_path), str(result_path)], capture_output=True, text=True)
    assert command.returncode != 0 and command.stdout == "" and secret not in command.stderr
    assert "runtime-net" in command.stderr and "LEAK" not in command.stderr
    result_path.write_text(json.dumps({**result, "stdout": output + f"Bearer {secret}\n"}), encoding="utf-8")
    command = subprocess.run([sys.executable, str(Path(__file__).with_name("check-try-probes.py")),
                              str(manifest_path), str(result_path)], capture_output=True, text=True)
    assert command.returncode == 0 and secret not in command.stdout + command.stderr
    manifest_path.write_text(mqueue_expected, encoding="utf-8")
    result_path.write_text(json.dumps({**result, "stdout": mqueue_output.replace(
        mqueue, f"runtime-mqueue: REFUSED errno={secret} /dev/mqueue")}), encoding="utf-8")
    command = subprocess.run([sys.executable, str(Path(__file__).with_name("check-try-probes.py")),
                              str(manifest_path), str(result_path)], capture_output=True, text=True)
    assert command.returncode != 0 and command.stdout == "" and secret not in command.stderr
    assert "other/malformed" in command.stderr
print("Deployed probe checker rejects leaks, missing and extra markers, and incomplete runs.")
