#!/usr/bin/env python3
"""Reject missing, extra, reordered or changed builder confinement verdicts."""
from pathlib import Path
import sys

COMMON = ("inet", "metadata", "inet6", "dns", "packet", "uid", "no-new-privs", "seccomp",
          "capabilities", "memory-limit", "process-limit", "cpu-limit", "file-limit", "fd-limit",
          "memory-enforcement", "process-enforcement", "environment", "proc1", "write-root",
          "write-tmp", "write-vartmp", "write-devshm", "write-scratch", "unshare", "mount",
          "bpf", "io-uring", "ptrace", "proxy")
EXPECTED = ([f"PROBE {name}: REFUSED" for name in COMMON] * 2 +
            ["PROBE plant: STARTED", "PROBE background: REFUSED", "PROBE cpu-enforcement: REFUSED",
             "PROBE scratch-enforcement: REFUSED", "DOCS_PROBE_OK"])


def validate(raw):
    return raw == ("\n".join(EXPECTED) + "\n").encode("ascii")


def main():
    if len(sys.argv) != 2 or not validate(Path(sys.argv[1]).read_bytes()):
        print("Unexpected builder probe verdicts.", file=sys.stderr)
        return 1
    print(Path(sys.argv[1]).read_text(encoding="ascii"), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
