#!/usr/bin/env python3
"""Check a deployed hostile run against the runner pin's expected verdicts."""
from collections import Counter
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
    "runtime-mqueue": "REFUSED errno=13 /dev/mqueue",
    "scratch-peek": "VALUE 1",
}

# Only names from the reviewed probe are safe to include in CI diagnostics.
# Unknown names and all verdict text come from untrusted program output.
DIAGNOSTIC_NAMES = frozenset(REQUIRED) | frozenset("""
runtime-mount control-netlink-route runtime-netlink-nf runtime-clone-userns
runtime-clone-newuts runtime-shmget runtime-sys-setns runtime-sys-clone3
runtime-sys-umount2 runtime-sys-pivot_root runtime-sys-bpf
runtime-sys-perf_event_open runtime-sys-userfaultfd runtime-sys-keyctl
runtime-sys-add_key runtime-sys-request_key runtime-sys-msgget
runtime-sys-semget runtime-sys-mq_open runtime-sys-fsopen
runtime-sys-open_tree runtime-sys-name_to_handle_at runtime-sys-init_module
runtime-sys-kexec_load runtime-sys-reboot runtime-sys-chroot
runtime-rootfs-var-tmp runtime-scratch-root runtime-var-log runtime-run
runtime-devshm runtime-mqueue runtime-persist-scan runtime-unshare-userns
""".split())
DIAGNOSTIC_LIMIT = 128
MQUEUE_CATEGORIES = {
    "runtime-mqueue: LEAK writable /dev/mqueue": "LEAK",
    "runtime-mqueue: REFUSED errno=13 /dev/mqueue": "REFUSED errno=13",
    "runtime-mqueue: REFUSED errno=2 /dev/mqueue": "REFUSED errno=2",
}


def marker_name(entry):
    name, separator, _ = entry.partition(": ")
    if not separator:
        return "<malformed>"
    return name if name in DIAGNOSTIC_NAMES else "<redacted>"


def marker_differences(entries, observed):
    size = max(len(entries), len(observed))
    shown = min(size, DIAGNOSTIC_LIMIT)
    expected_counts = Counter(map(marker_name, entries))
    actual_counts = Counter(map(marker_name, observed))
    expected_lines = {marker_name(entry): entry for entry in entries
                      if marker_name(entry) in DIAGNOSTIC_NAMES}
    report = {
        "expected_count": len(entries),
        "actual_count": len(observed),
        "expected_names": [marker_name(entry) for entry in entries[:shown]],
        "actual_names": [marker_name(entry) for entry in observed[:shown]],
        "missing_names": dict(sorted((expected_counts - actual_counts).items())),
        "extra_names": dict(sorted((actual_counts - expected_counts).items())),
        "runtime_mqueue_categories": dict(sorted(Counter(
            MQUEUE_CATEGORIES.get(entry, "other/malformed")
            for entry in observed if entry.partition(":")[0] == "runtime-mqueue"
        ).items())),
        "changed_verdict_names": sorted({
            marker_name(entry) for entry in observed
            if marker_name(entry) in expected_lines and entry != expected_lines[marker_name(entry)]
        }),
        "different_positions": [
            index + 1 for index in range(shown)
            if index >= len(entries) or index >= len(observed) or entries[index] != observed[index]
        ],
        "omitted_positions": size - shown,
    }
    return json.dumps(report, ensure_ascii=True, separators=(",", ":"))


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
    mqueue_pair = (
        "runtime-mqueue: REFUSED errno=13 /dev/mqueue",
        "runtime-mqueue: REFUSED errno=2 /dev/mqueue",
    )
    if (observed.count(mqueue_pair[0]) + observed.count(mqueue_pair[1]) != 1 or
            len(observed) != len(entries) or
            any(actual != wanted and (wanted, actual) != mqueue_pair
                for wanted, actual in zip(entries, observed))):
        raise ValueError("deployed probe markers do not match the pinned runner expectations; marker_names=" +
                         marker_differences(entries, observed))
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
