#!/usr/bin/env python3
"""Reject missing, extra, reordered or changed builder confinement verdicts."""
from collections import Counter
from pathlib import Path
import sys

COMMON = ("inet", "metadata", "inet6", "dns", "packet", "uid", "no-new-privs", "seccomp",
          "capabilities", "memory-limit", "process-limit", "cpu-limit", "file-limit", "fd-limit",
          "memory-enforcement", "process-enforcement", "environment", "proc1", "write-root",
          "write-tmp", "write-vartmp", "write-devshm", "write-scratch", "unshare", "mount",
          "bpf", "io-uring", "ptrace", "proxy")
EXPECTED = (["PROBE cache-exec: OPEN"] +
            [f"PROBE {name}: REFUSED" for name in COMMON] * 2 +
            ["PROBE plant: STARTED", "PROBE background: REFUSED", "PROBE cpu-enforcement: REFUSED",
             "PROBE scratch-enforcement: REFUSED", "DOCS_PROBE_OK"])


def validate(raw):
    return raw == ("\n".join(EXPECTED) + "\n").encode("ascii")


MAX_RESPONSE_BYTES = 65536
MAX_DIAGNOSTIC_LINES = 60
MAX_LINE_BYTES = 200


def diagnostic_line(line):
    clipped = line[:MAX_LINE_BYTES]
    text = clipped.decode("utf-8", "backslashreplace").encode("unicode_escape").decode("ascii")
    return text + (" [line truncated]" if len(line) > MAX_LINE_BYTES else "")


def report_mismatch(raw, oversized=False):
    print("Unexpected builder probe verdicts.", file=sys.stderr)
    if oversized:
        print(f"Probe response exceeded {MAX_RESPONSE_BYTES} bytes.", file=sys.stderr)
    expected = Counter(line.encode("ascii") for line in EXPECTED)
    actual_lines = raw.splitlines()
    actual = Counter(actual_lines)
    for label, difference in (("missing", expected - actual), ("unexpected", actual - expected)):
        entries = list(difference.items())
        for line, count in entries[:MAX_DIAGNOSTIC_LINES]:
            print(f"{label} ({count}): {diagnostic_line(line)}", file=sys.stderr)
        if len(entries) > MAX_DIAGNOSTIC_LINES:
            print(f"{label}: {len(entries) - MAX_DIAGNOSTIC_LINES} more distinct lines omitted", file=sys.stderr)
    if expected == actual:
        print("Verdict order or line formatting differs from the expected response.", file=sys.stderr)
    print(f"Raw probe response, first {MAX_DIAGNOSTIC_LINES} lines (escaped):", file=sys.stderr)
    for index, line in enumerate(actual_lines[:MAX_DIAGNOSTIC_LINES], 1):
        print(f"{index}: {diagnostic_line(line)}", file=sys.stderr)
    if len(actual_lines) > MAX_DIAGNOSTIC_LINES:
        print(f"{len(actual_lines) - MAX_DIAGNOSTIC_LINES} more lines omitted", file=sys.stderr)


def main():
    if len(sys.argv) != 2:
        print("Expected one builder probe response file.", file=sys.stderr)
        return 1
    try:
        with Path(sys.argv[1]).open("rb") as source:
            raw = source.read(MAX_RESPONSE_BYTES + 1)
    except OSError:
        print("Could not read builder probe response.", file=sys.stderr)
        return 1
    if len(raw) > MAX_RESPONSE_BYTES or not validate(raw):
        report_mismatch(raw[:MAX_RESPONSE_BYTES], len(raw) > MAX_RESPONSE_BYTES)
        return 1
    sys.stdout.buffer.write(raw)
    return 0


if __name__ == "__main__":
    sys.exit(main())
