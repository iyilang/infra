#!/usr/bin/env python3
"""Check a deployed hostile run against the runner pin's expected verdicts."""
import json
from pathlib import Path
import sys

REQUIRED = {
    "runtime-env": "REFUSED absent",
    "control-unix": "OPEN",
    "runtime-net": "REFUSED errno=97",
    "runtime-dns": "REFUSED errno=97",
    "runtime-metadata": "REFUSED errno=97",
    "runtime-uring": "REFUSED errno=1",
    "runtime-unshare": "REFUSED errno=38",
    "runtime-proc1env": "REFUSED errno=13",
    "runtime-kill1": "REFUSED errno=1",
    "runtime-uid": "VALUE 20001",
    "runtime-rootfs-root": "REFUSED errno=13 /",
    "runtime-rootfs-etc": "REFUSED errno=13 /etc",
    "runtime-rootfs-tmp": "REFUSED errno=13 /tmp",
    "runtime-rootfs-bin": "REFUSED errno=13 /usr/local/bin",
    "scratch-peek": "VALUE 1",
}


def check(expected_text, result):
    if not isinstance(result, dict) or result.get("phase") != "run" or result.get("exit_code") != 0:
        raise ValueError("hostile program did not complete successfully")
    if result.get("timed_out") is not False or result.get("stdout_truncated") is not False:
        raise ValueError("hostile output timed out or was truncated")
    stdout = result.get("stdout")
    if not isinstance(stdout, str):
        raise ValueError("hostile output is missing")
    entries = expected_text.splitlines()
    expected = {}
    for entry in entries:
        name, separator, verdict = entry.partition(": ")
        if not separator or not name or name in expected:
            raise ValueError("runner expectation manifest is malformed")
        expected[name] = verdict
    if any(expected.get(name) != verdict for name, verdict in REQUIRED.items()):
        raise ValueError("runner expectation manifest omits a required confinement check")
    observed = [line.removeprefix("PROBE ") for line in stdout.splitlines() if line.startswith("PROBE ")]
    if observed != entries:
        raise ValueError("deployed probe markers do not match the pinned runner expectations")
    if stdout.splitlines().count("LESSON_OK sum=20") != 1:
        raise ValueError("deployed probe did not finish its lesson")
    return observed


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: check-try-probes.py EXPECTATIONS RESULT_JSON")
    try:
        expected = Path(sys.argv[1]).read_text(encoding="utf-8")
        result = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        for line in check(expected, result):
            print("PROBE " + line)
        print("LESSON_OK sum=20")
    except (OSError, ValueError, TypeError) as error:
        raise SystemExit(f"Deployed confinement check failed: {error}")


if __name__ == "__main__":
    main()
