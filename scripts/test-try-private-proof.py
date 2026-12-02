#!/usr/bin/env python3
"""Exercise the private preview entry point with local stubs."""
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
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    for command in ("terraform", "npx", "gcloud"):
        stub = bin_dir / command
        stub.write_text('#!/bin/sh\nprintf "%s %s\\n" "$0" "$*" >>"$CALLS"\n', encoding="utf-8")
        stub.chmod(0o755)
    env = os.environ | {"TF_VAR_try_accounts_ready": "true", "CALLS": str(log),
                        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                        "TF_VAR_try_public_access": "true", "IYI_TRY_PROOF_PASSED": "true"}
    script = root / "scripts/try-private-proof.sh"
    failed = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"PREVIEW_EXIT": "1"})
    assert failed.returncode != 0 and log.read_text().splitlines() == ["preview"], (
        "failed preview must never execute public release")
    log.write_text("")
    passed = subprocess.run(["bash", str(script)], cwd=tmp, env=env | {"PREVIEW_EXIT": "0"})
    assert passed.returncode == 0 and log.read_text().splitlines() == ["preview"], (
        "a passing private preview must not execute public release")
    log.write_text("")
    disabled = subprocess.run(["bash", str(script)], cwd=tmp,
                              env=env | {"TF_VAR_try_accounts_ready": "false", "PREVIEW_EXIT": "0"})
    assert disabled.returncode == 0 and log.read_text() == "", "disabled accounts must perform neither step"
print("Private proof never invokes the public release, regardless of preview outcome.")
