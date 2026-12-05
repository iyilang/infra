#!/usr/bin/env python3
"""Exercise credential transport and retry safety of the shared proof helper."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / "curl").write_text('''#!/usr/bin/env python3
import json, os, pathlib, re, sys
args = sys.argv[1:]
assert "secret-proof-token" in sys.stdin.read()
p = pathlib.Path(os.environ["COUNTS"]); n = int(p.read_text()); p.write_text(str(n+1))
with open(os.environ["CALLS"], "a") as f: f.write(json.dumps(args) + "\\n")
status = "503" if n == 0 else "200"
fmt = args[args.index("--write-out")+1]
meta = re.search(r"%output\\{([^}]+)\\}", fmt).group(1)
pathlib.Path(meta).write_text(status + " server=stub cache-control= age= x-cache= x-served-by=")
if status == "503": sys.exit(22)
print("ok")
''')
    (tmp / "date").write_text('#!/bin/sh\ncat "$CLOCK"\n')
    (tmp / "sleep").write_text('#!/bin/sh\nn=$(cat "$CLOCK"); echo "$((n + $1))" >"$CLOCK"\n')
    for cmd in ("curl", "date", "sleep"): (tmp / cmd).chmod(0o755)
    calls, counts, clock = tmp / "calls", tmp / "counts", tmp / "clock"
    env = os.environ | {"PATH": str(tmp) + os.pathsep + os.environ["PATH"], "CALLS": str(calls),
                        "COUNTS": str(counts), "CLOCK": str(clock), "TEST_TOKEN": "secret-proof-token",
                        "IYI_TRY_PROOF_DEADLINE": "110", "IYI_TRY_PROOF_INTERVAL": "5"}
    source = ROOT / "scripts/try-proof-lib.sh"
    def run(post):
        calls.write_text(""); counts.write_text("0"); clock.write_text("100")
        command = 'source "$1"; shift; proof_curl "$TEST_TOKEN" --fail --silent "$@" https://example.test/health'
        args = ["--request", "POST"] if post else []
        result = subprocess.run(["bash", "-c", command, "proof", str(source), *args], env=env,
                                capture_output=True, text=True)
        assert "secret-proof-token" not in calls.read_text() + result.stdout + result.stderr
        return result, int(counts.read_text())
    result, count = run(False)
    assert result.returncode == 0 and count == 2
    result, count = run(True)
    assert result.returncode != 0 and count == 1
print("Proof credentials stay on stdin and POST requests are not retried.")
