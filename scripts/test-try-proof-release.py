#!/usr/bin/env python3
"""Exercise the real preview-before-release sequence with local stubs."""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    scripts = tmp / "scripts"
    scripts.mkdir()
    log = tmp / "calls"
    (scripts / "try-preview-smoke.sh").write_text(
        'printf "preview\\n" >>"$CALLS"\nexit "$PREVIEW_EXIT"\n', encoding="utf-8")
    (scripts / "try-release.sh").write_text(
        'printf "release %s\\n" "$IYI_TRY_PROOF_PASSED" >>"$CALLS"\n', encoding="utf-8")
    env = os.environ | {"TF_VAR_try_accounts_ready": "true", "CALLS": str(log)}
    script = root / "scripts/try-proof-release.sh"
    failed = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"PREVIEW_EXIT": "1"})
    assert failed.returncode != 0 and log.read_text().splitlines() == ["preview"], (
        "failed preview must never execute public release")
    log.write_text("")
    passed = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"PREVIEW_EXIT": "0"})
    assert passed.returncode == 0 and log.read_text().splitlines() == ["preview", "release true"], (
        "passing preview must precede public release")
    log.write_text("")
    disabled = subprocess.run(["bash", str(script)], cwd=tmp,
                              env=env | {"TF_VAR_try_accounts_ready": "false", "PREVIEW_EXIT": "0"})
    assert disabled.returncode == 0 and log.read_text() == "", "disabled accounts must perform neither step"
print("Try preview failure blocks the public release; success releases only after proof.")
