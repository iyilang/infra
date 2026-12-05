#!/usr/bin/env python3
"""Exercise quarantine ordering and recovery verdicts without cloud access."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    (tmp / "scripts").mkdir()
    (tmp / "deploy").mkdir()
    (tmp / "scripts/try-quarantine.sh").write_text(
        'echo quarantine >>"$CALLS"\nexit "${QUARANTINE_EXIT:-0}"\n')
    (tmp / "scripts/try-rollout.py").write_text('''import os, pathlib, sys
assert sys.argv[1:3] == ["recover", "--verdict"]
with open(os.environ["CALLS"], "a") as f: f.write("recover\\n")
if os.environ.get("VERDICT") != "missing": pathlib.Path(sys.argv[3]).write_text(os.environ["VERDICT"])
sys.exit(int(os.environ.get("RECOVER_EXIT", "0")))
''')
    calls = tmp / "calls"
    gate = tmp / "deploy/try-guides.json"
    env = os.environ | {"CALLS": str(calls), "RUNNER_TEMP": str(tmp),
                        "VERDICT": json.dumps({"quarantine": False, "reason": "restored", "unverifiable": []})}

    def run(gate_value, **extra):
        gate.write_text(gate_value)
        calls.write_text("")
        result = subprocess.run(["bash", str(ROOT / "scripts/try-recover.sh")], cwd=tmp,
                                env=env | extra, capture_output=True, text=True)
        return result, calls.read_text().splitlines()

    for value in ('{"public":false}', '{}', '{invalid', '{"public":"true"}'):
        result, observed = run(value, VERDICT="missing", RECOVER_EXIT="1")
        assert result.returncode != 0 and observed == ["quarantine", "recover", "recover"], (value, observed)
    result, observed = run('{"public":false}', QUARANTINE_EXIT="1")
    assert result.returncode != 0 and observed == ["quarantine", "recover", "recover"]
    result, observed = run('{"public":true}')
    assert result.returncode == 0 and observed == ["recover", "recover"]
    committed = json.dumps({"quarantine": False, "reason": "committed", "unverifiable": []})
    result, observed = run('{"public":true}', VERDICT=committed, GITHUB_JOB_STATUS="failure")
    assert result.returncode == 0 and observed == ["recover", "recover"], (
        "an unrelated failure after commit must not change traffic or IAM", observed)
    result, observed = run('{"public":true}', VERDICT="missing", RECOVER_EXIT="1")
    assert result.returncode != 0 and observed == ["recover", "recover"] and "state unknown" in result.stderr
    result, observed = run('{"public":true}', VERDICT='{"quarantine":"true"}')
    assert result.returncode != 0 and observed == ["recover", "recover"]
    unsafe = json.dumps({"quarantine": True, "reason": "unverifiable rollback", "unverifiable": ["front"]})
    result, observed = run('{"public":true}', VERDICT=unsafe, RECOVER_EXIT="1")
    assert result.returncode != 0 and observed == ["recover", "recover", "quarantine"]
    result, observed = run('{"public":true}', VERDICT=unsafe, QUARANTINE_EXIT="1")
    assert result.returncode != 0 and observed[-1] == "quarantine"
print("Recovery quarantines a closed gate first and leaves unknown public state unchanged.")
